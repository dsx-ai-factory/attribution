# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Check that acknowledged results are read back from their outputs without writing to them."""

import json
import os
from datetime import UTC, datetime, timedelta

import pytest

from attribution_blueprint import cli
from attribution_blueprint.connectors.outputs.sqlite import SQLiteOutput
from attribution_blueprint.connectors.outputs.stdout import StdoutOutput
from attribution_blueprint.operations import validate_record
from attribution_blueprint.readback import ReadBack, read_records
from attribution_blueprint.reporting import RecordLog, ReportingSettings

CTX = {
    "id": "ctx-1",
    "job_id": "101",
    "attempt_id": "0",
    "scheduler": "slurm",
    "start_time": datetime(2026, 11, 1, tzinfo=UTC),
    "end_time": datetime(2026, 11, 1, 1, tzinfo=UTC),
    "nodes": ["n1"],
}


def _stored(tmp_path) -> SQLiteOutput:
    output = SQLiteOutput(str(tmp_path / "results.db"))
    output.write(CTX, {"verdict": {"attribution_outcome": "Fail User"}})
    output.close()
    return output


def _delivery(job_id="101", *, observed_at=None, destination="db", installation_id="site-a", **labels) -> dict:
    when = observed_at or datetime.now(UTC)
    return {
        **labels,
        "kind": "delivery",
        "source": "report",
        "status": "acknowledged",
        "installation_id": installation_id,
        "destination": destination,
        "observed_at": when.strftime("%Y-%m-%dT%H:%M:%S.") + f"{when.microsecond // 1000:03d}Z",
        "execution": {"context_id": "ctx-1", "job_id": job_id, "attempt_id": "0", "scheduler": "slurm"},
    }


def _run(tmp_path, records, outputs, *, path=None):
    log_path = tmp_path / "probes.jsonl"
    log = RecordLog(str(log_path))
    results = ReadBack(ReportingSettings("site-a", path=path, environment="test"), outputs, log).run(records)
    log.close()
    probes = [json.loads(line) for line in log_path.read_text().splitlines()] if log_path.exists() else []
    return results, probes


def test_a_stored_result_is_verified_by_a_probe_record(tmp_path):
    results, probes = _run(tmp_path, [_delivery()], {"db": _stored(tmp_path)})
    assert results == {"verified": 1}
    (probe,) = probes
    assert (probe["kind"], probe["source"], probe["status"], probe["destination"]) == (
        "delivery",
        "probe",
        "verified",
        "db",
    )
    assert probe["execution"]["job_id"] == "101" and probe["environment"] == "test"
    assert validate_record(probe) == []


def test_a_missing_result_fails_with_not_found(tmp_path):
    results, (probe,) = _run(tmp_path, [_delivery("999")], {"db": _stored(tmp_path)})
    assert results == {"not_found": 1}
    assert (probe["status"], probe["reason"]["code"]) == ("failed", "not_found")
    assert probe["reason"]["details"]["operation"] == "read_back"


def test_only_an_older_result_fails_with_mismatch(tmp_path):
    later = datetime.now(UTC) + timedelta(hours=2)
    results, (probe,) = _run(tmp_path, [_delivery(observed_at=later)], {"db": _stored(tmp_path)})
    assert results == {"mismatch": 1}
    assert probe["reason"]["code"] == "mismatch"


def test_outputs_without_read_back_and_other_installations_are_skipped(tmp_path):
    records = [_delivery(destination="console"), _delivery(installation_id="site-b"), {"kind": "pass_started"}]
    results, probes = _run(tmp_path, records, {"db": _stored(tmp_path), "console": StdoutOutput()})
    assert results == {} and probes == []


def test_deliveries_labelled_with_another_path_are_skipped(tmp_path):
    records = [_delivery(path="other"), _delivery(path="hourly"), _delivery()]
    results, probes = _run(tmp_path, records, {"db": _stored(tmp_path)}, path="hourly")
    assert results == {"verified": 2} and len(probes) == 2


def test_a_malformed_destination_is_skipped_and_later_deliveries_are_checked(tmp_path):
    results, _probes = _run(tmp_path, [_delivery(destination=[]), _delivery()], {"db": _stored(tmp_path)})
    assert results == {"verified": 1}


def test_a_database_whose_name_has_uri_characters_is_read(tmp_path):
    output = SQLiteOutput(str(tmp_path / "results#archive?.db"))
    output.write(CTX, {"verdict": {"attribution_outcome": "Fail User"}})
    output.close()
    results, _probes = _run(tmp_path, [_delivery()], {"db": output})
    assert results == {"verified": 1}
    assert not (tmp_path / "results").exists()  # the name is not cut at '#' into another database


def test_a_lookup_that_fails_is_counted_as_an_error_without_a_record(tmp_path):
    class Broken:
        def read_back(self, *args):
            raise RuntimeError("scan bound reached")

    results, probes = _run(tmp_path, [_delivery()], {"db": Broken()})
    assert results == {"error": 1} and probes == []


