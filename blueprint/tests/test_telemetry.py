# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Check connector measurements without contacting a backend."""

import io
import re
import subprocess
import sys
from types import SimpleNamespace

import pytest
import requests
from opentelemetry import metrics

from attribution_blueprint import telemetry


def points(reader, connector, name):
    """Select measurements for one test connector.

    Args:
        reader: Metric reader for this process.
        connector: Connector name to select.
        name: Metric suffix to select.

    Returns:
        Matching data points.
    """
    data = reader.get_metrics_data()
    if data is None:
        return []
    return [
        point
        for resource in data.resource_metrics
        for scope in resource.scope_metrics
        for metric in scope.metrics
        if metric.name == f"attribution.connector.{name}"
        for point in metric.data.data_points
        if point.attributes.get("connector") == connector
    ]


def test_track_success(reader):
    """Record counts, bytes, duration, and fixed labels.

    Args:
        reader: Metric reader for this process.
    """
    with telemetry.track("track_success", "query") as call:
        call.response_bytes = 17

    labels = {"connector": "track_success", "operation": "query"}
    for name, expected in (("requests", 1), ("successes", 1), ("response.size", 17)):
        (point,) = points(reader, "track_success", name)
        assert point.value == expected
        assert point.attributes == labels
    assert points(reader, "track_success", "errors") == []
    (duration,) = points(reader, "track_success", "request.duration")
    assert duration.count == 1
    assert duration.sum >= 0
    assert duration.attributes == labels
    assert duration.explicit_bounds == (
        0.005,
        0.01,
        0.025,
        0.05,
        0.075,
        0.1,
        0.25,
        0.5,
        0.75,
        1,
        2.5,
        5,
        7.5,
        10,
        30,
        60,
        120,
    )


class StatusError(Exception):
    """Represent an API error with an HTTP status."""

    status = 503


@pytest.mark.parametrize("error, error_type", [(StatusError(), "503"), (ValueError(), "ValueError")])
def test_track_exception(reader, error, error_type):
    """Preserve exceptions and label both errors and duration.

    Args:
        reader: Metric reader for this process.
        error: Exception raised by the call.
        error_type: Expected error label.
    """
    connector = f"exception_{error_type}"
    with pytest.raises(type(error)) as raised:
        with telemetry.track(connector, "read"):
            raise error
    assert raised.value is error
    assert points(reader, connector, "requests")[0].value == 1
    assert points(reader, connector, "successes") == []
    assert points(reader, connector, "response.size") == []
    (failures,) = points(reader, connector, "errors")
    assert failures.value == 1
    labels = {"connector": connector, "operation": "read", "error.type": error_type}
    assert failures.attributes == labels
    (duration,) = points(reader, connector, "request.duration")
    assert duration.count == 1
    assert duration.attributes == labels


@pytest.mark.parametrize(
    "body, response_bytes, expected_size", [("héllo", None, 6), (None, None, None), (b"ignored", 3, 3)]
)
def test_track_exception_response_size(reader, body, response_bytes, expected_size):
    """Measure error bodies without replacing a recorded size.

    Args:
        reader: Metric reader for this process.
        body: Error body supplied by the client.
        response_bytes: Size already recorded by the connector.
        expected_size: Expected byte count, or None when no size is recorded.
    """
    connector = f"error_body_{expected_size}"
    error = StatusError()
    error.body = body
    with pytest.raises(StatusError) as raised:
        with telemetry.track(connector, "read") as call:
            call.response_bytes = response_bytes
            raise error
    assert raised.value is error
    sizes = points(reader, connector, "response.size")
    if expected_size is None:
        assert sizes == []
    else:
        (size,) = sizes
        assert size.value == expected_size


class FakeAdapter(requests.adapters.BaseAdapter):
    """Return a response or raise without opening a connection."""

    def __init__(self, status=200, body=b"hello", error=None):
        """Store the transport result.

        Args:
            status: HTTP response status.
            body: Decoded response body.
            error: Optional transport exception.
        """
        self.error = error
        self.response = requests.Response()
        self.response.status_code = status
        self.response.raw = io.BytesIO(body)

    def send(self, request, **kwargs):
        """Return the configured result.

        Args:
            request: Prepared HTTP request.
            **kwargs: Transport options.

        Returns:
            The configured response.
        """
        if self.error is not None:
            raise self.error
        self.response.request = request
        self.response.url = request.url
        return self.response

    def close(self):
        """No transport resources need cleanup."""


