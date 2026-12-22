# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Check the CLI's OTLP metrics push, which delivers the final metrics of a run shorter than a scrape interval."""

import os
import re
import shlex
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import NamedTuple

import pytest
from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import ExportMetricsServiceRequest
from opentelemetry.proto.metrics.v1 import metrics_pb2

from attribution_blueprint import cli

ENDPOINT, ADDRESS = "ATTRIBUTION_METRICS_OTLP_ENDPOINT", "ATTRIBUTION_METRICS_ADDR"
PREFERENCE, INTERVAL = "OTEL_EXPORTER_OTLP_METRICS_TEMPORALITY_PREFERENCE", "OTEL_METRIC_EXPORT_INTERVAL"
DELTA, CUMULATIVE = metrics_pb2.AGGREGATION_TEMPORALITY_DELTA, metrics_pb2.AGGREGATION_TEMPORALITY_CUMULATIVE
REQUESTS, FAILURES = "attribution.connector.requests", "attribution.metrics.push.failures"
LAST_PUSH = "the last metrics push"
SUMMARY = "Attribution complete: 0 execution contexts discovered."
URL_ERROR = f"{ENDPOINT} must be an http or https URL"
INTERVAL_ERROR = f"{INTERVAL} must be a positive, finite number"
MISSING_EXTRA = "nvidia-attribution-blueprint[metrics]"
# The stand-in sacct is not TOML, so the CLI exits 2 after the first config has run.
STOP_AFTER_FIRST_CONFIG = ("--config", "a.toml", "--config", "sacct")
# The stand-in sacct sends SIGINT, as Ctrl-C does, to the CLI that runs it, while discovery waits for it.
CTRL_C_IN_DISCOVERY = "kill -INT $PPID; sleep 5"
PASSES = "attribution.passes"
LAST_STARTED = "attribution.pass.last_started.timestamp"
LAST_FINISHED = "attribution.pass.last_finished.timestamp"
LAST_DURATION = "attribution.pass.last_duration"
DISCOVERED = "attribution.contexts.discovered"
STARTED = "attribution.contexts.started"
FINISHED = "attribution.contexts.finished"
SUCCEEDED = "attribution.contexts.succeeded"
# The unit that the configuration guide gives each pass metric.
PASS_UNITS = {
    PASSES: "{pass}",
    LAST_STARTED: "s",
    LAST_FINISHED: "s",
    LAST_DURATION: "s",
    DISCOVERED: "{context}",
    STARTED: "{context}",
    FINISHED: "{context}",
    SUCCEEDED: "{context}",
}
# The arguments that turn reporting on for the configuration a.toml.
REPORTING_ARGS = ("--config", "a.toml", "--connector", "reporting", "installation_id", "site-a")
# Standard settings: the endpoints must not redirect the push, and the resource must carry the operator's attributes.
STANDARD_SETTINGS = {
    "OTEL_EXPORTER_OTLP_ENDPOINT": "http://other.invalid:4318",
    "OTEL_EXPORTER_OTLP_METRICS_ENDPOINT": "http://other.invalid:4318/v1/metrics",
    "OTEL_SERVICE_NAME": "blueprint",
    "OTEL_RESOURCE_ATTRIBUTES": "service.namespace=site-a",
}
# Exactly the operator's attributes: no random service.instance.id and no telemetry.sdk.* attribute.
RESOURCE = {"service.name": "blueprint", "service.namespace": "site-a"}
SHORT_BOUND = "telemetry.EXIT_PUSH_TIMEOUT_SECONDS = 0.5"  # waiting out the real bound takes five seconds
# The exporter fails to close after the final push, so the meter provider's shutdown raises.
CLOSE_FAILS = (
    "from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter\n"
    "def _fail(self, *args, **kwargs):\n    raise RuntimeError('closing failed')\n"
    "OTLPMetricExporter.shutdown = _fail"
)
# The exporter raises instead of returning a failure, as the exporter of OpenTelemetry 1.30 does on a connection error.
EXPORT_RAISES = (
    "from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter\n"
    "def _fail(self, *args, **kwargs):\n    raise ConnectionError('connection refused')\n"
    "OTLPMetricExporter.export = _fail"
)
# Print the start time of each failure count that the SDK hands the exporter, before the exporter changes it.
PRINT_SDK_STARTS = (
    "from attribution_blueprint.push_exporter import PushExporter\n"
    "export = PushExporter.export\n"
    "def _export(self, data, *args, **kwargs):\n"
    "    metrics = [m for r in data.resource_metrics for s in r.scope_metrics for m in s.metrics]\n"
    f"    print(*[p.start_time_unix_nano for m in metrics if m.name == {FAILURES!r} for p in m.data.data_points])\n"
    "    return export(self, data, *args, **kwargs)\n"
    "PushExporter.export = _export"
)


