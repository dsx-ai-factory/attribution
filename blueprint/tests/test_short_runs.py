# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Check that a run shorter than a scrape interval, or one stopped with SIGTERM, still reports its outcome.

A run killed with SIGKILL reports nothing more, and leaves only complete records behind.
"""

import json
import os
import signal
import socket
import subprocess
import sys
import textwrap
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest
from loguru import logger
from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import ExportMetricsServiceRequest

from attribution_blueprint import cli, telemetry
from attribution_blueprint.operations import Component, Kind, new_record, validate_record
from attribution_blueprint.readback import read_records
from attribution_blueprint.reporting import RecordLog
from attribution_blueprint.telemetry import EXIT_FLUSH_MILLIS, MetricsExport, TracesExport


class _Receiver:
    """A local OTLP/HTTP metrics receiver that keeps every request it gets."""

    def __init__(self) -> None:
        self.requests: list[ExportMetricsServiceRequest] = []
        receiver = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802 - the handler interface names it
                body = self.rfile.read(int(self.headers["Content-Length"]))
                request = ExportMetricsServiceRequest()
                request.ParseFromString(body)
                receiver.requests.append(request)
                self.send_response(200)
                self.send_header("Content-Type", "application/x-protobuf")
                self.end_headers()

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def points(self, name: str) -> list[dict]:
        found = []
        for request in self.requests:
            for resource in request.resource_metrics:
                for scope in resource.scope_metrics:
                    for metric in scope.metrics:
                        if metric.name != name:
                            continue
                        data = metric.sum if metric.HasField("sum") else metric.gauge
                        for point in data.data_points:
                            found.append({a.key: a.value.string_value for a in point.attributes})
        return found

    def resource(self) -> dict:
        resource = self.requests[-1].resource_metrics[0].resource
        return {a.key: a.value.string_value for a in resource.attributes}


@pytest.fixture
def receiver():
    receiver = _Receiver()
    yield receiver
    receiver.server.shutdown()


def _cli(script: str, env: dict, **kw) -> subprocess.Popen:
    return subprocess.Popen(
        [sys.executable, "-c", textwrap.dedent(script)],
        env={**os.environ, **env},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        **kw,
    )


@pytest.mark.parametrize(
    ("endpoint", "url"),
    [
        ("http://collector:4318", "http://collector:4318/v1/metrics"),
        ("https://collector:4318/", "https://collector:4318/v1/metrics"),
        ("http://collector/otlp", "http://collector/otlp/v1/metrics"),
        ("http://collector:4318/v1/metrics", "http://collector:4318/v1/metrics"),
    ],
)
def test_the_metrics_url_is_built_from_the_receiver_base_url(endpoint, url):
    assert telemetry._metrics_url(endpoint) == url


@pytest.mark.parametrize(
    "endpoint",
    ["collector:4318", "ftp://collector", "http://", "http://c:4318/?a=1", "https://collector:bad", "http://c:70000"],
)
def test_a_malformed_receiver_url_is_rejected(endpoint):
    with pytest.raises(ValueError, match=telemetry.OTLP_ENDPOINT_VARIABLE):
        telemetry._metrics_url(endpoint)


def test_nothing_is_exported_without_settings():
    export = telemetry.enable_metrics_from_env({})
    export.shutdown()  # Nothing to push.


def test_the_final_push_is_bounded_and_never_raises():
    calls = []

    class Provider:
        def shutdown(self, timeout_millis):
            calls.append(timeout_millis)
            raise RuntimeError("receiver down")

    export = MetricsExport(Provider())
    export.shutdown()
    export.shutdown()  # A second shutdown does nothing.
    assert calls == [EXIT_FLUSH_MILLIS]


def test_the_receiver_url_is_logged_without_its_credentials():
    url = telemetry._metrics_url("https://user:placeholder@collector:4318")
    messages = []
    sink = logger.add(messages.append, format="{message}")
    try:
        reader = telemetry._otlp_reader(url, {})
    finally:
        logger.remove(sink)
    reader.shutdown()
    assert [m.strip() for m in messages] == ["Pushing metrics to https://collector:4318/v1/metrics"]
    assert telemetry._without_credentials("http://collector:4318/v1/traces") == "http://collector:4318/v1/traces"


@pytest.mark.parametrize("blocked", ["force_flush", "shutdown"])
def test_the_trace_shutdown_gives_up_when_the_time_is_up(monkeypatch, blocked):
    release = threading.Event()

    class Provider:
        def force_flush(self, timeout_millis):
            if blocked == "force_flush":
                release.wait(10)  # an export on the calling thread that ignores the timeout
            return False

        def shutdown(self):
            release.wait(10)  # an export worker that never finishes

    monkeypatch.setattr(telemetry, "EXIT_FLUSH_MILLIS", 100)
    messages = []
    sink = logger.add(messages.append, format="{message}")
    try:
        TracesExport(Provider()).shutdown()
    finally:
        logger.remove(sink)
        release.set()
    assert [m.strip() for m in messages] == ["final traces were not all exported within 100 ms"]


def test_a_blocked_trace_receiver_does_not_hold_up_interpreter_exit(tmp_path):
    accepted = []
    server = socket.create_server(("127.0.0.1", 0))  # accepts connections and never answers
    threading.Thread(target=lambda: accepted.append(server.accept()), daemon=True).start()
    script = (
        """
        from opentelemetry import trace
        from attribution_blueprint import telemetry
        telemetry.EXIT_FLUSH_MILLIS = 1000
        traces = telemetry.enable_traces_from_env({telemetry.TRACES_ENDPOINT_VARIABLE: %r})
        trace.get_tracer("test").start_span("pass").end()
        traces.shutdown()
    """
        % f"http://127.0.0.1:{server.getsockname()[1]}"
    )
    process = _cli(script, {"OTEL_EXPORTER_OTLP_TRACES_TIMEOUT": "60"}, cwd=tmp_path)
    started = time.monotonic()
    try:
        _out, err = process.communicate(timeout=30)
    finally:
        process.kill()
        server.close()
    assert time.monotonic() - started < 15, err
    assert accepted, err  # the export was in flight when the process exited
    assert "final traces were not all exported within 1000 ms" in err


def test_metrics_do_not_start_when_the_trace_settings_are_malformed(monkeypatch):
    started = []
    monkeypatch.setattr(telemetry, "enable_metrics_from_env", started.append)
    monkeypatch.setenv(telemetry.TRACES_ENDPOINT_VARIABLE, "collector:4318")
    with pytest.raises(SystemExit) as exit_info:
        cli.main([])
    assert (exit_info.value.code, started) == (2, [])


def test_metrics_stop_when_traces_cannot_start(monkeypatch):
    stopped = []
    export = SimpleNamespace(shutdown=lambda: stopped.append(True))
    monkeypatch.setattr(telemetry, "enable_metrics_from_env", lambda environ: export)

    def missing_extra(environ):
        raise RuntimeError("the metrics extra is not installed")

    monkeypatch.setattr(telemetry, "enable_traces_from_env", missing_extra)
    with pytest.raises(SystemExit) as exit_info:
        cli.main([])
    assert (exit_info.value.code, stopped) == (2, [True])


@pytest.mark.parametrize(
    "environ",
    [
        {"ATTRIBUTION_METRICS_ADDR": "collector"},
        {telemetry.OTLP_ENDPOINT_VARIABLE: "collector:4318"},
        {telemetry.TRACES_ENDPOINT_VARIABLE: "https://collector:bad"},
    ],
)
def test_each_malformed_export_setting_is_rejected_before_any_export_starts(environ):
    with pytest.raises(ValueError, match=next(iter(environ))):
        telemetry.check_export_settings(environ)


def test_well_formed_export_settings_pass_the_check():
    telemetry.check_export_settings(
        {
            "ATTRIBUTION_METRICS_ADDR": "127.0.0.1:9464",
            telemetry.OTLP_ENDPOINT_VARIABLE: "http://collector:4318",
            telemetry.TRACES_ENDPOINT_VARIABLE: "http://collector:4318",
        }
    )


def test_a_malformed_receiver_url_stops_the_cli_with_exit_2(tmp_path):
    process = _cli(
        "import sys; from attribution_blueprint import cli; sys.exit(cli.main([]))",
        {telemetry.OTLP_ENDPOINT_VARIABLE: "collector:4318"},
        cwd=tmp_path,
    )
    _out, err = process.communicate(timeout=60)
    assert process.returncode == 2
    assert telemetry.OTLP_ENDPOINT_VARIABLE in err


def test_a_short_run_pushes_its_outcome_before_it_exits(tmp_path, receiver):
    config = tmp_path / "short.toml"
    config.write_text("")
    script = f"import sys; from attribution_blueprint import cli; sys.exit(cli.main(['--config', {str(config)!r}]))"
    process = _cli(script, {telemetry.OTLP_ENDPOINT_VARIABLE: receiver.url}, cwd=tmp_path)
    process.communicate(timeout=60)
    assert process.returncode == 0
    assert {"config": "short", "status": "failed", "reason": "not_configured"}.items() <= receiver.points(
        "attribution.passes"
    )[0].items()
    assert receiver.points("attribution.build.info")
    assert receiver.resource()["service.name"] == "attribution-blueprint"


def test_sigterm_ends_the_pass_as_interrupted_and_keeps_its_records_and_metrics(tmp_path, receiver):
    log_file = tmp_path / "records.jsonl"
    config = tmp_path / "term.toml"
    config.write_text(
        f'[reporting]\ninstallation_id = "site-t"\nlog_file = "{log_file}"\n'
        '[eca.slurm]\nstart_time = "2026-11-01T00:00:00Z"\nend_time = "2026-11-01T01:00:00Z"\n'
    )
    script = f"""
        import sys, time
        from attribution_blueprint import cli
        from attribution_blueprint.orchestrator import AttributionOrchestrator

        def analyze(self, **kwargs):
            print("ready", flush=True)
            time.sleep(60)

        AttributionOrchestrator.analyze = analyze
        sys.exit(cli.main(["--config", {str(config)!r}]))
    """
    process = _cli(script, {telemetry.OTLP_ENDPOINT_VARIABLE: receiver.url}, cwd=tmp_path)
    assert process.stdout.readline().strip() == "ready"
    process.send_signal(signal.SIGTERM)
    _out, err = process.communicate(timeout=60)
    assert process.returncode == 128 + signal.SIGTERM, err
    last = json.loads(log_file.read_text().splitlines()[-1])
    assert (last["kind"], last["status"], last["reason"]["code"]) == ("pass_finished", "failed", "interrupted")
    passes = receiver.points("attribution.passes")
    assert any(p.get("config") == "term" and p.get("reason") == "interrupted" for p in passes)


def _wait_for_records(log_file, kinds: set[str], process: subprocess.Popen, timeout: float = 30) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and process.poll() is None:
        if log_file.exists() and kinds <= {json.loads(line)["kind"] for line in log_file.read_text().splitlines()}:
            return
        time.sleep(0.05)
    raise AssertionError(f"records {kinds} were not written: {process.stderr.read() if process.poll() else ''}")


@pytest.mark.skipif(not hasattr(signal, "SIGKILL"), reason="the platform has no SIGKILL")
def test_sigkill_leaves_the_pass_unfinished_with_only_complete_records(tmp_path):
    log_file = tmp_path / "records.jsonl"
    config = tmp_path / "kill.toml"
    config.write_text(
        f'[reporting]\ninstallation_id = "site-k"\nlog_file = "{log_file}"\n'
        '[eca.slurm]\nstart_time = "2026-11-01T00:00:00Z"\nend_time = "2026-11-01T01:00:00Z"\n'
    )
    script = f"""
        import sys, time
        from attribution_blueprint import cli
        from attribution_blueprint.orchestrator import AttributionOrchestrator

        def analyze(self, **kwargs):
            ctx = {{"id": "7", "scheduler": "slurm", "workload_type": "slurm", "nodes": ["node-1"],
                   "start_time": "2026-11-01T00:00:00Z", "end_time": "2026-11-01T00:30:00Z",
                   "job_id": "7", "attempt_id": "0", "state": "COMPLETED"}}
            self.reporter.discovered(1, [ctx])
            self.reporter.attempt(ctx)  # the attempt is in its collect stage when the pass is killed
            time.sleep(60)

        AttributionOrchestrator.analyze = analyze
        sys.exit(cli.main(["--config", {str(config)!r}]))
    """
    process = _cli(script, {}, cwd=tmp_path)
    try:
        _wait_for_records(log_file, {"pass_started", "context_started"}, process)
        process.send_signal(signal.SIGKILL)
        process.communicate(timeout=30)
    finally:
        process.kill()
    assert process.returncode == -signal.SIGKILL
    text = log_file.read_text()
    assert text.endswith("\n")  # no torn last line
    records = [json.loads(line) for line in text.splitlines()]
    assert all(validate_record(record) == [] for record in records)
    assert not {"pass_finished", "context_finished"} & {r["kind"] for r in records}
    pass_records = [r for r in records if "pass_id" in r]
    assert [(r["kind"], r["status"]) for r in pass_records] == [
        ("pass_started", "started"),
        ("context_started", "started"),
    ]
    assert pass_records[1]["stage"] == "collect"
    assert list(read_records(log_file)) == records  # what the read-back sees: unfinished, no invented outcome


def _pass_started(pass_id: str) -> dict:
    return new_record(
        Kind.PASS_STARTED,
        installation_id="site-k",
        component=Component.BLUEPRINT,
        status="started",
        pass_id=pass_id,
        seq=1,
    )


def test_a_torn_last_line_costs_only_its_own_record(tmp_path):
    log_file = tmp_path / "records.jsonl"
    started = _pass_started("p1")
    whole = json.dumps(started, separators=(",", ":"))
    log_file.write_text(whole + "\n" + whole[: len(whole) // 2])  # a write cut short mid-line
    assert list(read_records(log_file)) == [started]  # the reader skips the torn line

    log = RecordLog(str(log_file))
    later = _pass_started("p2")
    log.write(later)
    log.close()
    assert list(read_records(log_file)) == [started, later]  # the next pass's first record is not lost


def test_pushed_counters_and_histograms_are_deltas_by_default():
    from opentelemetry.sdk.metrics import Counter, Histogram, UpDownCounter
    from opentelemetry.sdk.metrics.export import AggregationTemporality

    reader = telemetry._otlp_reader("http://127.0.0.1:1/v1/metrics", {})
    preferred = reader._exporter._preferred_temporality
    assert preferred[Counter] is preferred[Histogram] is AggregationTemporality.DELTA
    assert preferred[UpDownCounter] is AggregationTemporality.CUMULATIVE
    reader.shutdown()


def test_the_standard_temporality_variable_overrides_the_default(monkeypatch):
    from opentelemetry.sdk.metrics import Counter
    from opentelemetry.sdk.metrics.export import AggregationTemporality

    monkeypatch.setenv(telemetry.TEMPORALITY_VARIABLE, "cumulative")
    reader = telemetry._otlp_reader("http://127.0.0.1:1/v1/metrics", {telemetry.TEMPORALITY_VARIABLE: "cumulative"})
    assert reader._exporter._preferred_temporality[Counter] is AggregationTemporality.CUMULATIVE
    reader.shutdown()