@pytest.mark.parametrize("status", [200, 404])
def test_session_response(reader, status):
    """Count HTTP errors without raising for status.

    Args:
        reader: Metric reader for this process.
        status: Response status to measure.
    """
    connector = f"session_{status}"
    adapter = FakeAdapter(status=status)
    with telemetry.MeteredSession(connector, ("/api/v1/query",)) as session:
        session.mount("http://", adapter)
        response = session.get("http://h/api/v1/query")
    assert response is adapter.response
    assert response.content == b"hello"
    labels = {"connector": connector, "operation": "/api/v1/query"}
    assert points(reader, connector, "requests")[0].value == 1
    (size,) = points(reader, connector, "response.size")
    assert size.value == 5
    assert size.attributes == labels
    metric = "errors" if status >= 400 else "successes"
    (result,) = points(reader, connector, metric)
    assert result.value == 1
    if status >= 400:
        labels["error.type"] = str(status)
        assert points(reader, connector, "successes") == []
    else:
        assert points(reader, connector, "errors") == []
    assert result.attributes == labels
    assert points(reader, connector, "request.duration")[0].attributes == labels


def test_session_connection_error(reader):
    """Record transport failures and preserve the exception.

    Args:
        reader: Metric reader for this process.
    """
    error = requests.ConnectionError("connection failed")
    with telemetry.MeteredSession("connection_error") as session:
        session.mount("http://", FakeAdapter(error=error))
        with pytest.raises(requests.ConnectionError) as raised:
            session.get("http://h/")
    assert raised.value is error
    (failure,) = points(reader, "connection_error", "errors")
    assert failure.value == 1
    assert failure.attributes["error.type"] == "ConnectionError"


@pytest.mark.parametrize(
    "method,path,operation",
    [
        ("get", "/prefix/api/v1/query", "/api/v1/query"),
        ("get", "/v1/jobs/12345", "GET"),
        ("post", "/api/v1/query_range", "POST"),
    ],
)
def test_session_path_guard(reader, method, path, operation):
    """Allow base prefixes without recording arbitrary paths.

    Args:
        reader: Metric reader for this process.
        method: HTTP method.
        path: Requested URL path.
        operation: Expected operation label.
    """
    connector = f"path_{operation}"
    with telemetry.MeteredSession(connector, ("/api/v1/query",)) as session:
        session.mount("http://", FakeAdapter())
        session.request(method, f"http://h{path}")
    assert points(reader, connector, "requests")[0].attributes["operation"] == operation


@pytest.mark.parametrize(
    "case, session_stream, args, kwargs, expected_stream",
    [
        ("keyword", False, (), {"stream": True}, True),
        ("session", True, (), {}, True),
        ("positional", False, (None, None, None, None, None, None, None, True, None, None, True), {}, True),
        ("override", True, (), {"stream": False}, False),
    ],
)
def test_session_stream_does_not_read_body(reader, case, session_stream, args, kwargs, expected_stream):
    """Read bodies and record their size only when streaming is disabled.

    Args:
        reader: Metric reader for this process.
        case: Unique name for this test case.
        session_stream: Session default for streaming.
        args: Positional request arguments after the URL.
        kwargs: Keyword request arguments.
        expected_stream: Whether the response body must remain unread.
    """
    connector = f"stream_{case}"
    adapter = FakeAdapter()
    with telemetry.MeteredSession(connector) as session:
        session.stream = session_stream
        session.mount("http://", adapter)
        response = session.request("GET", "http://h/", *args, **kwargs)
        if expected_stream is True:
            assert response.raw.tell() == 0
            assert points(reader, connector, "response.size") == []
        else:
            assert response.raw.tell() == 5
            assert response.content == b"hello"
            (size,) = points(reader, connector, "response.size")
            assert size.value == 5
        assert points(reader, connector, "successes")[0].value == 1


