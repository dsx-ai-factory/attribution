# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Check the pass and execution metrics without a monitoring backend.

The session reader accumulates across tests, so each test selects its own
measurements by a configuration name that no other test uses.
"""

import time
from datetime import UTC, datetime, timedelta

import pytest

from attribution_blueprint import cli, operational_metrics, orchestrator
from attribution_blueprint.connectors.outputs.kafka.connector import KafkaDeliveryUncertainError
from attribution_blueprint.operational_metrics import (
    COMMIT_VARIABLE,
    PassMetrics,
    PassObservers,
    build_labels,
    config_fingerprint,
    start_pass_metrics,
)
from attribution_blueprint.operations import Stage
from attribution_blueprint.orchestrator import AttributionOrchestrator
from attribution_blueprint.reporting import PassScope, ReportingSettings
from attribution_blueprint.types import Source
from tests.test_reporting import WINDOW, _attribution, _collector, _ctx, _ListOutput, _obs, _pipeline


def _points(reader, name, **match):
    data = reader.get_metrics_data()
    if data is None:
        return []
    return [
        point
        for resource in data.resource_metrics
        for scope in resource.scope_metrics
        for metric in scope.metrics
        if metric.name == name
        for point in metric.data.data_points
        if all(point.attributes.get(key) == value for key, value in match.items())
    ]


def _value(reader, name, **match):
    points = _points(reader, name, **match)
    assert points, (name, match)
    return sum(getattr(point, "value", None) or getattr(point, "count", 0) for point in points)


def _run(config, contexts, *, outputs=None, until=WINDOW[1], **parts):
    scope = PassScope(config=config, since=WINDOW[0], until=until)
    outputs = outputs or [_ListOutput()]
    pass_metrics = start_pass_metrics(
        scope, ReportingSettings("site-m", path="test"), [(o, f"out{i}") for i, o in enumerate(outputs)], "abc123"
    )
    _pipeline(contexts, outputs=outputs, reporter=pass_metrics, **parts).analyze(since=WINDOW[0], until=WINDOW[1])
    pass_metrics.finish()
    return pass_metrics


def test_a_successful_pass_is_counted_timed_and_advances_progress(reader):
    _run("m-ok", [_ctx("1"), _ctx("2")])
    labels = {"installation": "site-m", "path": "test", "config": "m-ok"}
    assert _value(reader, "attribution.passes", **labels, status="succeeded", reason="none") == 1
    assert _value(reader, "attribution.pass.duration", **labels, status="succeeded") == 1
    assert _value(reader, "attribution.contexts", installation="site-m", outcome="ok") >= 2
    assert _value(reader, "attribution.contexts.pending", **labels) == 0
    assert _value(reader, "attribution.last_progress.timestamp", **labels) > 0
    assert _value(reader, "attribution.pass.last_finished.timestamp", **labels, status="succeeded") > 0
    assert _value(reader, "attribution.discovery.watermark.timestamp", **labels) == WINDOW[1].timestamp()
    assert _value(reader, "attribution.config.info", **labels, fingerprint="abc123") == 1
    for stage in Stage:
        assert _points(reader, "attribution.stage.duration", stage=stage.value), stage


def test_one_failed_execution_makes_the_pass_partial(reader):
    attribution = _attribution()
    attribution.get_attribution.side_effect = [{"verdict": {"attribution_outcome": "Fail User"}}, None]
    _run("m-partial", [_ctx("1"), _ctx("2")], attribution=attribution)
    assert _value(reader, "attribution.passes", config="m-partial", status="partial", reason="contexts_failed") == 1


def test_a_pass_that_finds_nothing_is_no_work_and_sets_the_watermark(reader):
    _run("m-idle", [])
    assert _value(reader, "attribution.passes", config="m-idle", status="no_work") == 1
    assert _value(reader, "attribution.discovery.watermark.timestamp", config="m-idle") == WINDOW[1].timestamp()


def test_a_pass_without_a_window_sets_no_watermark(reader):
    _run("m-ids", [_ctx("1")], until=None)
    assert not _points(reader, "attribution.discovery.watermark.timestamp", config="m-ids")


@pytest.mark.parametrize(
    ("error", "reason"),
    [(KeyboardInterrupt(), "interrupted"), (FileNotFoundError("x"), "missing_file"), (RuntimeError("x"), "exception")],
)
def test_a_pass_that_raises_is_failed_with_its_reason(reader, error, reason):
    config = f"m-raised-{reason}"
    pass_metrics = PassMetrics(PassScope(config=config), None)
    pass_metrics.finish_raised(error)
    pass_metrics.finish()  # A second ending is ignored.
    assert _value(reader, "attribution.passes", config=config, status="failed", reason=reason) == 1
    assert not _points(reader, "attribution.passes", config=config, status="no_work")


def test_incomplete_discovery_and_not_configured_fail_without_a_watermark(reader):
    PassMetrics(PassScope(config="m-incomplete", until=WINDOW[1]), None).finish_incomplete_discovery()
    PassMetrics(PassScope(config="m-smoke", until=WINDOW[1], not_configured=True), None).finish()
    assert _value(reader, "attribution.passes", config="m-incomplete", reason="discovery_incomplete") == 1
    assert _value(reader, "attribution.passes", config="m-smoke", reason="not_configured") == 1
    for config in ("m-incomplete", "m-smoke"):
        assert not _points(reader, "attribution.discovery.watermark.timestamp", config=config)


def test_a_skipped_configuration_is_counted_but_not_timed(reader):
    PassMetrics(PassScope(config="m-skipped"), None).skipped()
    assert _value(reader, "attribution.passes", config="m-skipped", status="skipped") == 1
    assert not _points(reader, "attribution.pass.duration", config="m-skipped")


def test_writes_are_counted_per_output_and_result(reader):
    outputs = [_ListOutput(), _ListOutput(error=KafkaDeliveryUncertainError("x")), _ListOutput(error=OSError("x"))]
    outputs.append(_ListOutput(close_error=OSError("close")))
    pass_metrics = _run("m-writes", [_ctx("1")], outputs=outputs)
    del pass_metrics
    assert _value(reader, "attribution.output.writes", output="out0", result="ok") >= 1
    assert _value(reader, "attribution.output.writes", output="out1", result="uncertain") >= 1
    assert _value(reader, "attribution.output.writes", output="out2", result="failed") >= 1
    assert _value(reader, "attribution.output.writes", output="out3", result="flush_failed") >= 1
    assert _points(reader, "attribution.output.write.duration", output="out1", result="uncertain")


def test_evidence_is_counted_per_source_and_result(reader):
    _run("m-evidence", [_ctx("e1")], collectors=[_collector(raises=RuntimeError("down"))])
    assert _value(reader, "attribution.source.collections", source="applog", result="collection_failed") >= 1


def test_ingest_failures_are_counted_per_source(reader):
    attribution = _attribution()
    attribution.ingest_observation.side_effect = RuntimeError("refused")
    _run("m-ingest", [_ctx("i1")], attribution=attribution)
    assert _value(reader, "attribution.evidence.ingest_failures", source="applog") >= 1


def test_latency_is_recorded_from_the_job_end_and_skew_is_counted(reader):
    past = {**_ctx("l1"), "end_time": datetime.now(UTC) - timedelta(hours=2), "cluster": "lat-a"}
    future = {**_ctx("l2"), "end_time": datetime.now(UTC) + timedelta(hours=2), "cluster": "lat-b"}
    _run("m-latency", [past, future])
    assert _value(reader, "attribution.latency", cluster="lat-a") == 1
    assert _value(reader, "attribution.latency.skew", cluster="lat-b") == 1
    assert not _points(reader, "attribution.latency", cluster="lat-b")


def test_a_failed_execution_outcome_is_labelled(reader):
    attribution = _attribution()
    attribution.get_attribution.return_value = None
    _run("m-noresult", [{**_ctx("n1"), "cluster": "nr-a"}], attribution=attribution)
    assert _value(reader, "attribution.contexts", outcome="no_result", cluster="nr-a") == 1


def test_the_build_is_labelled_with_its_version_and_a_valid_commit():
    assert build_labels({COMMIT_VARIABLE: "ABCDEF1234"})["commit"] == "abcdef1234"
    assert "commit" not in build_labels({COMMIT_VARIABLE: "not a commit"})
    assert build_labels({})["version"] == operational_metrics.installed_version()


def test_the_configuration_fingerprint_ignores_credentials_and_follows_settings():
    base = {"log": {"loki": {"url": "http://loki", "auth": {"token": "a"}}}}
    rotated = {"log": {"loki": {"url": "http://loki", "auth": {"token": "b"}}}}
    changed = {"log": {"loki": {"url": "http://other", "auth": {"token": "a"}}}}
    assert config_fingerprint(base) == config_fingerprint(rotated)
    assert config_fingerprint(base) != config_fingerprint(changed)
    assert len(config_fingerprint(base)) == 12


def test_a_failing_observer_never_stops_the_others_or_the_pass():
    class Broken:
        def __getattr__(self, name):
            raise RuntimeError("broken observer")

    seen = []

    class Recorder:
        def started(self):
            seen.append("started")

        def attempt(self, ctx):
            return self

        def stage(self, stage):
            seen.append(stage)

    observers = PassObservers((Broken(), Recorder()))
    observers.started()
    observers.attempt({}).stage(Stage.OUTPUT)
    assert seen == ["started", Stage.OUTPUT]


def test_a_metrics_failure_is_contained(monkeypatch):
    monkeypatch.setattr(operational_metrics, "_passes", None)
    PassMetrics(PassScope(config="m-broken"), None).finish()  # Does not raise.


def test_the_cli_records_pass_metrics_with_reporting_off(reader, tmp_path, monkeypatch, mocker):
    monkeypatch.chdir(tmp_path)
    config = tmp_path / "m-cli.toml"
    config.write_text("")
    mocker.patch("attribution_blueprint.connectors.attribution.AttributionConnector.create_attributor")
    assert cli.main(["--config", str(config)]) == 0
    assert _value(reader, "attribution.passes", config="m-cli", status="failed", reason="not_configured") == 1
    assert _value(reader, "attribution.build.info", component="blueprint", installation=None) == 1


def test_the_cli_records_skipped_configurations(reader, tmp_path, monkeypatch, mocker):
    monkeypatch.chdir(tmp_path)
    configs = tmp_path / "configs"
    configs.mkdir()
    (configs / "m-a.toml").write_text("")
    (configs / "m-b.toml").write_text("")
    mocker.patch.object(AttributionOrchestrator, "analyze", side_effect=RuntimeError("boom"))
    assert cli.main(["--configs", str(configs)]) == 1
    assert _value(reader, "attribution.passes", config="m-a", status="failed", reason="exception") == 1
    assert _value(reader, "attribution.passes", config="m-b", status="skipped") == 1


def test_the_configured_cluster_labels_executions_without_their_own(reader):
    scope = PassScope(config="m-cluster", since=WINDOW[0], until=WINDOW[1])
    pass_metrics = start_pass_metrics(scope, ReportingSettings("site-m", cluster="cfg-c", heartbeat_seconds=0))
    _pipeline([_ctx("c1")], reporter=pass_metrics).analyze(since=WINDOW[0], until=WINDOW[1])
    pass_metrics.finish()
    assert _value(reader, "attribution.contexts", outcome="ok", cluster="cfg-c") == 1


def test_evidence_settlement_is_measured_from_the_job_end_by_outcome(reader):
    ended = {**_ctx("s1"), "end_time": datetime.now(UTC) - timedelta(minutes=30)}
    _run("m-settle", [ended])
    _run("m-settle-fail", [{**ended, "id": "s2"}], collectors=[_collector(raises=ConnectionError("refused"))])
    complete = _points(
        reader, "attribution.evidence.settle", source="applog", outcome="complete", installation="site-m"
    )
    retryable = _points(
        reader, "attribution.evidence.settle", source="applog", outcome="retryable", installation="site-m"
    )
    assert complete and 1790 < complete[0].min < 1900
    assert retryable


def test_a_pass_records_its_start_and_its_stage_while_it_runs(reader):
    scope = PassScope(config="m-stage", since=WINDOW[0], until=WINDOW[1])
    pass_metrics = start_pass_metrics(scope, ReportingSettings("site-m", path="test"))
    labels = {"installation": "site-m", "path": "test", "config": "m-stage"}
    assert _value(reader, "attribution.pass.last_started.timestamp", **labels) > 0
    assert _value(reader, "attribution.contexts.in_stage", **labels, stage="discover") == 1
    pass_metrics.discovered(2)
    assert _value(reader, "attribution.contexts.in_stage", **labels, stage="discover") == 0
    first, second = pass_metrics.attempt(_ctx("1")), pass_metrics.attempt(_ctx("2"))
    first.stage(Stage.ATTRIBUTE)
    assert _value(reader, "attribution.contexts.in_stage", **labels, stage="collect") == 1
    assert _value(reader, "attribution.contexts.in_stage", **labels, stage="attribute") == 1
    first.attributed(True)
    assert _value(reader, "attribution.contexts.in_stage", **labels, stage="attribute") == 0
    second.raised(RuntimeError("stuck"))
    pass_metrics.finish()
    for stage in Stage:
        assert _value(reader, "attribution.contexts.in_stage", **labels, stage=stage.value) == 0


def test_a_pass_that_ends_mid_execution_resets_every_stage(reader):
    scope = PassScope(config="m-cut", since=WINDOW[0], until=WINDOW[1])
    pass_metrics = start_pass_metrics(scope, ReportingSettings("site-m", path="test"))
    pass_metrics.discovered(1)
    pass_metrics.attempt(_ctx("1")).stage(Stage.OUTPUT)
    pass_metrics.finish_raised(KeyboardInterrupt())
    labels = {"installation": "site-m", "path": "test", "config": "m-cut"}
    assert _value(reader, "attribution.contexts.in_stage", **labels, stage="output") == 0


def test_the_last_successful_delivery_is_recorded_per_output(reader):
    _run("m-last", [_ctx("1")], outputs=[_ListOutput(), _ListOutput(error=OSError("disk full"))])
    assert _value(reader, "attribution.output.last_success.timestamp", installation="site-m", output="out0") > 0
    assert not _points(reader, "attribution.output.last_success.timestamp", installation="site-m", output="out1")


def test_a_running_stage_stays_visible_across_collections(reader):
    scope = PassScope(config="m-blocked", since=WINDOW[0], until=WINDOW[1])
    start_pass_metrics(scope, ReportingSettings("site-m", path="test"))
    labels = {"installation": "site-m", "path": "test", "config": "m-blocked", "stage": "discover"}
    # Discovery has not returned: every scrape while it waits still shows it.
    assert _value(reader, "attribution.contexts.in_stage", **labels) == 1
    assert _value(reader, "attribution.contexts.in_stage", **labels) == 1


def test_evidence_settles_when_its_collector_returns_not_when_it_is_reported(reader, monkeypatch):
    now = [time.time()]
    monkeypatch.setattr(orchestrator.time, "time", lambda: now[0])

    def an_hour_later(ctx):
        now[0] += 3600
        return [_obs(Source.SYSLOG)]

    slow = _collector(Source.SYSLOG)
    slow.collect.side_effect = an_hour_later
    ended = {**_ctx("e1"), "end_time": datetime.fromtimestamp(now[0], UTC) - timedelta(minutes=30)}
    scope = PassScope(config="m-settle-each", since=WINDOW[0], until=WINDOW[1])
    pass_metrics = start_pass_metrics(scope, ReportingSettings("site-settle"))
    _pipeline([ended], collectors=[_collector(Source.APPLOG), slow], reporter=pass_metrics).analyze(
        since=WINDOW[0], until=WINDOW[1]
    )
    pass_metrics.finish()
    (applog,) = _points(reader, "attribution.evidence.settle", source="applog", installation="site-settle")
    (syslog,) = _points(reader, "attribution.evidence.settle", source="syslog", installation="site-settle")
    assert (applog.sum, syslog.sum) == pytest.approx((1800, 5400), abs=0.001)


def test_a_write_is_timed_alone_and_the_output_stage_keeps_its_own_time(reader):
    def output_stage_seconds():
        return sum(point.sum for point in _points(reader, "attribution.stage.duration", stage="output"))

    before = output_stage_seconds()
    slow = _ListOutput()
    write = slow.write

    def slow_write(ctx, attribution):
        time.sleep(0.2)
        write(ctx, attribution)

    slow.write = slow_write
    scope = PassScope(config="m-write", since=WINDOW[0], until=WINDOW[1])
    pass_metrics = start_pass_metrics(scope, ReportingSettings("site-m"), [(slow, "slow-out")])
    _pipeline([_ctx("w1")], outputs=[slow], reporter=pass_metrics).analyze(since=WINDOW[0], until=WINDOW[1])
    pass_metrics.finish()
    (written,) = _points(reader, "attribution.output.write.duration", output="slow-out", result="ok")
    assert 0.2 <= written.sum < 1
    assert output_stage_seconds() - before >= 0.2


def test_the_oldest_waiting_job_advances_as_the_pass_finishes_jobs(reader):
    scope = PassScope(config="m-oldest", since=WINDOW[0], until=WINDOW[1])
    pass_metrics = start_pass_metrics(scope, ReportingSettings("site-m", path="test"))
    labels = {"installation": "site-m", "path": "test", "config": "m-oldest"}
    ended = [datetime(2026, 1, 1, hour, tzinfo=UTC) for hour in (3, 1, 2)]
    contexts = [{**_ctx(str(i)), "end_time": end} for i, end in enumerate(ended)]
    # A job whose end time has no time zone cannot be placed, so it never counts as the oldest.
    contexts.append({**_ctx("naive"), "end_time": datetime(2025, 1, 1)})
    pass_metrics.discovered(len(contexts), contexts)
    assert _value(reader, "attribution.contexts.oldest_pending.end.timestamp", **labels) == ended[1].timestamp()
    pass_metrics.attempt(contexts[1]).attributed(True)
    assert _value(reader, "attribution.contexts.oldest_pending.end.timestamp", **labels) == ended[2].timestamp()
    pass_metrics.attempt(contexts[2]).raised(RuntimeError("failed"))
    assert _value(reader, "attribution.contexts.oldest_pending.end.timestamp", **labels) == ended[0].timestamp()
    pass_metrics.finish()
    assert _value(reader, "attribution.contexts.oldest_pending.end.timestamp", **labels) == 0


def test_a_dropped_record_marks_the_time_of_the_last_drop(reader, tmp_path):
    from attribution_blueprint.reporting import RecordLog

    log = RecordLog(str(tmp_path / "missing" / "records.jsonl"))
    before = time.time()
    log.write({"kind": "pass_started"})
    assert log.dropped == 1
    assert _value(reader, "attribution.reporting.last_dropped.timestamp") >= before