class _Push(NamedTuple):
    """One pushed request: its path, resource, each sum or histogram kind with its temporality, and request counts."""

    path: str
    resource: dict[str, str]
    kinds: set[tuple[str, int]]
    requests: list[int]


class _Receiver(BaseHTTPRequestHandler):
    def do_POST(self) -> None:
        """Reject an OTLP metrics request while the server has ``rejections`` left; otherwise keep it and accept it.

        An accepted request goes on the server as a ``_Push``, its metrics are added to ``metrics``, and its
        failed-push counts to ``failures``. The start times of the failed-push counts are added to ``starts``, or to
        ``rejected_starts`` when rejected.
        """
        body = self.rfile.read(int(self.headers["Content-Length"]))
        (resource_metrics,) = ExportMetricsServiceRequest.FromString(body).resource_metrics
        pushed = [metric for scope in resource_metrics.scope_metrics for metric in scope.metrics]
        starts = [point.start_time_unix_nano for m in pushed if m.name == FAILURES for point in m.sum.data_points]
        if self.server.rejections > 0:
            self.server.rejections -= 1
            self.server.rejected_starts += starts
            self.send_response(400)  # the exporter does not retry a 400
            self.end_headers()
            return
        resource = {attribute.key: attribute.value.string_value for attribute in resource_metrics.resource.attributes}
        temporal = [m for m in pushed if m.WhichOneof("data") != "gauge"]  # a gauge has no temporality
        kinds = {(m.WhichOneof("data"), getattr(m, m.WhichOneof("data")).aggregation_temporality) for m in temporal}
        requests = [point.as_int for m in pushed if m.name == REQUESTS for point in m.sum.data_points]
        self.server.pushes.append(_Push(self.path, resource, kinds, requests))
        self.server.metrics.extend(pushed)
        self.server.failures += [point.as_int for m in pushed if m.name == FAILURES for point in m.sum.data_points]
        self.server.starts += starts
        self.send_response(200)
        self.end_headers()


@pytest.fixture
def receiver():
    """Start a local OTLP/HTTP receiver; push to its ``url``; its ``pushes`` and ``metrics`` hold what it accepted.

    Set its ``rejections`` to reject that many requests first; ``failures`` holds the failed-push counts it accepted,
    ``starts`` their start times, and ``rejected_starts`` the start times of those it rejected.
    """
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Receiver)
    server.url, server.pushes, server.metrics = f"http://127.0.0.1:{server.server_address[1]}", [], []
    server.rejections, server.failures, server.starts, server.rejected_starts = 0, [], [], []
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()


def _pushed(metrics: list, name: str) -> list[tuple[dict[str, str], int | float]]:
    """Return the attributes and value of each pushed point of metric ``name``."""
    return [
        (
            {attribute.key: attribute.value.string_value for attribute in point.attributes},
            getattr(point, point.WhichOneof("value")),
        )
        for metric in metrics
        if metric.name == name
        for point in getattr(metric, metric.WhichOneof("data")).data_points
    ]


def _closed_port() -> int:
    """Return a local port that nothing listens on."""
    with socket.create_server(("127.0.0.1", 0)) as server:
        return server.getsockname()[1]


