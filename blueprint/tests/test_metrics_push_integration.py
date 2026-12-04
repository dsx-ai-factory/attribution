# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Verify CLI metrics export without replacing discovery, attribution or output connectors.

Set ATTRIBUTION_TEST_SERVICE_URL to a disposable Attribution Service. Only the
OTLP/HTTP receiver is a fixture; it does not verify Collector or backend storage.
"""

import json
import os
import socket
import sqlite3
import subprocess
import sys
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from uuid import uuid4

import pytest
from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import ExportMetricsServiceRequest
from opentelemetry.proto.metrics.v1.metrics_pb2 import AGGREGATION_TEMPORALITY_DELTA

pytestmark = pytest.mark.integration


@dataclass
class Receiver:
    """Capture synthetic requests for assertions in the test thread, not HTTP handlers."""

    endpoint: str = ""
    status: int = 200
    received: list[tuple[str, str, bytes, int]] = field(default_factory=list)


@pytest.fixture
def receiver() -> Iterator[Receiver]:
    """Accept or reject loopback OTLP requests without external infrastructure."""
    state = Receiver()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            """Record requests, including rejected ones, without asserting in the server thread."""
            body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            status = state.status
            state.received.append((self.path, self.headers.get("Content-Type", ""), body, status))
            self.send_response(status)
            self.end_headers()

        def log_message(self, format: str, *args: object) -> None:
            """Keep test traffic out of captured application logs."""

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    state.endpoint = f"http://127.0.0.1:{server.server_port}"
    thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        yield state
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.fixture
def config(tmp_path: Path) -> Path:
    """Use real static discovery and local evidence against an explicitly opted-in test Service."""
    service = os.environ.get("ATTRIBUTION_TEST_SERVICE_URL")
    if not service:
        pytest.skip("set ATTRIBUTION_TEST_SERVICE_URL to a disposable test Service")
    evidence = tmp_path / "syslog.jsonl"
    evidence.write_text(
        json.dumps(
            {
                "body": "NVRM: Xid (PCI:0000:01:00): 79, GPU has fallen off the bus.",
                "ts": 1_777_595_430 * 10**9,  # 2026-05-01T00:30:30Z
                "resources": [{"kind": "node", "hostname": "node-test"}],
            }
        )
        + "\n",
        encoding="utf-8",
    )
    path = tmp_path / "attribution.toml"
    path.write_text(
        f"[attribution]\nservice_url = {json.dumps(service)}\ntimeout_seconds = 2\n"
        '[eca]\ncomponent = "static"\n[eca.static]\n'
        f'id = "otlp-{uuid4().hex}"\nnodes = ["node-test"]\nstate = "FAILED"\n'
        'workload_type = "slurm"\nstart_time = "2026-05-01T00:00:00Z"\n'
        'end_time = "2026-05-01T01:00:00Z"\n'
        '[log.syslog]\ncomponent = "local_file"\n[log.syslog.local_file]\n'
        f"paths = [{json.dumps(str(evidence))}]\n"
        '[output.result]\ncomponent = "stdout"\n'
        '[output.db]\ncomponent = "sqlite"\n',
        encoding="utf-8",
    )
    return path


def run_cli(
    config: Path,
    database: Path,
    *,
    endpoint: str = "",
    export_timeout_seconds: int = 1,
    strict: bool = False,
) -> subprocess.CompletedProcess[str]:
    """Run the actual CLI in its own provider process with no inherited export settings."""
    prefixes = ("OTEL_", "ATTRIBUTION_", "NVAB_", "LOGURU_")
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(prefixes) and not key.lower().endswith("_proxy")
    }
    env.update(
        ATTRIBUTION_METRICS_OTLP_ENDPOINT=endpoint,
        OTEL_METRIC_EXPORT_INTERVAL="60000",
        OTEL_EXPORTER_OTLP_METRICS_TIMEOUT=str(export_timeout_seconds),
        OTEL_RESOURCE_ATTRIBUTES="service.namespace=export-integration",
        NO_PROXY="127.0.0.1,localhost",
    )
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "attribution_blueprint.cli",
            "--config",
            str(config),
            "--connector",
            "output",
            "db",
            "sqlite",
            "path",
            str(database),
            *(["--strict"] if strict else []),
        ],
        env=env,
        input="",
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def read_attribution(result: subprocess.CompletedProcess[str], database: Path) -> dict:
    """Verify stdout against an independently read SQLite row, even for a nonzero CLI exit."""
    attribution = json.loads(result.stdout)["attribution"]
    assert database.is_file()
    with sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True) as connection:
        rows = connection.execute("SELECT raw_result_json, outcome FROM attribution_run").fetchall()
    assert len(rows) == 1
    assert json.loads(rows[0][0]) == attribution
    assert rows[0][1] == attribution["verdict"]["attribution_outcome"]
    return attribution


def checked_diagnosis(result: subprocess.CompletedProcess[str], database: Path) -> dict:
    """Compare the successful diagnosis and evidence, not generated session IDs."""
    assert result.returncode == 0, result.stderr
    assert "1/1 execution contexts succeeded" in result.stderr
    attribution = read_attribution(result, database)
    assert attribution["terminal_state"] == "fail"
    assert attribution["sub_domain"] == "hardware"
    assert attribution["evidence_status"] == "complete"
    return {
        "attribution_outcome": attribution["verdict"]["attribution_outcome"],
        "terminal_state": attribution["terminal_state"],
        "sub_domain": attribution["sub_domain"],
        "root_symptom": attribution["verdict"]["root_symptom"]["symptom"],
        "connector_reports": attribution["connector_reports"],
        "ingestion_reports": attribution["ingestion_reports"],
    }


def check_final_push(receiver: Receiver, *, expected_requests: dict[str, int] | None = None) -> None:
    """Check the final delta counts from one exited CLI, not exporter log wording."""
    accepted = [request for request in receiver.received if request[3] == 200]
    assert len(accepted) == 1, "expected exactly one accepted final OTLP request"
    path, content_type, body, _status = accepted[0]
    assert path == "/v1/metrics"
    assert content_type == "application/x-protobuf"
    message = ExportMetricsServiceRequest.FromString(body)
    (resource,) = message.resource_metrics
    attributes = {attribute.key: attribute.value.string_value for attribute in resource.resource.attributes}
    assert attributes == {"service.name": "attribution-blueprint", "service.namespace": "export-integration"}
    metrics = {metric.name: metric for scope in resource.scope_metrics for metric in scope.metrics}
    counter = metrics["attribution.connector.requests"].sum
    assert counter.aggregation_temporality == AGGREGATION_TEMPORALITY_DELTA
    requests = {
        next(
            attribute.value.string_value for attribute in point.attributes if attribute.key == "operation"
        ): point.as_int
        for point in counter.data_points
    }
    if expected_requests is None:
        expected_requests = {
            "create_attributor": 1,
            "ingest_observation": 1,
            "get_attribution": 1,
            "delete_attributor": 1,
        }
    assert requests == expected_requests
    assert sum(point.count for point in metrics["attribution.connector.request.duration"].histogram.data_points) == sum(
        expected_requests.values()
    )


@pytest.mark.parametrize("status", [200, 503], ids=["receiver-healthy", "receiver-rejecting"])
def test_real_attribution_and_persisted_diagnosis_are_unchanged_by_export(config, receiver, tmp_path, status):
    """A successful attribution reaches both real outputs even when metrics are rejected."""
    baseline_database = tmp_path / "baseline.db"
    baseline = checked_diagnosis(run_cli(config, baseline_database), baseline_database)
    assert receiver.received == []
    receiver.status = status
    database = tmp_path / "monitored.db"
    monitored = checked_diagnosis(run_cli(config, database, endpoint=receiver.endpoint), database)
    assert monitored == baseline
    assert receiver.received, "the configured exporter did not contact the receiver"
    assert {request[3] for request in receiver.received} == {status}
    if status == 200:
        check_final_push(receiver)


def test_a_recovered_receiver_accepts_new_runs_without_replaying_an_exited_runs_lost_delta(config, receiver, tmp_path):
    """Recovery restores export, not an unimplemented durable replay queue."""
    receiver.status = 503
    lost_database = tmp_path / "outage.db"
    during_outage = checked_diagnosis(run_cli(config, lost_database, endpoint=receiver.endpoint), lost_database)
    assert receiver.received
    assert {request[3] for request in receiver.received} == {503}
    receiver.received.clear()
    receiver.status = 200
    recovered_database = tmp_path / "recovered.db"
    recovered = checked_diagnosis(run_cli(config, recovered_database, endpoint=receiver.endpoint), recovered_database)
    assert recovered == during_outage
    check_final_push(receiver)  # Four requests from the new run, not eight from the two runs.


@pytest.mark.parametrize("listening", [False, True], ids=["connection-refused", "receiver-not-answering"])
def test_an_unreachable_or_unresponsive_receiver_preserves_real_attribution(config, tmp_path, listening):
    """Reserve the endpoint for the whole test; a hanging receiver cannot delay the run indefinitely."""
    baseline_database = tmp_path / "baseline.db"
    baseline = checked_diagnosis(run_cli(config, baseline_database), baseline_database)
    with socket.socket() as unavailable:
        unavailable.bind(("127.0.0.1", 0))
        if listening:
            unavailable.listen()
        endpoint = f"http://127.0.0.1:{unavailable.getsockname()[1]}"
        database = tmp_path / "unavailable.db"
        started = time.monotonic()
        # Outlast the five-second shutdown budget; do not shorten production bounds in this integration test.
        result = run_cli(config, database, endpoint=endpoint, export_timeout_seconds=60)
        elapsed = time.monotonic() - started
        if listening:
            # The POST stays queued while the CLI runs; this receiver never sends a response.
            unavailable.settimeout(1)
            try:
                connection, _ = unavailable.accept()
            except TimeoutError:
                pytest.fail("the unresponsive receiver did not receive an export connection", pytrace=False)
            with connection:
                connection.settimeout(1)
                with connection.makefile("rb") as request:
                    assert request.readline(4096).startswith(b"POST /v1/metrics ")
    assert checked_diagnosis(result, database) == baseline
    # Includes real attribution and interpreter startup, not just the SDK's shutdown call.
    assert elapsed < 15


@pytest.mark.parametrize("status", [200, 503], ids=["receiver-healthy", "receiver-rejecting"])
def test_strict_incomplete_evidence_keeps_its_failure_exit_with_export(config, receiver, tmp_path, status):
    """Use a real Service and the existing strict-mode failure, not a mocked exit or a training-job verdict."""
    (tmp_path / "syslog.jsonl").write_text("", encoding="utf-8")
    baseline_database = tmp_path / "baseline.db"
    baseline_result = run_cli(config, baseline_database, strict=True)
    assert baseline_result.returncode == 1, baseline_result.stderr
    baseline = read_attribution(baseline_result, baseline_database)
    assert receiver.received == []
    receiver.status = status
    database = tmp_path / "monitored.db"
    result = run_cli(config, database, endpoint=receiver.endpoint, strict=True)
    assert result.returncode == 1, result.stderr
    assert "--strict" in result.stderr
    monitored = read_attribution(result, database)
    assert baseline["evidence_status"] == monitored["evidence_status"] == "none"
    assert baseline["terminal_state"] == monitored["terminal_state"]
    assert baseline["sub_domain"] == monitored["sub_domain"]
    assert baseline["verdict"]["attribution_outcome"] == monitored["verdict"]["attribution_outcome"]
    assert baseline["connector_reports"] == monitored["connector_reports"]
    assert baseline["ingestion_reports"] == monitored["ingestion_reports"]
    assert receiver.received
    assert {request[3] for request in receiver.received} == {status}
    if status == 200:
        check_final_push(
            receiver, expected_requests={"create_attributor": 1, "get_attribution": 1, "delete_attributor": 1}
        )