def test_prometheus_endpoint():
    """Verify the actual scrape names in a separate provider process."""
    pytest.importorskip("opentelemetry.exporter.prometheus")
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            """
import os
import socket
from urllib.request import ProxyHandler, build_opener
from attribution_blueprint.operational_metrics import PassMetrics
from attribution_blueprint.operations import EvidenceCount
from attribution_blueprint.reporting import RecordLog
from attribution_blueprint.telemetry import (
    QueryTruncation,
    enable_prometheus_endpoint_from_env,
    record_paginated_query,
    record_series,
    track,
)

with socket.socket() as sock:
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
os.environ["ATTRIBUTION_METRICS_ADDR"] = f"127.0.0.1:{port}"
enable_prometheus_endpoint_from_env(os.environ)
with track("scrape_test", "read") as call:
    call.response_bytes = 12
try:
    with track("scrape_test", "read"):
        raise ValueError("failed")
except ValueError:
    pass
record_paginated_query("scrape_test", "read", entries=3, pages=1, truncations={QueryTruncation.PAGE_LIMIT})
record_series("scrape_test", "read", 2)
RecordLog(None).drop(RuntimeError())
pass_metrics = PassMetrics(installation="site-a", config="hourly")
pass_metrics.started()
nothing = {"discovered": 0, "started": 0, "attributed": 0, "succeeded": 0, "failed": 0, "conflicted": 0}
skipped_events = {"filtered": 1, "malformed": 0, "redeliveries": 0, "superseded": 0}
pass_metrics.finished({"status": "no_work", "counts": nothing, "skipped_events": skipped_events, "stage_ms": {"discover": 5}})
# a running pass, with work left
PassMetrics(installation="site-a", config="nightly").progressed({**nothing, "discovered": 1}, 0.0)
pass_metrics.collected({"evidence_source": "applog", "status": "ok"})
pass_metrics.ingested({"evidence_source": "applog", "status": "accepted", "counts": dict.fromkeys(EvidenceCount, 0)})
with build_opener(ProxyHandler({})).open(f"http://127.0.0.1:{port}/metrics", timeout=5) as response:
    print(response.read().decode())
""",
        ],
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    for name in (
        "attribution_connector_requests_total",
        "attribution_connector_successes_total",
        "attribution_connector_errors_total",
        "attribution_connector_response_size_bytes_total",
        "attribution_connector_request_duration_seconds_bucket",
        "attribution_connector_request_duration_seconds_sum",
        "attribution_connector_request_duration_seconds_count",
        "attribution_connector_query_entries_bucket",
        "attribution_connector_query_pages_bucket",
        "attribution_connector_query_series_bucket",
        "attribution_connector_query_truncations_total",
        "attribution_reporting_dropped_total",
        "attribution_reporting_last_dropped_timestamp_seconds",
        "attribution_passes_total",
        "attribution_pass_last_started_timestamp_seconds",
        "attribution_pass_last_finished_timestamp_seconds",
        "attribution_pass_last_progress_timestamp_seconds",
        "attribution_contexts_discovered",
        "attribution_contexts_started",
        "attribution_contexts_finished",
        "attribution_contexts_succeeded",
        "attribution_contexts_remaining",
        "attribution_contexts_oldest_remaining_age_seconds",
        "attribution_discovery_skipped_events",
        "attribution_pass_running",
        "attribution_stage_duration_seconds_bucket",
        "attribution_stage_duration_seconds_sum",
        "attribution_stage_duration_seconds_count",
        "attribution_evidence_collections_total",
        "attribution_evidence_last_collected_timestamp_seconds",
        "attribution_evidence_ingestions_total",
        "attribution_evidence_last_ingested_timestamp_seconds",
        "attribution_evidence_observations_total",
        "attribution_evidence_entries_total",
    ):
        assert re.search(rf"^{name}[{{ ]", result.stdout, flags=re.M), name  # a series of exactly this name
    # the drop counter's HELP text
    assert "Operational records that were invalid or could not be built or written." in result.stdout
    assert 'connector="scrape_test"' in result.stdout
    assert 'operation="read"' in result.stdout
    assert 'error_type="ValueError"' in result.stdout
    assert 'reason="page_limit"' in result.stdout


def test_prometheus_endpoint_bind_error(mocker):
    """Report the address without setting a provider when the server cannot bind.

    Args:
        mocker: Pytest mock helper.

    Returns:
        None.
    """
    pytest.importorskip("opentelemetry.exporter.prometheus")
    error = OSError(98, "Address already in use")
    mocker.patch("prometheus_client.start_http_server", side_effect=error)
    set_provider = mocker.patch.object(metrics, "set_meter_provider")
    with pytest.raises(RuntimeError, match=r"127\.0\.0\.1:9464.*Address already in use") as raised:
        telemetry.enable_prometheus_endpoint("127.0.0.1", 9464)
    assert raised.value.__cause__ is error
    set_provider.assert_not_called()


