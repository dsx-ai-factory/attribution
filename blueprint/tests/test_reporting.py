# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import json
import time
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import requests
from loguru import logger
from nvidia_attribution_client import IngestSummaryV2, ObservationResponseV2

from attribution_blueprint import cli, reporting
from attribution_blueprint.build_info import installed_version
from attribution_blueprint.connectors.attribution import AttributorConflictError
from attribution_blueprint.connectors.outputs.kafka.connector import KafkaDeliveryUncertainError, KafkaOutputError
from attribution_blueprint.exceptions import MCAError, PartialCollectionError, TruncatedCollectionError
from attribution_blueprint.mca import build_config
from attribution_blueprint.operations import is_version, validate_record
from attribution_blueprint.orchestrator import AttributionOrchestrator
from attribution_blueprint.reporting import PassScope, RecordLogs, ReportingSettings, start_pass
from attribution_blueprint.types import Source

# Joined at run time so that the repository secret scan does not flag a synthetic token.
SYNTHETIC_TOKEN = "hf_" + "Synthetic0123456789Abcd"
WINDOW = (datetime(2026, 11, 1, 0, 0, tzinfo=timezone.utc), datetime(2026, 11, 1, 1, 0, tzinfo=timezone.utc))


class _ListOutput:
    def __init__(self, error: Exception | None = None, close_error: Exception | None = None):
        self.entries: list[tuple[dict, dict]] = []
        self._error = error
        self._close_error = close_error

    def write(self, ctx, attribution):
        if self._error is not None:
            raise self._error
        self.entries.append((ctx, attribution))

    def close(self):
        if self._close_error is not None:
            raise self._close_error


def _ctx(ctx_id: str) -> dict:
    return {
        "id": ctx_id,
        "scheduler": "slurm",
        "workload_type": "slurm",
        "nodes": ["node-1"],
        "start_time": WINDOW[0],
        "end_time": WINDOW[1],
        "job_id": ctx_id,
        "attempt_id": "0",
        "state": "COMPLETED",
    }


def _obs(source: Source = Source.APPLOG) -> dict:
    return {
        "context": {
            "source": source,
            "time_interval": {"start": "2026-11-01T00:00:00Z", "end": "2026-11-01T01:00:00Z"},
        },
        "body": "line",
    }


def _collector(source: Source = Source.APPLOG, *, returns=None, raises=None) -> MagicMock:
    collector = MagicMock(source=source)
    if raises is not None:
        collector.collect.side_effect = raises
    else:
        collector.collect.return_value = [_obs(source)] if returns is None else returns
    return collector


def _attribution(accepted: int = 1, dropped: dict | None = None) -> MagicMock:
    attribution = MagicMock()
    attribution.create_attributor.side_effect = lambda info: f"attr-{info.workload.id}"
    attribution.ingest_observation.return_value = ObservationResponseV2(
        observation_id=1,
        ingest=IngestSummaryV2(accepted=accepted, dropped=dropped or {}),
        model_type="ObservationResponseV2",
    )
    attribution.get_attribution.return_value = {"verdict": {"attribution_outcome": "Fail User"}}
    return attribution


def _pipeline(contexts, *, collectors=None, attribution=None, outputs=None, reporter=reporting.NO_REPORTING):
    eca = MagicMock()
    eca.discover_by_time_range.return_value = contexts
    return AttributionOrchestrator(
        [eca],
        [_collector()] if collectors is None else collectors,
        [],
        attribution or _attribution(),
        outputs or [_ListOutput()],
        reporter=reporter,
    )


def _report(tmp_path: Path, contexts, *, scope: PassScope | None = None, **parts) -> list[dict]:
    """Run one pass with reporting to a file, the way the CLI does, and return its records."""
    log_file = tmp_path / "records.jsonl"
    logs = RecordLogs()
    outputs = parts.pop("outputs", None) or [_ListOutput()]
    reporter = start_pass(
        ReportingSettings("site-a", path="test", log_file=str(log_file)),
        logs,
        scope or PassScope(config="hourly", since=WINDOW[0], until=WINDOW[1]),
        [(output, f"out{index}") for index, output in enumerate(outputs)],
        producer_id="producer-1",
    )
    pipeline = _pipeline(contexts, outputs=outputs, reporter=reporter, **parts)
    pipeline.analyze(since=WINDOW[0], until=WINDOW[1])
    reporter.finish()
    logs.close()
    return [json.loads(line) for line in log_file.read_text().splitlines()]


