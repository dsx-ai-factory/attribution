# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Check the readiness probe of the Attribution Service and its probe record."""

import json
import signal
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from attribution_blueprint.operations import validate_record
from attribution_blueprint.reporting import PassScope, RecordLogs, ReportingSettings, start_pass
from attribution_blueprint.service_probe import probe_service


def _service(routes: dict[str, int]):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 - the handler interface names it
            self.send_response(routes.get(self.path, 404))
            self.end_headers()

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_address[1]}"


@pytest.mark.parametrize(
    ("routes", "status", "code"),
    [
        ({"/readyz": 200}, "ok", None),
        ({"/readyz": 503}, "failed", "unhealthy"),
        ({"/v2/healthz": 200}, "ok", None),  # an older Service without /readyz
        ({}, "failed", "unhealthy"),
    ],
)
def test_the_probe_reports_ready_not_ready_and_older_services(routes, status, code):
    server, url = _service(routes)
    try:
        result = probe_service(url)
    finally:
        server.shutdown()
    assert result.status == status
    assert (result.reason or {}).get("code") == code


def test_an_unreachable_service_is_unreachable_with_its_transport_code():
    server, url = _service({})
    server.shutdown()
    server.server_close()
    result = probe_service(url)
    assert (result.status, result.reason["code"]) == ("unreachable", "connection_failed")


def test_the_probe_becomes_a_valid_probe_record_of_the_service(tmp_path):
    server, url = _service({"/readyz": 503})
    log_file = tmp_path / "records.jsonl"
    logs = RecordLogs()
    settings = ReportingSettings("site-p", path="test", log_file=str(log_file), environment="lab", heartbeat_seconds=0)
    reporter = start_pass(settings, logs, PassScope(config="probe"))
    try:
        reporter.service_probed(probe_service(url))
    finally:
        server.shutdown()
    reporter.finish()
    logs.close()
    (probe,) = [r for r in map(json.loads, log_file.read_text().splitlines()) if r["kind"] == "probe"]
    assert (probe["component"], probe["source"], probe["status"]) == ("attribution_service", "probe", "failed")
    assert (probe["reason"]["code"], probe["reason"]["details"]["http_status"]) == ("unhealthy", 503)
    assert (probe["installation_id"], probe["path"], probe["environment"]) == ("site-p", "test", "lab")
    # The configuration lets the rules leave out the probes of a check whose alerts are off.
    assert probe["config"] == "probe"
    assert "pass_id" not in probe and validate_record(probe) == []


def test_the_fallback_request_gets_only_the_time_left(monkeypatch):
    from attribution_blueprint import service_probe

    calls = []

    class Session:
        def get(self, url, timeout):
            calls.append((url.rsplit("/", 1)[-1], timeout))
            return type("Response", (), {"status_code": 404 if url.endswith("/readyz") else 200})()

    clock = iter([0, 3_000_000_000, 3_000_000_000, 3_000_000_000])
    monkeypatch.setattr(service_probe, "monotonic_ns", lambda: next(clock))
    assert probe_service("http://service", Session()).status == "ok"
    assert calls == [("readyz", 5.0), ("healthz", 2.0)]


def test_no_fallback_request_is_made_once_the_time_is_up(monkeypatch):
    from attribution_blueprint import service_probe

    calls = []

    class Session:
        def get(self, url, timeout):
            calls.append(url)
            return type("Response", (), {"status_code": 404})()

    clock = iter([0, 6_000_000_000, 6_000_000_000])
    monkeypatch.setattr(service_probe, "monotonic_ns", lambda: next(clock))
    result = probe_service("http://service", Session())
    assert (result.status, result.reason["code"]) == ("unreachable", "timeout")
    assert calls == ["http://service/readyz"]


def test_an_interrupt_during_the_probe_still_ends_the_pass(tmp_path, monkeypatch):
    from attribution_blueprint import cli

    def interrupted(url):
        raise cli.Terminated

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "probe_service", interrupted)
    log_file = tmp_path / "records.jsonl"
    config = tmp_path / "probed.toml"
    config.write_text(
        f'[reporting]\ninstallation_id = "site-p"\nlog_file = "{log_file}"\n'
        '[eca.slurm]\nstart_time = "2026-11-01T00:00:00Z"\nend_time = "2026-11-01T01:00:00Z"\n'
    )
    assert cli.main(["--config", str(config)]) == 128 + signal.SIGTERM
    last = json.loads(log_file.read_text().splitlines()[-1])
    assert (last["kind"], last["status"], last["reason"]["code"]) == ("pass_finished", "failed", "interrupted")