def test_cli_prometheus_endpoint_bind_error(monkeypatch, mocker):
    """Turn a metrics bind failure into a CLI argument error.

    Args:
        monkeypatch: Pytest patch helper.
        mocker: Pytest mock helper.

    Returns:
        None.
    """
    pytest.importorskip("opentelemetry.exporter.prometheus")
    from attribution_blueprint.cli import main

    mocker.patch("prometheus_client.start_http_server", side_effect=OSError(98, "Address already in use"))
    mocker.patch.object(metrics, "set_meter_provider")
    monkeypatch.setenv("ATTRIBUTION_METRICS_ADDR", "127.0.0.1:9464")
    with pytest.raises(SystemExit) as raised:
        main(["--config", "/nonexistent.toml"])
    assert raised.value.code == 2


def test_missing_metrics_extra(monkeypatch):
    """Explain how to install a missing exporter.

    Args:
        monkeypatch: Pytest patch helper.
    """
    monkeypatch.setitem(sys.modules, "opentelemetry.exporter.prometheus", None)
    with pytest.raises(RuntimeError, match=r"nvidia-attribution-blueprint\[metrics\]"):
        telemetry.enable_prometheus_endpoint("127.0.0.1", 9464)


@pytest.mark.parametrize("address", ["9464", "host:", "host:abc", "host:70000", ":9464", "host:0"])
def test_invalid_address(address, mocker):
    """Reject bad addresses before starting an endpoint.

    Args:
        address: Invalid environment value.
        mocker: Pytest mock helper.
    """
    enable = mocker.patch.object(telemetry, "enable_prometheus_endpoint")
    with pytest.raises(ValueError, match="ATTRIBUTION_METRICS_ADDR.*host:port"):
        telemetry.enable_prometheus_endpoint_from_env({"ATTRIBUTION_METRICS_ADDR": address})
    enable.assert_not_called()


@pytest.mark.parametrize("environ", [{}, {"ATTRIBUTION_METRICS_ADDR": ""}])
def test_endpoint_default_off(environ, mocker):
    """Keep an unset or empty address free of side effects.

    Args:
        environ: Environment variables to parse.
        mocker: Pytest mock helper.
    """
    enable = mocker.patch.object(telemetry, "enable_prometheus_endpoint")
    telemetry.enable_prometheus_endpoint_from_env(environ)
    enable.assert_not_called()


def test_ipv6_address(mocker):
    """Remove IPv6 brackets before starting the endpoint.

    Args:
        mocker: Pytest mock helper.
    """
    enable = mocker.patch.object(telemetry, "enable_prometheus_endpoint")
    telemetry.enable_prometheus_endpoint_from_env({"ATTRIBUTION_METRICS_ADDR": "[::1]:9464"})
    enable.assert_called_once_with("::1", 9464)


def test_noop_default():
    """Run measurements without an SDK provider or warnings."""
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            """
from attribution_blueprint.telemetry import track
with track("noop", "read") as call:
    call.response_bytes = 12
""",
        ],
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    assert result.stderr == ""


def test_attribution_create_response_size(reader, mocker):
    """Measure service response bytes through the generated client.

    Args:
        reader: Metric reader for this process.
        mocker: Pytest mock helper.
    """
    from nvidia_attribution_client import AttributorInfoV2

    from attribution_blueprint.connectors.attribution import AttributionConnector

    body = b'{"attributor_id":"metrics-test","model_type":"NewResponseV2"}'
    mocker.patch(
        "nvidia_attribution_client.rest.RESTClientObject.request",
        return_value=SimpleNamespace(
            status=201, reason="Created", data=body, headers={"content-type": "application/json"}, read=lambda: body
        ),
    )
    info = AttributorInfoV2.model_validate(
        {
            "workload": {
                "id": "metrics-test",
                "type": "slurm",
                "status": "FAILED",
                "name": "test",
                "username": "test",
                "framework": "",
                "nodes": {},
                "timezone": "UTC",
                "job_start_time": "2026-05-01T12:00:00+00:00",
            },
            "metadata": {"cluster": "", "agent": "test", "tenant": "", "ruleset": ""},
        }
    )
    assert AttributionConnector("http://h").create_attributor(info) == "metrics-test"
    (size,) = points(reader, "attribution_service", "response.size")
    assert size.value == len(body)
    assert size.attributes == {"connector": "attribution_service", "operation": "create_attributor"}