def _of(records: list[dict], kind: str, **match) -> list[dict]:
    return [r for r in records if r["kind"] == kind and all(r.get(k) == v for k, v in match.items())]


# --- settings ----------------------------------------------------------------


def test_reporting_is_off_without_settings():
    assert ReportingSettings.from_section(None) is None
    assert ReportingSettings.from_section({}) is None
    assert build_config({}).reporting is None


def test_settings_are_read_from_the_reporting_section():
    settings = build_config({"reporting": {"installation_id": "site-a", "path": "test", "log_file": "r.jsonl"}})
    assert settings.reporting == ReportingSettings("site-a", "test", "r.jsonl")


@pytest.mark.parametrize(
    ("section", "message"),
    [
        pytest.param({"path": "test"}, "installation_id is required", id="no-installation-id"),
        pytest.param({"installation_id": "has space"}, "installation_id", id="not-a-label"),
        pytest.param({"installation_id": "site-a", "path": SYNTHETIC_TOKEN}, "credential", id="credential-path"),
        pytest.param({"installation_id": SYNTHETIC_TOKEN}, "credential", id="credential-installation-id"),
        pytest.param({"installation_id": "site-a", "log_file": ""}, "log_file", id="empty-log-file"),
        pytest.param({"installation_id": "site-a", "environment": SYNTHETIC_TOKEN}, "credential", id="credential-env"),
        pytest.param({"installation_id": "site-a", "environment": "a b"}, "environment", id="environment-not-label"),
        pytest.param({"installation_id": "site-a", "cluster": "a b"}, "cluster", id="cluster-not-label"),
        pytest.param({"installation_id": "site-a", "heartbeat_seconds": "x"}, "heartbeat_seconds", id="heartbeat-text"),
        pytest.param(
            {"installation_id": "site-a", "heartbeat_seconds": 3601}, "heartbeat_seconds", id="heartbeat-long"
        ),
        pytest.param(
            {"installation_id": "site-a", "heartbeat_seconds": -1}, "heartbeat_seconds", id="heartbeat-negative"
        ),
    ],
)
def test_invalid_settings_are_rejected_without_quoting_the_value(section, message):
    with pytest.raises(MCAError, match=message) as error:
        build_config({"reporting": section})
    assert SYNTHETIC_TOKEN not in str(error.value)