def _run_cli(
    tmp_path: Path, sacct: str, settings: dict[str, str], *args: str, setup: str = ""
) -> subprocess.CompletedProcess[str]:
    """Run a Slurm lookup through ``cli.main`` in a new process, because a process accepts only one meter provider."""
    (tmp_path / "sacct").write_text(f"#!/bin/sh\n{sacct}\n")
    (tmp_path / "sacct").chmod(0o755)
    (tmp_path / "a.toml").write_text("")
    outside = ("OTEL_", "ATTRIBUTION_", "NVAB_", "LOGURU_")
    env = {k: v for k, v in os.environ.items() if not k.startswith(outside) and not k.lower().endswith("_proxy")}
    # The receiver is local, so no proxy applies; one long interval leaves only the push at exit.
    env |= {"NO_PROXY": "127.0.0.1", INTERVAL: "600000", **settings}
    # A job started in the background of a shell ignores SIGINT, so restore the default handler that Ctrl-C relies on.
    script = (
        "import signal, sys\nfrom attribution_blueprint import cli, telemetry\n"
        f"signal.signal(signal.SIGINT, signal.default_int_handler)\n{setup}\nsys.exit(cli.main(sys.argv[1:]))"
    )
    slurm = ("--connector", "eca", "slurm", "ids", "1", "--connector", "eca", "slurm", "sacct_path", "./sacct")
    command = [sys.executable, "-c", script, *slurm, *args]
    return subprocess.run(command, cwd=tmp_path, env=env, input="", capture_output=True, text=True, timeout=60)


@pytest.mark.parametrize(
    ("sacct", "settings", "args", "returncode", "temporality", "final_requests"),
    [
        # A push every 100 ms carries the request while sacct sleeps, so the final push carries only the rest.
        pytest.param("sleep 1", {INTERVAL: "100"}, (), 0, DELTA, [], id="periodic"),
        pytest.param("exit 0", {}, STOP_AFTER_FIRST_CONFIG, 2, DELTA, [1], id="error-exit"),
        pytest.param("exit 0", {PREFERENCE: "cumulative"}, (), 0, CUMULATIVE, [1], id="cumulative-preference"),
        pytest.param(CTRL_C_IN_DISCOVERY, {}, (), -2, DELTA, [1], id="ctrl-c"),
        pytest.param("exit 0", {PREFERENCE: " "}, (), 0, DELTA, [1], id="blank-preference"),
    ],
)
def test_each_increment_is_pushed_once_to_the_metrics_path_under_only_the_operators_resource(
    tmp_path, receiver, sacct, settings, args, returncode, temporality, final_requests
):
    result = _run_cli(tmp_path, sacct, {ENDPOINT: receiver.url, **STANDARD_SETTINGS, **settings}, *args)
    assert result.returncode == returncode, result.stderr
    kinds = {("sum", temporality), ("histogram", temporality)}
    assert receiver.pushes[-1] == ("/v1/metrics", RESOURCE, kinds, final_requests)
    assert [value for push in receiver.pushes for value in push.requests] == [1]


@pytest.mark.parametrize("settings", [pytest.param({}, id="unset"), pytest.param({ENDPOINT: ""}, id="empty")])
def test_without_a_receiver_url_the_cli_pushes_nothing_and_loads_no_opentelemetry_sdk(tmp_path, receiver, settings):
    standard = {key: receiver.url for key in STANDARD_SETTINGS if key.endswith("_ENDPOINT")}
    report = "import atexit\natexit.register(lambda: print('opentelemetry.sdk' in sys.modules))"
    result = _run_cli(tmp_path, "exit 0", {**standard, **settings}, setup=report)
    assert (result.returncode, result.stdout, SUMMARY in result.stderr, receiver.pushes) == (0, "False\n", True, [])


@pytest.mark.parametrize(
    ("hanging", "scrape", "args", "returncode", "setup"),
    [
        pytest.param(False, False, (), 0, SHORT_BOUND, id="refusing"),
        pytest.param(True, False, (), 0, "", id="hanging"),
        pytest.param(True, True, (), 0, SHORT_BOUND, id="hanging-beside-scrape"),
        pytest.param(True, False, STOP_AFTER_FIRST_CONFIG, 2, SHORT_BOUND, id="hanging-after-an-error-exit"),
    ],
)
def test_an_unavailable_receiver_delays_exit_at_most_five_seconds(tmp_path, hanging, scrape, args, returncode, setup):
    with socket.create_server(("127.0.0.1", 0)) as silent:  # it listens, so connections open, and never answers
        port = silent.getsockname()[1] if hanging else _closed_port()
        address = f"127.0.0.1:{_closed_port()}" if scrape else ""  # an empty address keeps the scrape endpoint off
        # A 60 s exporter timeout outlasts the SDK's 30 s shutdown default, so only the bound can end the exit early.
        settings = {ENDPOINT: f"http://127.0.0.1:{port}", ADDRESS: address, "OTEL_EXPORTER_OTLP_TIMEOUT": "60"}
        result = _run_cli(tmp_path, "touch ran", settings, *args, setup=setup)
    assert (result.returncode, result.stdout, SUMMARY in result.stderr) == (returncode, "", True), result.stderr
    assert time.time() - (tmp_path / "ran").stat().st_mtime < 8  # since sacct ran: the bound, and the end of the run