@pytest.mark.parametrize("status", [422, 503])
def test_attribution_error_response_size(reader, mocker, status):
    """Count error response bytes through the generated client.

    Args:
        reader: Metric reader for this process.
        mocker: Pytest mock helper.
        status: HTTP error status to measure.
    """
    from nvidia_attribution_client import ApiException, AttributorInfoV2

    from attribution_blueprint.connectors.attribution import AttributionConnector

    body = b'{"detail":[]}'
    mocker.patch(
        "nvidia_attribution_client.rest.RESTClientObject.request",
        return_value=SimpleNamespace(
            status=status, reason="Error", data=body, headers={"content-type": "application/json"}, read=lambda: body
        ),
    )
    info = AttributorInfoV2.model_validate(
        {
            "workload": {
                "id": "metrics-test",
                "type": "slurm",
                "status": "FAILED",
                "name": "test",
                "username": "test",
                "framework": "",
                "nodes": {},
                "timezone": "UTC",
                "job_start_time": "2026-05-01T12:00:00+00:00",
            },
            "metadata": {"cluster": "", "agent": "test", "tenant": "", "ruleset": ""},
        }
    )
    before = sum(
        point.value
        for point in points(reader, "attribution_service", "response.size")
        if point.attributes["operation"] == "create_attributor"
    )
    with pytest.raises(ApiException) as raised:
        AttributionConnector("http://h").create_attributor(info)
    assert raised.value.status == status
    (failure,) = [
        point
        for point in points(reader, "attribution_service", "errors")
        if point.attributes["operation"] == "create_attributor" and point.attributes["error.type"] == str(status)
    ]
    assert failure.value == 1
    after = sum(
        point.value
        for point in points(reader, "attribution_service", "response.size")
        if point.attributes["operation"] == "create_attributor"
    )
    assert after - before == len(body)


def test_kubernetes_error_response_size(reader, mocker):
    """Preserve API errors and count the response bytes they carry.

    Args:
        reader: Metric reader for this process.
        mocker: Pytest mock helper.
    """
    from kubernetes.client.exceptions import ApiException

    from attribution_blueprint.kubernetes.client import _set_default_request_timeout

    error = ApiException(
        http_resp=SimpleNamespace(status=403, reason="Forbidden", data=b"denied", getheaders=lambda: {})
    )
    client = SimpleNamespace(call_api=mocker.Mock(side_effect=error))
    _set_default_request_timeout(client, 15)
    method = "ERROR_RESPONSE"
    before = sum(
        point.value
        for point in points(reader, "kubernetes", "response.size")
        if point.attributes["operation"] == method
    )
    with pytest.raises(ApiException) as raised:
        client.call_api("/api/v1/pods", method, _preload_content=False)
    assert raised.value is error
    (failure,) = [point for point in points(reader, "kubernetes", "errors") if point.attributes["operation"] == method]
    assert failure.value == 1
    assert failure.attributes["error.type"] == "403"
    (size,) = [
        point for point in points(reader, "kubernetes", "response.size") if point.attributes["operation"] == method
    ]
    assert size.value - before == 6


def test_kubernetes_response_size(reader, mocker):
    """Measure bytes for a DynamicClient request that does not stream.

    Args:
        reader: Metric reader for this process.
        mocker: Pytest mock helper.
    """
    from attribution_blueprint.kubernetes.client import _set_default_request_timeout

    response = mocker.Mock(data=b"body")
    client = SimpleNamespace(call_api=mocker.Mock(return_value=response))
    _set_default_request_timeout(client, 15)
    assert (
        client.call_api("/api/v1/pods", "GET", {}, [("labelSelector", "a=b")], {}, _preload_content=False) is response
    )
    (size,) = [
        point for point in points(reader, "kubernetes", "response.size") if point.attributes["operation"] == "GET"
    ]
    assert size.value == 4
    assert size.attributes == {"connector": "kubernetes", "operation": "GET"}


@pytest.mark.parametrize("keyword", [False, True])
def test_kubernetes_response_size_without_query_params(reader, mocker, keyword):
    """Count response bytes when query parameters are None.

    Args:
        reader: Metric reader for this process.
        mocker: Pytest mock helper.
        keyword: Whether to pass query parameters by keyword.
    """
    from attribution_blueprint.kubernetes.client import _set_default_request_timeout

    response = SimpleNamespace(data=b"body")
    client = SimpleNamespace(call_api=mocker.Mock(return_value=response))
    _set_default_request_timeout(client, 15)
    method = f"NO_QUERY_PARAMS_{keyword}"
    if keyword is True:
        result = client.call_api("/api/v1/pods", method, query_params=None, _preload_content=False)
    else:
        result = client.call_api("/api/v1/pods", method, {}, None, {}, _preload_content=False)
    assert result is response
    (size,) = [
        point for point in points(reader, "kubernetes", "response.size") if point.attributes["operation"] == method
    ]
    assert size.value == 4