def test_a_credential_like_label_stops_the_cli_with_exit_2(monkeypatch, tmp_path, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("NVAB_REPORTING_INSTALLATION_ID", SYNTHETIC_TOKEN)
    with pytest.raises(SystemExit) as exit_info:
        cli.main([])
    assert exit_info.value.code == 2
    assert SYNTHETIC_TOKEN not in capsys.readouterr().err


# --- one pass ----------------------------------------------------------------


def test_a_successful_pass_reports_every_stage_in_order(tmp_path):
    records = _report(tmp_path, [_ctx("101")])

    assert [r["kind"] for r in records] == [
        "pass_started",
        "context_started",
        "evidence",
        "delivery",
        "context_finished",
        "evidence",
        "delivery",
        "pass_finished",
    ]
    assert all(validate_record(r) == [] for r in records)
    assert [r["seq"] for r in records] == list(range(len(records)))
    assert {r["pass_id"] for r in records} == {records[0]["pass_id"]}
    assert {(r["installation_id"], r["path"], r["config"], r["component"]) for r in records} == {
        ("site-a", "test", "hourly", "blueprint")
    }
    assert {r["component_version"] for r in records} == {installed_version()}
    assert records[0]["window"] == {"start": "2026-11-01T00:00:00.000Z", "end": "2026-11-01T01:00:00.000Z"}
    finished = records[-1]
    assert finished["status"] == "succeeded"
    assert finished["counts"] == {
        "discovered": 1,
        "attempted": 1,
        "succeeded": 1,
        "failed": 0,
        "conflicted": 0,
        "finished": 1,
    }
    assert set(finished["stage_ms"]) <= {"discover", "collect", "attribute", "output"}
    attempt = _of(records, "context_finished")[0]
    assert attempt["status"] == "attributed"
    assert attempt["execution"] == {"context_id": "101", "scheduler": "slurm", "job_id": "101", "attempt_id": "0"}
    assert attempt["stage"] == "output"


def test_the_installed_build_version_is_reported():
    version = installed_version()
    assert version != ""
    assert is_version(version)


def test_a_pass_that_finds_nothing_is_no_work(tmp_path):
    records = _report(tmp_path, [])
    assert [r["kind"] for r in records] == ["pass_started", "pass_finished"]
    assert records[-1]["status"] == "no_work"


def test_a_pass_given_no_selection_is_not_configured(tmp_path):
    records = _report(tmp_path, [], scope=PassScope(config="smoke", not_configured=True))
    assert records[-1]["status"] == "failed"
    assert records[-1]["stage"] == "discover"
    assert records[-1]["reason"] == {"code": "not_configured"}


def test_selectors_and_time_zone_are_reported(tmp_path, monkeypatch):
    monkeypatch.setenv("TZ", "America/Los_Angeles")
    records = _report(tmp_path, [], scope=PassScope(config="adhoc", ids=["101", "102"], nodelist=["node-[1-2]"]))
    assert records[0]["selectors"] == {"ids": ["101", "102"], "nodelist": "node-[1-2]"}
    assert records[0]["timezone"] == "America/Los_Angeles"


def test_more_than_100_job_ids_leave_selectors_out(tmp_path):
    records = _report(tmp_path, [], scope=PassScope(ids=[str(n) for n in range(101)]))
    assert "selectors" not in records[0]


# --- attempts ----------------------------------------------------------------


def test_an_output_failure_is_reported_per_destination_and_fails_the_attempt(tmp_path):
    records = _report(tmp_path, [_ctx("1")], outputs=[_ListOutput(error=KafkaOutputError("rejected"))])
    delivery = _of(records, "delivery")
    assert [d["status"] for d in delivery] == ["failed", "failed"]
    assert delivery[0]["reason"]["code"] == "write_failed"
    assert delivery[0]["reason"]["details"]["error_type"] == "KafkaOutputError"
    assert delivery[1]["counts"] == {"failed": 1, "uncertain": 0, "acknowledged": 0}
    attempt = _of(records, "context_finished")[0]
    assert (attempt["status"], attempt["stage"], attempt["reason"]["code"]) == (
        "failed",
        "output",
        "no_output_accepted",
    )
    assert (records[-1]["status"], records[-1]["reason"]["code"]) == ("failed", "contexts_failed")


def test_an_unconfirmed_kafka_delivery_is_uncertain(tmp_path):
    error = KafkaDeliveryUncertainError("unconfirmed")
    records = _report(tmp_path, [_ctx("1")], outputs=[_ListOutput(), _ListOutput(error=error)])
    per_attempt = _of(records, "delivery", destination="out1")
    assert [d["status"] for d in per_attempt] == ["uncertain", "uncertain"]
    assert per_attempt[0]["reason"]["code"] == "ack_timeout"
    assert _of(records, "context_finished")[0]["status"] == "attributed"
    assert records[-1]["status"] == "succeeded"


def test_a_failed_close_shows_in_the_destination_summary(tmp_path):
    records = _report(tmp_path, [_ctx("1")], outputs=[_ListOutput(close_error=OSError(5, "io"))])
    summary = _of(records, "delivery")[-1]
    assert "execution" not in summary
    assert (summary["status"], summary["reason"]["code"]) == ("failed", "close_failed")
    assert summary["counts"]["acknowledged"] == 1


def test_one_failed_attempt_among_successes_makes_the_pass_partial(tmp_path):
    attribution = _attribution()
    attribution.get_attribution.side_effect = [{"verdict": {}}, RuntimeError("boom")]
    records = _report(tmp_path, [_ctx("1"), _ctx("2")], attribution=attribution)
    failed = _of(records, "context_finished", status="failed")[0]
    assert (failed["stage"], failed["reason"]["code"]) == ("attribute", "verdict_failed")
    assert (records[-1]["status"], records[-1]["reason"]["code"]) == ("partial", "contexts_failed")
    assert records[-1]["counts"]["failed"] == 1


def test_a_session_that_cannot_be_created_fails_at_attribute_with_the_transport_code(tmp_path):
    attribution = _attribution()
    attribution.create_attributor.side_effect = ConnectionError("refused")
    records = _report(tmp_path, [_ctx("1")], attribution=attribution)
    attempt = _of(records, "context_finished")[0]
    assert (attempt["stage"], attempt["reason"]["code"]) == ("attribute", "connection_failed")
    assert attempt["reason"]["details"]["operation"] == "attribute"
    # Its observations were never sent, so there is no evidence record.
    assert _of(records, "evidence") == []


def test_every_attempt_conflicting_fails_the_pass_with_session_conflict(tmp_path):
    attribution = _attribution()
    attribution.create_attributor.side_effect = AttributorConflictError("held")
    records = _report(tmp_path, [_ctx("1")], attribution=attribution)
    assert _of(records, "context_finished")[0]["status"] == "conflicted"
    assert (records[-1]["status"], records[-1]["reason"]["code"]) == ("failed", "session_conflict")
    assert records[-1]["counts"]["conflicted"] == 1


def test_a_session_that_cannot_be_deleted_is_reported_without_changing_the_attempt(tmp_path):
    attribution = _attribution()
    attribution.delete_attributor.side_effect = requests.ConnectionError("refused")
    output = _ListOutput()
    records = _report(tmp_path, [_ctx("1")], attribution=attribution, outputs=[output])
    attempt = _of(records, "context_finished")[0]
    assert (attempt["status"], attempt["reason"]) == (
        "attributed",
        {"code": "cleanup_failed", "details": {"error_type": "ConnectionError"}},
    )
    assert records[-1]["status"] == "succeeded"
    assert [result["verdict"] for _ctx, result in output.entries] == [{"attribution_outcome": "Fail User"}]


def test_a_failed_verdict_keeps_its_reason_when_the_session_also_cannot_be_deleted(tmp_path):
    attribution = _attribution()
    attribution.get_attribution.side_effect = RuntimeError("no verdict")
    attribution.delete_attributor.side_effect = requests.ConnectionError("refused")
    records = _report(tmp_path, [_ctx("1")], attribution=attribution)
    attempt = _of(records, "context_finished")[0]
    assert (attempt["status"], attempt["reason"]["code"]) == ("failed", "verdict_failed")


@pytest.mark.parametrize(
    ("collector", "attribution", "status", "code"),
    [
        pytest.param(_collector(), _attribution(), "ok", None, id="ok"),
        pytest.param(_collector(raises=OSError("down")), _attribution(), "collection_failed", "exception", id="raised"),
        pytest.param(
            _collector(raises=FileNotFoundError("gone")), _attribution(), "collection_failed", "missing_file", id="file"
        ),
        pytest.param(
            _collector(raises=requests.ConnectionError("refused")),
            _attribution(),
            "unavailable",
            "connection_failed",
            id="unreachable",
        ),
        pytest.param(
            _collector(raises=PartialCollectionError("one query failed", [_obs()])),
            _attribution(),
            "partial",
            None,
            id="partial",
        ),
        pytest.param(
            _collector(raises=TruncatedCollectionError("page limit", [_obs()])),
            _attribution(),
            "truncated",
            "truncated",
            id="truncated",
        ),
        pytest.param(_collector(returns=[]), _attribution(), "empty", "no_observations", id="no-observations"),
        pytest.param(
            _collector(), _attribution(accepted=0, dropped={"unknown node": 3}), "rejected", "entries_dropped"
        ),
    ],
)
def test_evidence_status_per_connector(tmp_path, collector, attribution, status, code):
    records = _report(tmp_path, [_ctx("1")], collectors=[collector], attribution=attribution)
    evidence, summary = _of(records, "evidence")
    assert (evidence["connector"], evidence["evidence_source"], evidence["status"]) == ("log.applog", "applog", status)
    assert evidence.get("reason", {}).get("code") == code
    assert summary["counts"] == {f"contexts_{status}": 1}
    if status == "rejected":
        assert evidence["counts"]["entries_dropped_unknown_node"] == 3


def test_evidence_not_sent_when_every_observation_fails(tmp_path):
    attribution = _attribution()
    attribution.ingest_observation.side_effect = RuntimeError("down")
    records = _report(tmp_path, [_ctx("1")], attribution=attribution)
    evidence = _of(records, "evidence")[0]
    assert (evidence["status"], evidence["reason"]["code"]) == ("not_sent", "ingest_failed")
    assert evidence["counts"]["observations_failed"] == 1


def test_the_connector_summary_carries_the_most_severe_status_of_the_pass(tmp_path):
    collector = _collector()
    collector.collect.side_effect = [[_obs()], OSError("down")]
    records = _report(tmp_path, [_ctx("1"), _ctx("2")], collectors=[collector])
    summary = _of(records, "evidence")[-1]
    assert summary["status"] == "collection_failed"
    assert summary["counts"] == {"contexts_ok": 1, "contexts_collection_failed": 1}


# --- the pass ends without completing -----------------------------------------


def _reporter(tmp_path: Path) -> tuple[reporting.PassReporter, RecordLogs, Path]:
    log_file = tmp_path / "records.jsonl"
    logs = RecordLogs()
    settings = ReportingSettings("site-a", log_file=str(log_file))
    return start_pass(settings, logs, PassScope(config="hourly")), logs, log_file


@pytest.mark.parametrize(
    ("error", "code"),
    [
        pytest.param(RuntimeError("boom"), "exception", id="exception"),
        pytest.param(FileNotFoundError(2, "missing"), "missing_file", id="missing-file"),
        pytest.param(KeyboardInterrupt(), "interrupted", id="interrupted"),
    ],
)
def test_a_pass_that_raises_in_discovery_is_failed_at_discover(tmp_path, error, code):
    reporter, logs, log_file = _reporter(tmp_path)
    reporter.finish_raised(error)
    reporter.finish()  # reported once only
    logs.close()
    records = [json.loads(line) for line in log_file.read_text().splitlines()]
    assert [r["kind"] for r in records] == ["pass_started", "pass_finished"]
    assert (records[-1]["status"], records[-1]["stage"], records[-1]["reason"]["code"]) == ("failed", "discover", code)


def test_a_killed_pass_leaves_its_start_without_an_end(tmp_path):
    reporter, logs, log_file = _reporter(tmp_path)
    reporter.attempt(_ctx("1"))
    # The process is killed here: nothing more runs, and every line written so far is already on disk.
    records = [json.loads(line) for line in log_file.read_text().splitlines()]
    assert [r["kind"] for r in records] == ["pass_started", "context_started"]
    reporter.finish()  # stops the heartbeat thread before the log closes
    logs.close()


def test_no_heartbeat_follows_the_end_of_a_pass(tmp_path):
    reporter, logs, log_file = _reporter(tmp_path)
    reporter.finish()
    reporter.beat()  # a heartbeat thread that resumes only after the pass has ended
    logs.close()
    assert [json.loads(line)["kind"] for line in log_file.read_text().splitlines()] == ["pass_started", "pass_finished"]


def test_an_interrupt_during_an_execution_finishes_it_before_the_pass(tmp_path):
    reporter, logs, log_file = _reporter(tmp_path)
    pipeline = _pipeline([_ctx("1")], collectors=[_collector(raises=KeyboardInterrupt())], reporter=reporter)
    with pytest.raises(KeyboardInterrupt):
        pipeline.analyze(since=WINDOW[0], until=WINDOW[1])
    reporter.finish_raised(KeyboardInterrupt())
    logs.close()
    records = [json.loads(line) for line in log_file.read_text().splitlines()]
    (attempt,) = _of(records, "context_finished")
    assert (attempt["status"], attempt["stage"], attempt["reason"]["code"]) == ("failed", "collect", "interrupted")
    assert (records[-1]["kind"], records[-1]["reason"]["code"]) == ("pass_finished", "interrupted")


def test_incomplete_discovery_fails_the_pass(tmp_path):
    reporter, logs, log_file = _reporter(tmp_path)
    reporter.finish_incomplete_discovery()
    logs.close()
    finished = json.loads(log_file.read_text().splitlines()[-1])
    assert (finished["status"], finished["stage"], finished["reason"]["code"]) == (
        "failed",
        "discover",
        "discovery_incomplete",
    )


# --- reporting never changes attribution -------------------------------------


def _observable(pipeline: AttributionOrchestrator, results: list[dict], outputs: list[_ListOutput]) -> tuple:
    return results, pipeline.last_run_stats, pipeline.last_run_summaries, [o.entries for o in outputs]


@pytest.mark.parametrize("log_file", ["records.jsonl", "missing-dir/records.jsonl"], ids=["writable", "unwritable"])
def test_verdicts_outputs_and_counters_are_the_same_with_reporting_on_or_off(tmp_path, log_file):
    def run(reporter):
        outputs = [_ListOutput(), _ListOutput(error=RuntimeError("down"))]
        attribution = _attribution()
        attribution.get_attribution.side_effect = [{"verdict": {}}, RuntimeError("boom"), {"verdict": {}}]
        pipeline = _pipeline([_ctx("1"), _ctx("2"), _ctx("3")], attribution=attribution, outputs=outputs)
        pipeline.reporter = reporter
        return _observable(pipeline, pipeline.analyze(since=WINDOW[0], until=WINDOW[1]), outputs)

    logs = RecordLogs()
    settings = ReportingSettings("site-a", log_file=str(tmp_path / log_file))
    reporter = start_pass(settings, logs, PassScope())
    assert run(reporter) == run(reporting.NO_REPORTING)
    reporter.finish()
    logs.close()


def test_a_reporting_failure_is_contained_and_counted(tmp_path, monkeypatch):
    reporter, logs, log_file = _reporter(tmp_path)

    def broken(*args, **kwargs):
        raise RuntimeError("reporting bug")

    monkeypatch.setattr(reporting, "new_record", broken)
    outputs = [_ListOutput()]
    pipeline = _pipeline([_ctx("1")], outputs=outputs, reporter=reporter)
    results = pipeline.analyze(since=WINDOW[0], until=WINDOW[1])
    reporter.finish()
    assert len(results) == 1
    assert pipeline.last_run_stats == {"attempted": 1, "succeeded": 1, "conflicted": 0}
    assert len(outputs[0].entries) == 1
    assert logs.get(str(log_file)).dropped > 0
    logs.close()


def test_records_go_to_stderr_without_a_log_file(capsys):
    logs = RecordLogs()
    reporter = start_pass(ReportingSettings("site-a"), logs, PassScope())
    reporter.finish()
    logs.close()
    lines = [json.loads(line) for line in capsys.readouterr().err.splitlines() if line.startswith("{")]
    assert [r["kind"] for r in lines] == ["pass_started", "pass_finished"]


# --- the CLI -----------------------------------------------------------------


def _write_config(path: Path, log_file: Path) -> Path:
    path.write_text(f'[reporting]\ninstallation_id = "site-a"\nlog_file = "{log_file}"\n')
    return path


def test_the_cli_reports_a_smoke_test_pass_and_keeps_exit_0(tmp_path, monkeypatch, mocker):
    monkeypatch.chdir(tmp_path)
    log_file = tmp_path / "records.jsonl"
    config = _write_config(tmp_path / "smoke.toml", log_file)
    mocker.patch("attribution_blueprint.connectors.attribution.AttributionConnector.create_attributor")
    assert cli.main(["--config", str(config)]) == 0
    records = [json.loads(line) for line in log_file.read_text().splitlines()]
    assert [r["kind"] for r in records] == ["pass_started", "pass_finished"]
    assert records[-1]["config"] == "smoke"
    assert (records[-1]["status"], records[-1]["reason"]["code"]) == ("failed", "not_configured")


def test_configurations_after_a_failed_one_are_reported_skipped(tmp_path, monkeypatch, mocker):
    monkeypatch.chdir(tmp_path)
    log_file = tmp_path / "records.jsonl"
    configs = tmp_path / "configs"
    configs.mkdir()
    _write_config(configs / "a.toml", log_file)
    _write_config(configs / "b.toml", log_file)
    analyze = mocker.patch.object(AttributionOrchestrator, "analyze", side_effect=RuntimeError("boom"))
    assert cli.main(["--configs", str(configs)]) == 1
    assert analyze.call_count == 1
    records = [json.loads(line) for line in log_file.read_text().splitlines()]
    assert [(r["config"], r["kind"], r["status"]) for r in records] == [
        ("a", "pass_started", "started"),
        ("a", "pass_finished", "failed"),
        ("b", "pass_finished", "skipped"),
    ]
    assert records[-1]["reason"] == {"code": "earlier_config_failed"}
    assert records[0]["producer_id"] == records[-1]["producer_id"]


def test_a_skipped_configuration_that_cannot_be_read_does_not_stop_the_others(tmp_path):
    log_file = tmp_path / "records.jsonl"
    later = _write_config(tmp_path / "later.toml", log_file)
    logs = RecordLogs()
    cli._report_skipped([tmp_path / "removed.toml", later], {}, {}, logs, "producer-1")
    logs.close()
    records = [json.loads(line) for line in log_file.read_text().splitlines()]
    assert [(r["config"], r["kind"], r["status"]) for r in records] == [("later", "pass_finished", "skipped")]


def test_a_metrics_connector_is_named_by_its_metrics_section(tmp_path):
    log_file = tmp_path / "records.jsonl"
    logs = RecordLogs()
    reporter = start_pass(ReportingSettings("site-a", log_file=str(log_file)), logs, PassScope())
    eca = MagicMock()
    eca.discover_by_ids.return_value = [_ctx("1")]
    metrics = _collector(Source.NODE_METRICS)
    pipeline = AttributionOrchestrator([eca], [], [metrics], _attribution(), [_ListOutput()], reporter=reporter)
    pipeline.analyze(ids=["1"])
    reporter.finish()
    logs.close()
    records = [json.loads(line) for line in log_file.read_text().splitlines()]
    evidence = _of(records, "evidence")[0]
    assert (evidence["connector"], evidence["evidence_source"]) == ("metrics.node_metrics", "node_metrics")


def test_a_cluster_that_the_context_carries_is_copied_into_the_identity(tmp_path):
    records = _report(tmp_path, [{**_ctx("1"), "cluster": "cluster-a", "name": "not-copied"}])
    assert _of(records, "context_started")[0]["execution"] == {
        "context_id": "1",
        "scheduler": "slurm",
        "job_id": "1",
        "attempt_id": "0",
        "cluster": "cluster-a",
    }


# --- environment, cluster, configuration fingerprint and heartbeats ------------


def test_new_settings_are_read_from_the_section_and_the_environment(monkeypatch):
    section = {"installation_id": "site-a", "environment": "staging", "cluster": "c-1", "heartbeat_seconds": "0"}
    assert build_config({"reporting": section}).reporting == ReportingSettings(
        "site-a", environment="staging", cluster="c-1", heartbeat_seconds=0
    )
    assert ReportingSettings.from_section({"installation_id": "site-a"}).heartbeat_seconds == 60


def test_environment_is_on_every_record_and_the_fingerprint_on_the_start(tmp_path):
    log_file = tmp_path / "records.jsonl"
    logs = RecordLogs()
    settings = ReportingSettings("site-a", log_file=str(log_file), environment="staging", heartbeat_seconds=0)
    reporter = start_pass(settings, logs, PassScope(config="hourly"), config_fingerprint="0123456789ab")
    _pipeline([_ctx("1")], reporter=reporter).analyze(since=WINDOW[0], until=WINDOW[1])
    reporter.finish()
    logs.close()
    records = [json.loads(line) for line in log_file.read_text().splitlines()]
    assert {r["environment"] for r in records} == {"staging"}
    assert records[0]["config_fingerprint"] == "0123456789ab"
    assert all("config_fingerprint" not in r for r in records[1:])
    assert all(validate_record(r) == [] for r in records)


def test_the_configured_cluster_fills_in_for_contexts_that_do_not_name_one(tmp_path):
    log_file = tmp_path / "records.jsonl"
    logs = RecordLogs()
    settings = ReportingSettings("site-a", log_file=str(log_file), cluster="cfg-cluster", heartbeat_seconds=0)
    reporter = start_pass(settings, logs, PassScope(config="hourly"))
    contexts = [_ctx("1"), {**_ctx("2"), "cluster": "own-cluster"}]
    _pipeline(contexts, reporter=reporter).analyze(since=WINDOW[0], until=WINDOW[1])
    reporter.finish()
    logs.close()
    records = [json.loads(line) for line in log_file.read_text().splitlines()]
    clusters = {r["execution"]["context_id"]: r["execution"]["cluster"] for r in _of(records, "context_finished")}
    assert clusters == {"1": "cfg-cluster", "2": "own-cluster"}


def test_heartbeats_report_liveness_during_a_pass_and_stop_at_its_end(tmp_path):
    log_file = tmp_path / "records.jsonl"
    logs = RecordLogs()
    reporter = start_pass(ReportingSettings("site-a", log_file=str(log_file), heartbeat_seconds=1), logs, PassScope())
    reporter.discovered(3)
    time.sleep(2.3)
    reporter.finish()
    time.sleep(1.2)
    logs.close()
    records = [json.loads(line) for line in log_file.read_text().splitlines()]
    beats = _of(records, "heartbeat")
    assert len(beats) >= 2
    assert beats[0]["status"] == "running" and beats[0]["counts"]["discovered"] == 3
    assert records[-1]["kind"] == "pass_finished"
    assert [r["seq"] for r in records] == list(range(len(records)))
    assert all(validate_record(r) == [] for r in records)


def test_heartbeats_are_off_with_zero_seconds(tmp_path):
    log_file = tmp_path / "records.jsonl"
    logs = RecordLogs()
    reporter = start_pass(ReportingSettings("site-a", log_file=str(log_file), heartbeat_seconds=0), logs, PassScope())
    reporter.finish()
    logs.close()
    assert not _of([json.loads(line) for line in log_file.read_text().splitlines()], "heartbeat")


def test_a_failing_heartbeat_is_contained(tmp_path, monkeypatch):
    logs = RecordLogs()
    log = logs.get(str(tmp_path / "records.jsonl"))
    reporter = start_pass(
        ReportingSettings("site-a", log_file=str(tmp_path / "records.jsonl"), heartbeat_seconds=1), logs, PassScope()
    )
    monkeypatch.setattr(reporter, "beat", lambda: (_ for _ in ()).throw(RuntimeError("beat failed")))
    time.sleep(1.3)
    reporter.finish()
    logs.close()
    assert log.dropped >= 1


# --- the identity a pass reports as ---------------------------------------------


def _cli_log(argv: list[str], monkeypatch) -> list[str]:
    """Run the CLI and return its log lines; the CLI's own sink setup is skipped so the test sink survives."""
    monkeypatch.setattr(cli, "_configure_logging", lambda: None)
    messages: list[str] = []
    sink = logger.add(messages.append, level="INFO", format="{level} {message}")
    try:
        assert cli.main(argv) == 0
    finally:
        logger.remove(sink)
    return messages


def test_a_pass_logs_its_reporting_identity_and_where_each_part_came_from(tmp_path, monkeypatch, mocker):
    monkeypatch.chdir(tmp_path)
    config = tmp_path / "nightly.toml"
    config.write_text(
        f'[reporting]\ninstallation_id = "site-a"\nenvironment = "production"\nlog_file = "{tmp_path / "r.jsonl"}"\n'
    )
    monkeypatch.setenv("NVAB_REPORTING_PATH", "slurm-nightly")
    mocker.patch("attribution_blueprint.connectors.attribution.AttributionConnector.create_attributor")
    messages = _cli_log(["--config", str(config), "--connector", "reporting", "cluster", "cluster-a"], monkeypatch)
    assert [m for m in messages if "identity:" in m] == [
        "INFO operational reporting on, identity: installation_id=site-a (TOML), path=slurm-nightly (environment), "
        "environment=production (TOML), cluster=cluster-a (CLI), config=nightly (file name)\n"
    ]


def test_a_pass_without_reporting_logs_that_reporting_is_off(tmp_path, monkeypatch, mocker):
    monkeypatch.chdir(tmp_path)
    config = tmp_path / "plain.toml"
    config.write_text("")
    mocker.patch("attribution_blueprint.connectors.attribution.AttributionConnector.create_attributor")
    messages = _cli_log(["--config", str(config)], monkeypatch)
    assert [m for m in messages if "identity:" in m] == [
        "INFO operational reporting off, identity: installation_id unset (default), path unset (default), "
        "environment unset (default), cluster unset (default), config=plain (file name)\n"
    ]


def test_a_configuration_name_that_is_not_a_label_is_warned_about_and_left_out(tmp_path, monkeypatch, mocker):
    monkeypatch.chdir(tmp_path)
    log_file = tmp_path / "records.jsonl"
    config = _write_config(tmp_path / "nightly run.toml", log_file)
    mocker.patch("attribution_blueprint.connectors.attribution.AttributionConnector.create_attributor")
    messages = _cli_log(["--config", str(config)], monkeypatch)
    assert [m for m in messages if m.startswith("WARNING configuration file")] == [
        "WARNING configuration file 'nightly run.toml': its name is not a label of letters, digits, '.', '_' and '-' "
        "starting with a letter or digit and at most 64 characters, so records and metrics carry no config\n"
    ]
    assert "config unset (file name is not a label)" in next(m for m in messages if "identity:" in m)
    records = [json.loads(line) for line in log_file.read_text().splitlines()]
    assert [("config" in r) for r in records] == [False, False]