@pytest.mark.parametrize(("args", "returncode"), [((), 0), (STOP_AFTER_FIRST_CONFIG, 2)], ids=["success", "error-exit"])
def test_a_push_that_fails_to_close_is_logged_and_keeps_the_exit_code(tmp_path, receiver, args, returncode):
    result = _run_cli(tmp_path, "true", {ENDPOINT: receiver.url}, *args, setup=CLOSE_FAILS)
    warned = "metrics push did not shut down cleanly" in result.stderr and "closing failed" in result.stderr
    assert (result.returncode, warned) == (returncode, True), result.stderr
    assert [push.requests for push in receiver.pushes] == [[1]]


@pytest.mark.parametrize(
    "settings", [pytest.param({}, id="delta"), pytest.param({PREFERENCE: "cumulative"}, id="cumulative")]
)
def test_earlier_failed_pushes_are_counted_in_the_next_push(tmp_path, receiver, settings):
    receiver.rejections = 2
    # A push every 100 ms while sacct sleeps: the first two pushes are rejected, and the next one carries both.
    result = _run_cli(tmp_path, "sleep 1", {ENDPOINT: receiver.url, INTERVAL: "100", **settings})
    # A cumulative count is pushed again every interval, so only the first accepted value is fixed.
    assert (result.returncode, receiver.failures[:1]) == (0, [2]), result.stderr


def test_a_carried_failure_count_starts_where_the_sdk_started_the_rejected_one(tmp_path, receiver):
    receiver.rejections = 3
    # A push every 100 ms while sacct sleeps: the second rejected push is the first with a failure count, and each later
    # push carries it from the start that the SDK gave it.
    result = _run_cli(tmp_path, "sleep 1", {ENDPOINT: receiver.url, INTERVAL: "100"}, setup=PRINT_SDK_STARTS)
    assert result.returncode == 0, result.stderr
    start = int(result.stdout.split()[0])  # the start that the SDK gave the first failure count
    assert (receiver.rejected_starts, receiver.starts[:1]) == ([start, start], [start])


def test_the_scrape_endpoint_counts_each_failed_push_once(tmp_path, receiver):
    receiver.rejections, port = 2, _closed_port()
    # A push every 100 ms: the first two are rejected before sacct reads the scrape endpoint after 1 s.
    (tmp_path / "scrape.py").write_text(
        "import pathlib, time, urllib.request\ntime.sleep(1)\n"
        f"with urllib.request.urlopen('http://127.0.0.1:{port}/metrics', timeout=5) as response:\n"
        "    pathlib.Path('scraped.txt').write_bytes(response.read())"
    )
    settings = {ADDRESS: f"127.0.0.1:{port}", ENDPOINT: receiver.url, INTERVAL: "100"}
    result = _run_cli(tmp_path, f"exec {shlex.quote(sys.executable)} scrape.py", settings)
    # The Prometheus exporter 0.51b0, the lowest allowed, adds no otel_scope labels.
    total = r"^attribution_metrics_push_failures_total(?:\{[^}]*\})? (\S+)$"
    counts = re.findall(total, (tmp_path / "scraped.txt").read_text(), re.MULTILINE)
    assert (result.returncode, counts) == (0, ["2.0"]), result.stderr


def test_an_earlier_failed_push_logs_no_warning_when_the_last_push_succeeds(tmp_path, receiver):
    receiver.rejections = 1
    # A push every 100 ms while sacct sleeps: only the first one is rejected.
    result = _run_cli(tmp_path, "sleep 1", {ENDPOINT: receiver.url, INTERVAL: "100"})
    assert (result.returncode, LAST_PUSH in result.stderr) == (0, False), result.stderr