def test_read_back_never_writes_to_the_database(tmp_path):
    output = _stored(tmp_path)
    before = (tmp_path / "results.db").read_bytes()
    _run(tmp_path, [_delivery(), _delivery("999")], {"db": output})
    assert (tmp_path / "results.db").read_bytes() == before


def test_unreadable_lines_in_the_records_file_are_skipped(tmp_path):
    path = tmp_path / "records.jsonl"
    path.write_text('{"kind": "delivery"}\nnot json\n[1, 2]\n')
    assert list(read_records(path)) == [{"kind": "delivery"}]


def _config(tmp_path, *, reporting=True):
    config = tmp_path / "readback.toml"
    text = f'[output.db]\ncomponent = "sqlite"\n[output.db.sqlite]\npath = "{tmp_path / "results.db"}"\n'
    if reporting:
        text += f'[reporting]\ninstallation_id = "site-a"\nlog_file = "{tmp_path / "probes.jsonl"}"\n'
    config.write_text(text)
    return config


@pytest.mark.parametrize(("job_id", "code"), [("101", 0), ("999", 1)])
def test_the_cli_reads_back_and_exits_1_unless_every_result_is_verified(tmp_path, monkeypatch, job_id, code):
    monkeypatch.chdir(tmp_path)
    _stored(tmp_path)
    records = tmp_path / "records.jsonl"
    records.write_text(json.dumps(_delivery(job_id, config="readback")) + "\n")
    assert cli.main(["--config", str(_config(tmp_path)), "--read-back", str(records)]) == code
    (probe,) = [json.loads(line) for line in (tmp_path / "probes.jsonl").read_text().splitlines()]
    assert probe["status"] == ("verified" if code == 0 else "failed")


def test_the_cli_read_back_needs_reporting(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    records = tmp_path / "records.jsonl"
    records.write_text("")
    with pytest.raises(SystemExit) as exit_info:
        cli.main(["--config", str(_config(tmp_path, reporting=False)), "--read-back", str(records)])
    assert exit_info.value.code == 2


def test_the_cli_read_back_reports_an_unreadable_records_file(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    with pytest.raises(SystemExit) as exit_info:
        cli.main(["--config", str(_config(tmp_path)), "--read-back", str(tmp_path / "missing.jsonl")])
    assert exit_info.value.code == 2


def _named_config(tmp_path, name):
    config = tmp_path / f"{name}.toml"
    config.write_text(
        f'[output.db]\ncomponent = "sqlite"\n[output.db.sqlite]\npath = "{tmp_path / f"{name}.db"}"\n'
        f'[reporting]\ninstallation_id = "site-a"\nlog_file = "{tmp_path / "probes.jsonl"}"\n'
    )
    return config


def test_the_cli_checks_each_delivery_only_in_the_output_of_the_configuration_that_made_it(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for name in ("training", "inference"):
        output = SQLiteOutput(str(tmp_path / f"{name}.db"))
        output.write({**CTX, "job_id": name}, {"verdict": {"attribution_outcome": "Fail User"}})
        output.close()
    records = tmp_path / "records.jsonl"
    records.write_text("".join(json.dumps(_delivery(name, config=name)) + "\n" for name in ("training", "inference")))
    configs = [str(_named_config(tmp_path, name)) for name in ("training", "inference")]
    assert cli.main(["--config", configs[0], "--config", configs[1], "--read-back", str(records)]) == 0
    probes = [json.loads(line) for line in (tmp_path / "probes.jsonl").read_text().splitlines()]
    assert sorted((p.get("config"), p["execution"]["job_id"], p["status"]) for p in probes) == [
        ("inference", "inference", "verified"),
        ("training", "training", "verified"),
    ]


def test_deliveries_of_another_configuration_or_without_one_are_skipped(tmp_path):
    records = [_delivery(config="inference"), _delivery(), _delivery(config="training")]
    log = RecordLog(str(tmp_path / "probes.jsonl"))
    reader = ReadBack(ReportingSettings("site-a"), {"db": _stored(tmp_path)}, log, config="training")
    assert reader.run(records) == {"verified": 1}
    log.close()


def test_a_deleted_database_fails_with_missing_file_without_being_created(tmp_path):
    output = _stored(tmp_path)
    (tmp_path / "results.db").unlink()
    results, (probe,) = _run(tmp_path, [_delivery()], {"db": output})
    assert results == {"error": 1}
    assert (probe["status"], probe["reason"]["code"]) == ("failed", "missing_file")
    assert probe["reason"]["details"]["operation"] == "read_back"
    assert validate_record(probe) == []
    assert not (tmp_path / "results.db").exists()


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a file without read permission")
def test_an_unreadable_database_fails_with_permission_denied(tmp_path):
    output = _stored(tmp_path)
    (tmp_path / "results.db").chmod(0)
    try:
        results, (probe,) = _run(tmp_path, [_delivery()], {"db": output})
    finally:
        (tmp_path / "results.db").chmod(0o600)
    assert results == {"error": 1}
    assert (probe["status"], probe["reason"]["code"]) == ("failed", "permission_denied")