@pytest.mark.parametrize("body, expected_size", [(None, None), ("body", None), (b"", 0)])
def test_kubernetes_response_body_types(reader, mocker, body, expected_size):
    """Record only byte bodies, including an empty byte body.

    Args:
        reader: Metric reader for this process.
        mocker: Pytest mock helper.
        body: Response data supplied by the client.
        expected_size: Expected byte count, or None when no size is recorded.
    """
    from attribution_blueprint.kubernetes.client import _set_default_request_timeout

    response = SimpleNamespace(data=body)
    client = SimpleNamespace(call_api=mocker.Mock(return_value=response))
    _set_default_request_timeout(client, 15)
    method = f"BODY_TYPE_{type(body).__name__}"
    assert client.call_api("/api/v1/pods", method, _preload_content=False) is response
    sizes = [
        point for point in points(reader, "kubernetes", "response.size") if point.attributes["operation"] == method
    ]
    if expected_size is None:
        assert sizes == []
    else:
        (size,) = sizes
        assert size.value == expected_size


@pytest.mark.parametrize("query_params", [[("watch", True)], [("follow", True)]])
@pytest.mark.parametrize("keyword", [False, True])
def test_kubernetes_stream_without_reading_response_body(reader, mocker, query_params, keyword):
    """Leave watch and log-follow response bodies unread.

    Args:
        reader: Metric reader for this process.
        mocker: Pytest mock helper.
        query_params: Query parameters that identify a stream.
        keyword: Whether to pass query parameters by keyword.
    """
    from attribution_blueprint.kubernetes.client import _set_default_request_timeout

    response = mocker.Mock()
    type(response).data = mocker.PropertyMock(side_effect=AssertionError("Response body must not be read"))
    client = SimpleNamespace(call_api=mocker.Mock(return_value=response))
    _set_default_request_timeout(client, 15)
    method = f"STREAM_{query_params[0][0]}_{keyword}"
    if keyword is True:
        result = client.call_api("/api/v1/pods", method, query_params=query_params, _preload_content=False)
    else:
        result = client.call_api("/api/v1/pods", method, {}, query_params, {}, _preload_content=False)
    assert result is response
    assert [
        point for point in points(reader, "kubernetes", "response.size") if point.attributes["operation"] == method
    ] == []


def test_kubernetes_timeout_without_reading_preloaded_response(reader, mocker):
    """Retain timeouts and method forms without reading preloaded responses.

    Args:
        reader: Metric reader for this process.
        mocker: Pytest mock helper.

    Returns:
        None.
    """
    from attribution_blueprint.kubernetes.client import _set_default_request_timeout

    response = mocker.Mock()
    type(response).data = mocker.PropertyMock(side_effect=AssertionError("Response body must not be read"))
    transport = mocker.Mock(return_value=response)
    client = SimpleNamespace(call_api=transport)
    _set_default_request_timeout(client, 15)
    assert client.call_api("/apis", "GET", _request_timeout=None) is response
    transport.assert_called_once_with("/apis", "GET", _request_timeout=15)
    assert client.call_api(resource_path="/apis", method="POST", _preload_content=True, _request_timeout=3) is response
    transport.assert_called_with(resource_path="/apis", method="POST", _preload_content=True, _request_timeout=3)
    assert [
        point for point in points(reader, "kubernetes", "response.size") if point.attributes["operation"] == "POST"
    ] == []
    assert any(point.attributes["operation"] == "POST" for point in points(reader, "kubernetes", "requests"))


def query_totals(reader, connector):
    """Sum query-result measurements for one connector.

    Args:
        reader: Metric reader for this process.
        connector: Connector name to select.

    Returns:
        Totals keyed by measurement, with truncations keyed by reason.
    """
    entries = points(reader, connector, "query.entries")
    totals = {
        "queries": sum(point.count for point in entries),
        "entries": sum(point.sum for point in entries),
        "pages": sum(point.sum for point in points(reader, connector, "query.pages")),
    }
    for point in points(reader, connector, "query.truncations"):
        totals[point.attributes["reason"]] = point.value
    return totals