@pytest.mark.parametrize(
    ("rejections", "setup"), [(1, ""), (0, EXPORT_RAISES)], ids=["receiver-rejects", "exporter-raises"]
)
def test_a_failed_last_push_is_logged_as_a_warning(tmp_path, receiver, rejections, setup):
    receiver.rejections = rejections
    result = _run_cli(tmp_path, "true", {ENDPOINT: receiver.url}, setup=setup)
    warned = f"{LAST_PUSH} failed, so the receiver may lack its values" in result.stderr
    assert (result.returncode, warned, receiver.pushes) == (0, True, []), result.stderr


def test_a_last_push_that_does_not_finish_before_exit_is_logged_as_a_warning(tmp_path):
    with socket.create_server(("127.0.0.1", 0)) as silent:  # it listens, so connections open, and never answers
        result = _run_cli(
            tmp_path, "true", {ENDPOINT: f"http://127.0.0.1:{silent.getsockname()[1]}"}, setup=SHORT_BOUND
        )
    warned = f"{LAST_PUSH} did not finish before exit, so the receiver may lack its values" in result.stderr
    assert (result.returncode, warned) == (0, True), result.stderr


def test_the_push_to_a_full_metrics_url_runs_beside_the_scrape_endpoint(tmp_path, receiver):
    port = _closed_port()
    (tmp_path / "scrape.py").write_text(
        "import pathlib, urllib.request\n"
        f"with urllib.request.urlopen('http://127.0.0.1:{port}/metrics', timeout=5) as response:\n"
        "    pathlib.Path('scraped.txt').write_bytes(response.read())"
    )
    settings = {ADDRESS: f"127.0.0.1:{port}", ENDPOINT: f"{receiver.url}/otlp/v1/metrics/"}  # a full metrics URL, kept
    result = _run_cli(tmp_path, f"exec {shlex.quote(sys.executable)} scrape.py", settings)
    assert result.returncode == 0, result.stderr
    text = (tmp_path / "scraped.txt").read_text()
    assert re.search(r'^attribution_connector_requests_total\{[^}]*operation="sacct"[^}]*\} 1\.0$', text, re.MULTILINE)
    assert 'target_info{service_name="attribution-blueprint"} 1.0' in text.splitlines()
    assert [(push.path, value) for push in receiver.pushes for value in push.requests] == [("/otlp/v1/metrics", 1)]


@pytest.mark.parametrize(
    ("endpoint", "settings", "message"),
    [
        pytest.param("ftp://hidden:4318", {}, URL_ERROR, id="ftp-scheme"),
        pytest.param("http://user:hidden@", {}, URL_ERROR, id="no-host"),
        pytest.param("http://hidden:4318/?a=1", {}, URL_ERROR, id="query"),
        pytest.param("http://hidden:4318/#a", {}, URL_ERROR, id="fragment"),
        pytest.param("http://hidden:port", {}, URL_ERROR, id="port-not-a-number"),
        pytest.param("http://hidden:0", {}, URL_ERROR, id="port-zero"),
        pytest.param("http://hidden@[::1", {}, URL_ERROR, id="ipv6-unclosed"),
        pytest.param("http://.hidden:4318", {}, URL_ERROR, id="host-requests-rejects"),
        pytest.param("http://hidden:4318", {ADDRESS: "hidden:"}, f"{ADDRESS} must use host:port", id="scrape-address"),
        pytest.param("http://hidden:4318", {INTERVAL: "0"}, INTERVAL_ERROR, id="interval-zero"),
        pytest.param("http://hidden:4318", {INTERVAL: "inf"}, INTERVAL_ERROR, id="interval-inf"),
        pytest.param("http://hidden:4318", {INTERVAL: "nan"}, INTERVAL_ERROR, id="interval-nan"),
        pytest.param("http://hidden:4318", {ADDRESS: "127.0.0.1:9464"}, MISSING_EXTRA, id="exporter-not-installed"),
    ],
)
def test_a_bad_setting_or_missing_exporter_stops_the_cli_before_any_export(
    endpoint, settings, message, monkeypatch, capsys
):
    monkeypatch.delenv("ATTRIBUTION_LOG_LEVEL", raising=False)
    monkeypatch.delenv(INTERVAL, raising=False)  # the cases that set none run with the default interval
    monkeypatch.setenv("PYTHON_COLORS", "0")  # Python 3.14 colours the usage line under FORCE_COLOR or PYTHON_COLORS=1
    for name, value in {ENDPOINT: endpoint, **settings}.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setitem(sys.modules, "opentelemetry.exporter.otlp.proto.http.metric_exporter", None)
    with pytest.raises(SystemExit) as raised:
        cli.main([])
    err = capsys.readouterr().err
    # The scrape endpoint logs when it starts, so the usage line comes first only when no export started.
    assert (raised.value.code, err.startswith("usage:"), message in err, "hidden" in err) == (2, True, True, False)


