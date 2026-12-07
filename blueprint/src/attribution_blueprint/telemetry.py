# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Measure connector requests and query results through the optional OpenTelemetry provider."""

import inspect
import math
import os
import time
from collections.abc import Collection, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING
from urllib.parse import urlsplit, urlunsplit

import requests
from loguru import logger
from opentelemetry import metrics

if TYPE_CHECKING:
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.metrics.export import MetricReader

    from attribution_blueprint.push_exporter import PushExporter

_request_signature = inspect.signature(requests.Session.request)

_meter = metrics.get_meter("attribution_blueprint")
_requests = _meter.create_counter(
    "attribution.connector.requests", unit="{request}", description="Connector requests started."
)
_successes = _meter.create_counter(
    "attribution.connector.successes", unit="{request}", description="Connector requests that succeeded."
)
_errors = _meter.create_counter(
    "attribution.connector.errors", unit="{request}", description="Connector requests that failed."
)
_response_size = _meter.create_counter(
    "attribution.connector.response.size", unit="By", description="Decoded response bytes received."
)
_duration = _meter.create_histogram(
    "attribution.connector.request.duration",
    unit="s",
    description="Time spent on each connector request.",
    explicit_bucket_boundaries_advisory=[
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
    ],
)
_query_entries = _meter.create_histogram(
    "attribution.connector.query.entries",
    unit="{entry}",
    description="Log entries returned by each paginated query, across all of its pages.",
    explicit_bucket_boundaries_advisory=[0, 10, 100, 1_000, 5_000, 10_000, 25_000, 50_000, 100_000],
)
_query_pages = _meter.create_histogram(
    "attribution.connector.query.pages",
    unit="{page}",
    description="Pages fetched by each paginated query.",
    explicit_bucket_boundaries_advisory=[1, 2, 3, 5, 10, 20],
)
_query_truncations = _meter.create_counter(
    "attribution.connector.query.truncations",
    unit="{query}",
    description="Paginated queries that may have left entries unread, by reason.",
)
_query_series = _meter.create_histogram(
    "attribution.connector.query.series",
    unit="{series}",
    description="Series returned by each PromQL query.",
    explicit_bucket_boundaries_advisory=[0, 1, 10, 100, 1_000, 10_000],
)


class QueryTruncation(StrEnum):
    """Why a paginated query may have left entries unread."""

    PAGE_LIMIT = "page_limit"
    MISSING_TIMESTAMP = "missing_timestamp"
    TIMESTAMP_TIE = "timestamp_tie"
    WINDOW_START = "window_start"
    REQUEST_ERROR = "request_error"


def record_paginated_query(
    connector: str, operation: str, *, entries: int, pages: int, truncations: Collection[QueryTruncation] = ()
) -> None:
    """Record the result of one paginated log query.

    Args:
        connector: Fixed connector name.
        operation: Fixed query path.
        entries: Entries returned across all pages, before deduplication.
        pages: Requests issued, including a final empty page.
        truncations: Each reason the query may have left entries unread. Empty when it read the whole window.
    """
    labels = {"connector": connector, "operation": operation}
    _query_entries.record(entries, labels)
    _query_pages.record(pages, labels)
    for reason in set(truncations):
        _query_truncations.add(1, {**labels, "reason": reason})


def record_series(connector: str, operation: str, series: int) -> None:
    """Record the number of series that one PromQL query returned.

    Args:
        connector: Fixed connector name.
        operation: Fixed query path.
        series: Series in the successful result.
    """
    _query_series.record(series, {"connector": connector, "operation": operation})


ADDRESS_VARIABLE = "ATTRIBUTION_METRICS_ADDR"
OTLP_ENDPOINT_VARIABLE = "ATTRIBUTION_METRICS_OTLP_ENDPOINT"
# The longest the CLI waits at exit for its final push, so an unavailable receiver cannot hold up a run.
EXIT_PUSH_TIMEOUT_SECONDS = 5
_MISSING_EXTRA = "The metrics extra is not installed; install nvidia-attribution-blueprint[metrics]"
_SERVICE_NAME = "attribution-blueprint"
_METRICS_PATH = "/v1/metrics"
# The SDK's push interval setting and its default, checked before the SDK is known to be installed.
_INTERVAL_VARIABLE = "OTEL_METRIC_EXPORT_INTERVAL"
_SDK_DEFAULT_INTERVAL_MILLIS = "60000"


def enable_prometheus_endpoint(host: str, port: int) -> None:
    """Start a Prometheus scrape endpoint.

    Args:
        host: Address on which to listen.
        port: TCP port on which to listen.
    """
    reader = _prometheus_reader(host, port)
    from opentelemetry.sdk.metrics import MeterProvider  # the exporter checked above imports the SDK

    metrics.set_meter_provider(MeterProvider(metric_readers=[reader]))