def query_delta(reader, connector, run):
    """Measure what one call adds to a connector's cumulative query totals.

    Args:
        reader: Metric reader for this process.
        connector: Connector name to select.
        run: Call that issues the query.

    Returns:
        Non-zero increases keyed as in query_totals.
    """
    before = query_totals(reader, connector)
    run()
    after = query_totals(reader, connector)
    return {key: value - before.get(key, 0) for key, value in after.items() if value != before.get(key, 0)}


def victorialogs_page(*rows):
    """Build a VictoriaLogs NDJSON response.

    Args:
        *rows: `(timestamp, message)` pairs.

    Returns:
        A response stand-in whose text holds the rows.
    """
    text = "\n".join(f'{{"_time": "{timestamp}", "_msg": "{message}"}}' for timestamp, message in rows)
    return SimpleNamespace(text=text, raise_for_status=lambda: None)


@pytest.mark.parametrize(
    "responses, expected",
    [
        ([victorialogs_page(("2026-01-15T05:00:20Z", "one"))], {"queries": 1, "entries": 1, "pages": 1}),
        (
            [
                victorialogs_page(("2026-01-15T05:00:20Z", "one"), ("2026-01-15T05:00:10Z", "two")),
                victorialogs_page(("2026-01-15T05:00:10Z", "two"), ("2026-01-15T05:00:09Z", "three")),
            ],
            {"queries": 1, "entries": 4, "pages": 2, "page_limit": 1},
        ),
        (
            [SimpleNamespace(text='{"_msg": "one"}\n{"_msg": "two"}', raise_for_status=lambda: None)],
            {"queries": 1, "entries": 2, "pages": 1, "missing_timestamp": 1},
        ),
        (
            [
                victorialogs_page(("2026-01-15T05:00:10Z", "one"), ("2026-01-15T05:00:10Z", "two")),
                victorialogs_page(("2026-01-15T05:00:10Z", "one"), ("2026-01-15T05:00:10Z", "two")),
            ],
            {"queries": 1, "entries": 4, "pages": 2, "timestamp_tie": 1, "page_limit": 1},
        ),
        (
            [
                victorialogs_page(("2026-01-15T00:00:05Z", "one"), ("2026-01-15T00:00:00Z", "two")),
                victorialogs_page(("2026-01-15T00:00:00Z", "two"), ("2026-01-15T00:00:00Z", "three")),
            ],
            {"queries": 1, "entries": 4, "pages": 2, "timestamp_tie": 1},
        ),
        ([SimpleNamespace(text="", raise_for_status=lambda: None)], {"queries": 1, "pages": 1}),
        (
            [SimpleNamespace(text="not-json\n[]", raise_for_status=lambda: None)],
            {"queries": 1, "pages": 1, "missing_timestamp": 1},
        ),
        (
            [
                victorialogs_page(("2026-01-15T05:00:20Z", "one"), ("2026-01-15T05:00:10Z", "two")),
                requests.ConnectionError("connection reset"),
            ],
            {"queries": 1, "entries": 2, "pages": 2, "request_error": 1},
        ),
    ],
    ids=[
        "unsaturated",
        "page-limit",
        "no-timestamp",
        "timestamp-tie",
        "tie-at-window-start",
        "empty",
        "malformed-only",
        "request-error",
    ],
)
def test_victorialogs_query_records_entries_pages_and_truncation(reader, mocker, responses, expected):
    """Count a truncated VictoriaLogs query by each reason it may have left entries unread.

    Args:
        reader: Metric reader for this process.
        mocker: Pytest mock helper.
        responses: Pages the backend returns.
        expected: Increases in the query totals.
    """
    from contextlib import suppress
    from datetime import UTC, datetime

    from attribution_blueprint.connectors.logs.victorialogs import VictoriaLogsConnector
    from attribution_blueprint.exceptions import PartialCollectionError
    from attribution_blueprint.types import Source

    mocker.patch("requests.Session.post", side_effect=responses)
    source = VictoriaLogsConnector(
        endpoint="http://victorialogs.example",
        source=Source.SYSLOG,
        templates={Source.SYSLOG: ["*"]},
        limit=2,
        max_pages=2,
    )
    context = {
        "id": "job-1",
        "start_time": datetime(2026, 1, 15, 0, 0, tzinfo=UTC),
        "end_time": datetime(2026, 1, 15, 10, 0, tzinfo=UTC),
    }

    def collect():
        with suppress(PartialCollectionError):
            source.collect(context)

    assert query_delta(reader, "victorialogs", collect) == expected