def test_an_interval_that_is_not_a_number_is_left_to_the_sdk_default(tmp_path, receiver):
    # The SDK warns without the value and keeps its 60 s default, so unlike `periodic` only the final push comes.
    result = _run_cli(tmp_path, "sleep 1", {ENDPOINT: receiver.url, INTERVAL: "hidden"})
    warned = "Found invalid value for export interval, using default" in result.stderr
    assert (result.returncode, warned, "hidden" in result.stderr) == (0, True, False), result.stderr
    assert [push.requests for push in receiver.pushes] == [[1]]


@pytest.mark.parametrize(
    ("sacct", "returncode", "status", "reason"),
    [
        pytest.param(CTRL_C_IN_DISCOVERY, -2, "interrupted", "", id="ctrl-c"),
        pytest.param("exit 1", 1, "failed", "discovery_incomplete", id="sacct-exits-1"),
    ],
)
def test_a_run_whose_discovery_does_not_complete_pushes_how_its_pass_ended_in_its_final_push(
    tmp_path, receiver, sacct, returncode, status, reason
):
    result = _run_cli(tmp_path, sacct, {ENDPOINT: receiver.url}, *REPORTING_ARGS)
    assert result.returncode == returncode, result.stderr
    ended = {"installation": "site-a", "config": "a", "status": status}
    assert _pushed(receiver.metrics, PASSES) == [({**ended, "reason": reason, "stage": "discover"}, 1)]
    [(last_finished, _)] = _pushed(receiver.metrics, LAST_FINISHED)
    assert last_finished == {**ended, "reason": reason, "stage": "discover"}
    unknown = [({"installation": "site-a", "config": "a"}, -1)]  # discovery did not complete: the count is unknown
    assert _pushed(receiver.metrics, DISCOVERED) == unknown


def test_a_short_run_pushes_every_pass_metric_with_its_unit_and_the_counts_and_duration_of_its_pass_at_exit(
    tmp_path, receiver
):
    result = _run_cli(tmp_path, "exit 0", {ENDPOINT: receiver.url}, *REPORTING_ARGS)  # sacct finds no job: no work
    assert result.returncode == 0, result.stderr
    labels = {"installation": "site-a", "config": "a"}
    assert {metric.name: metric.unit for metric in receiver.metrics if metric.name in PASS_UNITS} == PASS_UNITS
    assert _pushed(receiver.metrics, PASSES) == [({**labels, "status": "no_work", "reason": "", "stage": ""}, 1)]
    zero = [(labels, 0)]
    assert [_pushed(receiver.metrics, name) for name in (DISCOVERED, STARTED, SUCCEEDED)] == [zero, zero, zero]
    assert _pushed(receiver.metrics, FINISHED) == [
        ({**labels, "outcome": "attributed"}, 0),
        ({**labels, "outcome": "failed"}, 0),
        ({**labels, "outcome": "conflicted"}, 0),
    ]
    [(duration_labels, duration)] = _pushed(receiver.metrics, LAST_DURATION)
    assert (duration_labels, duration > 0) == (labels, True)


def test_a_run_without_reporting_pushes_no_pass_metric(tmp_path, receiver):
    result = _run_cli(tmp_path, "exit 0", {ENDPOINT: receiver.url}, "--config", "a.toml")
    assert (result.returncode, bool(receiver.pushes)) == (0, True), result.stderr
    assert [metric.name for metric in receiver.metrics if metric.name in PASS_UNITS] == []