def _prometheus_reader(host: str, port: int) -> "MetricReader":
    """Start the scrape endpoint and return the reader that serves it.

    Raises:
        RuntimeError: The metrics extra is not installed, or the endpoint cannot start.
    """
    try:
        from opentelemetry.exporter.prometheus import PrometheusMetricReader
        from prometheus_client import start_http_server
    except ImportError as error:
        raise RuntimeError(_MISSING_EXTRA) from error
    reader = PrometheusMetricReader()
    try:
        start_http_server(port, addr=host)
    except OSError as error:
        raise RuntimeError(f"Cannot start the metrics endpoint on {host}:{port}: {error.strerror or error}") from error
    logger.info("Connector metrics endpoint listening on {}:{}", host, port)
    return reader


def enable_prometheus_endpoint_from_env(environ: Mapping[str, str]) -> None:
    """Start the endpoint only when ATTRIBUTION_METRICS_ADDR is set.

    Args:
        environ: Environment variables for this process.
    """
    scrape = _scrape_address(environ)
    if scrape is not None:
        enable_prometheus_endpoint(*scrape)


def _scrape_address(environ: Mapping[str, str]) -> tuple[str, int] | None:
    """Return ATTRIBUTION_METRICS_ADDR's host and port (``host:port`` or ``[::1]:port``), or None if unset or empty.

    Raises:
        ValueError: The address is malformed.
    """
    address = environ.get(ADDRESS_VARIABLE)
    if address is None or address == "":
        return None
    host, _, port_text = address.rpartition(":")
    host = host.strip("[]")
    try:
        port = int(port_text)
        if host == "" or not 1 <= port <= 65535:
            raise ValueError
    except ValueError as error:
        raise ValueError(f"{ADDRESS_VARIABLE} must use host:port with a non-empty host and port in 1..65535") from error
    return host, port


class MetricsPush:
    """The OTLP metrics push of this process, which bounds the wait for its final push at exit."""

    def __init__(self, provider: "MeterProvider", exporter: "PushExporter") -> None:
        """Keep the provider whose readers include the push, and the exporter that the push sends with.

        Args:
            provider: The process-global meter provider that ``enable_metrics_from_env`` set.
            exporter: The exporter of the push.
        """
        self._provider = provider
        self._exporter = exporter

    def shutdown(self) -> None:
        """Push the final metrics and stop every reader, waiting at most ``EXIT_PUSH_TIMEOUT_SECONDS``.

        A failure to stop, and a last push that failed or did not finish, are logged as warnings, so they do not
        change the command's exit code.
        """
        try:
            self._provider.shutdown(timeout_millis=EXIT_PUSH_TIMEOUT_SECONDS * 10**3)
        except Exception as error:
            logger.warning("metrics push did not shut down cleanly: {}", error)
        self._exporter.warn_unless_last_push_succeeded()


def enable_metrics_from_env(environ: Mapping[str, str]) -> MetricsPush | None:
    """Start the metrics export that the environment asks for: a scrape endpoint, an OTLP push, both or neither.

    With ``ATTRIBUTION_METRICS_OTLP_ENDPOINT`` unset or empty, this only calls ``enable_prometheus_endpoint_from_env``.
    Otherwise the settings and the exporter's import are checked before either export starts, and metrics are pushed
    to that OTLP/HTTP receiver, beside the scrape endpoint when one is set. Either export sets the process-global meter
    provider.

    Args:
        environ: Environment variables for this process.

    Returns:
        The push to shut down before the process exits, or None when nothing is pushed.

    Raises:
        ValueError: A setting is malformed.
        RuntimeError: The metrics extra is not installed, or the scrape endpoint cannot start.
    """
    endpoint = environ.get(OTLP_ENDPOINT_VARIABLE)
    if endpoint is None or endpoint == "":
        enable_prometheus_endpoint_from_env(environ)
        return None
    url = _metrics_url(endpoint)
    try:  # read as the SDK reads it, which warns about a value that is not a number and uses 60 s
        interval = float(os.environ.get(_INTERVAL_VARIABLE, _SDK_DEFAULT_INTERVAL_MILLIS))
    except ValueError:
        pass
    else:
        if not 0 < interval < math.inf:  # the SDK would never push, or raise without naming the variable
            raise ValueError(f"{_INTERVAL_VARIABLE} must be a positive, finite number of milliseconds")
    scrape = _scrape_address(environ)
    # Checked before either export starts; the exporter imports the SDK.
    try:
        import opentelemetry.exporter.otlp.proto.http.metric_exporter  # noqa: F401
    except ImportError as error:
        raise RuntimeError(_MISSING_EXTRA) from error
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
    from opentelemetry.sdk.resources import SERVICE_NAME, OTELResourceDetector, Resource

    # Readers share one shutdown deadline; the scrape reader stops at once, so it goes first.
    readers = [] if scrape is None else [_prometheus_reader(*scrape)]
    exporter = _otlp_exporter(url)
    # Pushes every OTEL_METRIC_EXPORT_INTERVAL, which the reader reads from os.environ, and once more at shutdown.
    readers.append(PeriodicExportingMetricReader(exporter))
    # The detector applies OTEL_SERVICE_NAME and OTEL_RESOURCE_ATTRIBUTES from os.environ. Resource.create would
    # also add telemetry.sdk.* and a random service.instance.id, which a receiver makes a per-process label.
    resource = Resource({SERVICE_NAME: _SERVICE_NAME}).merge(OTELResourceDetector().detect())
    provider = MeterProvider(metric_readers=readers, resource=resource)
    metrics.set_meter_provider(provider)
    return MetricsPush(provider, exporter)