@pytest.mark.parametrize(
    "offsets, expected",
    [
        ([(20, 10), (9, 8)], {"queries": 1, "entries": 4, "pages": 2, "page_limit": 1}),
        ([(1, 0), (0, 0)], {"queries": 1, "entries": 4, "pages": 2, "timestamp_tie": 1}),
    ],
    ids=["page-limit", "tie-at-window-start"],
)
def test_loki_query_records_truncation(reader, mocker, monkeypatch, offsets, expected):
    """Count a Loki query whose full pages may have left entries unread.

    Args:
        reader: Metric reader for this process.
        mocker: Pytest mock helper.
        monkeypatch: Pytest patch helper.
        offsets: Entry offsets from the window start in each page, newest first.
        expected: Increases in the query totals.
    """
    from contextlib import suppress
    from datetime import UTC, datetime

    from attribution_blueprint.connectors.auth import TokenAuth
    from attribution_blueprint.connectors.logs.loki import LokiConnector, connector
    from attribution_blueprint.exceptions import PartialCollectionError
    from attribution_blueprint.types import Source

    monkeypatch.setattr(connector, "MAX_PAGES", 2)
    start_ns = 1_777_636_800_000_000_000
    page = mocker.Mock()
    page.json.side_effect = [
        {"data": {"result": [{"stream": {}, "values": [[str(start_ns + offset), "line"] for offset in pair]}]}}
        for pair in offsets
    ]
    mocker.patch("requests.Session.post", return_value=page)
    source = LokiConnector(
        endpoint="http://loki.example",
        auth=TokenAuth("placeholder"),
        source=Source.SYSLOG,
        query_kwargs={},
        templates={Source.SYSLOG: ['{{job="example"}}']},
        limit=2,
    )
    context = {
        "id": "job-1",
        "start_time": datetime(2026, 5, 1, 12, 0, tzinfo=UTC),
        "end_time": datetime(2026, 5, 1, 12, 30, tzinfo=UTC),
    }

    def collect():
        with suppress(PartialCollectionError):
            source.collect(context)

    assert query_delta(reader, "loki", collect) == expected


def promql_series(reader):
    """Return the query count and series total recorded for instant PromQL queries.

    Args:
        reader: Metric reader for this process.

    Returns:
        Cumulative histogram count and sum.
    """
    selected = [
        point for point in points(reader, "promql", "query.series") if point.attributes["operation"] == "/api/v1/query"
    ]
    return sum(point.count for point in selected), sum(point.sum for point in selected)


@pytest.mark.parametrize(
    "payload, expected",
    [
        (
            {
                "status": "success",
                "data": {"resultType": "vector", "result": [{"metric": {}}, {"metric": {}}, {"metric": {}}]},
            },
            (1, 3),
        ),
        ({"status": "success", "data": {"resultType": "vector", "result": []}}, (1, 0)),
        ({"status": "success", "data": {"resultType": "scalar", "result": [0, "1"]}}, (0, 0)),
        ({"status": "success", "data": {"resultType": "string", "result": [0, "up"]}}, (0, 0)),
        ({"status": "error", "error": "query timeout"}, (0, 0)),
        ({"status": "success", "data": {"result": {}}}, (0, 0)),
        ({"status": "success", "data": {"result": ""}}, (0, 0)),
        ({"status": "success", "data": {"result": None}}, (0, 0)),
        ({"status": "success", "data": {}}, (0, 0)),
    ],
    ids=[
        "three-series",
        "empty",
        "scalar-type",
        "string-type",
        "api-error",
        "object-result",
        "string-result",
        "null-result",
        "missing-result",
    ],
)
def test_promql_query_records_series_only_for_successful_results(reader, mocker, payload, expected):
    """Record the series count of each successful PromQL query.

    Args:
        reader: Metric reader for this process.
        mocker: Pytest mock helper.
        payload: Prometheus API response body.
        expected: Increase in recorded queries and in the series total.
    """
    from attribution_blueprint.connectors.metrics.promql.client import PrometheusClient

    response = mocker.Mock()
    response.json.return_value = payload
    mocker.patch("requests.Session.post", return_value=response)
    queries, series = promql_series(reader)
    PrometheusClient(endpoint="http://prometheus.example").query(name="up", query="up", timestamp=0)
    after_queries, after_series = promql_series(reader)
    assert (after_queries - queries, after_series - series) == expected