def _otlp_exporter(url: str) -> "PushExporter":
    """Return an exporter that pushes to ``url`` and counts each failed push in ``attribution.metrics.push.failures``.

    Unless ``OTEL_EXPORTER_OTLP_METRICS_TEMPORALITY_PREFERENCE`` is set to a non-blank value, counters and histograms
    are pushed as deltas, as its ``delta`` preset does: every run is a new process, whose cumulative values would
    restart at zero.

    The OTEL_* settings (headers, timeout, preference) are read from os.environ, as the SDK reads them.
    """
    from opentelemetry.sdk.environment_variables import OTEL_EXPORTER_OTLP_METRICS_TEMPORALITY_PREFERENCE
    from opentelemetry.sdk.metrics import Counter, Histogram, ObservableCounter
    from opentelemetry.sdk.metrics.export import AggregationTemporality

    from attribution_blueprint.push_exporter import PushExporter

    delta = None
    if os.environ.get(OTEL_EXPORTER_OTLP_METRICS_TEMPORALITY_PREFERENCE, "").strip() == "":
        delta = {kind: AggregationTemporality.DELTA for kind in (Counter, Histogram, ObservableCounter)}
    return PushExporter(_meter, endpoint=url, preferred_temporality=delta)


def _metrics_url(endpoint: str) -> str:
    """Return the OTLP/HTTP metrics URL for a receiver's base URL, such as ``http://collector:4318``.

    Raises:
        ValueError: The URL is malformed. The message leaves out the value, which may hold credentials.
    """
    try:
        parts = urlsplit(endpoint)
        port = parts.port  # raises ValueError unless the port is absent or a number in 0..65535
        if parts.scheme not in ("http", "https") or not parts.hostname or parts.query or parts.fragment or port == 0:
            raise ValueError
        path = parts.path.rstrip("/")
        if not path.endswith(_METRICS_PATH):
            path += _METRICS_PATH
        url = urlunsplit((parts.scheme, parts.netloc, path, "", ""))
        # The exporter sends with Requests, which rejects some hosts, such as ".collector", only when it sends.
        requests.Request("POST", url).prepare()
    except ValueError as error:
        raise ValueError(
            f"{OTLP_ENDPOINT_VARIABLE} must be an http or https URL with a valid host, an optional port in 1..65535 "
            "and no query or fragment, such as http://host:4318"
        ) from error
    return url


@dataclass
class _Call:
    """Response measurements supplied by the connector."""

    response_bytes: int | None = None
    error_type: str | None = None


@contextmanager
def track(connector: str, operation: str) -> Iterator[_Call]:
    """Record one request and preserve any exception from its body.

    Args:
        connector: Fixed connector name.
        operation: Fixed path, method, or command name.

    Returns:
        A context manager that yields mutable response measurements.
    """
    labels = {"connector": connector, "operation": operation}
    call = _Call()
    _requests.add(1, labels)
    start = time.perf_counter()
    try:
        yield call
    except BaseException as error:
        status = getattr(error, "status", None)
        call.error_type = str(status) if isinstance(status, int) and status > 0 else type(error).__name__
        # Generated API clients raise ApiException with the error body they already read.
        body = getattr(error, "body", None)
        if isinstance(body, str):
            body = body.encode("utf-8")
        if isinstance(body, bytes) and call.response_bytes is None:
            call.response_bytes = len(body)
        raise
    finally:
        elapsed = time.perf_counter() - start
        duration_labels = labels
        if call.error_type is not None:
            duration_labels = {**labels, "error.type": call.error_type}
            _errors.add(1, duration_labels)
        else:
            _successes.add(1, labels)
        _duration.record(elapsed, duration_labels)
        if call.response_bytes is not None:
            _response_size.add(call.response_bytes, labels)


class MeteredSession(requests.Session):
    """Measure HTTP calls without changing response or retry behavior."""

    def __init__(self, connector: str, operations: tuple[str, ...] = ()):
        """Use fixed paths to keep IDs out of metric labels.

        Args:
            connector: Fixed connector name.
            operations: Allowed API path suffixes.
        """
        super().__init__()
        self._connector = connector
        self._operations = operations

    def request(self, method, url, *args, **kwargs):
        """Measure one HTTP call, including its transport retries.

        Args:
            method: HTTP method.
            url: Request URL.
            *args: Positional session arguments.
            **kwargs: Keyword session arguments.

        Returns:
            The unchanged HTTP response.
        """
        path = urlsplit(url).path
        operation = next((allowed for allowed in self._operations if path.endswith(allowed)), method.upper())
        with track(self._connector, operation) as call:
            response = super().request(method, url, *args, **kwargs)
            if response.status_code >= 400:
                call.error_type = str(response.status_code)
            stream = _request_signature.bind(self, method, url, *args, **kwargs).arguments.get("stream")
            if stream is None:
                stream = self.stream
            if not stream:
                call.response_bytes = len(response.content)
            return response
