# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Measure connector requests and query results through the optional OpenTelemetry provider."""

import inspect
import threading
import time
from collections.abc import Collection, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from enum import StrEnum
from typing import Any
from urllib.parse import SplitResult, urlsplit

import requests
from loguru import logger
from opentelemetry import metrics

from attribution_blueprint.build_info import installed_version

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


_MISSING_EXTRA = "The metrics extra is not installed; install nvidia-attribution-blueprint[metrics]"
OTLP_ENDPOINT_VARIABLE = "ATTRIBUTION_METRICS_OTLP_ENDPOINT"
TRACES_ENDPOINT_VARIABLE = "ATTRIBUTION_TRACES_OTLP_ENDPOINT"
# The longest a process waits at exit to push its final metrics, so a monitoring outage cannot hold up a run.
EXIT_FLUSH_MILLIS = 5_000


def enable_prometheus_endpoint(host: str, port: int) -> None:
    """Start a Prometheus scrape endpoint.

    Args:
        host: Address on which to listen.
        port: TCP port on which to listen.
    """
    try:
        from opentelemetry.sdk.metrics import MeterProvider
    except ImportError as error:
        raise RuntimeError(_MISSING_EXTRA) from error
    metrics.set_meter_provider(MeterProvider(metric_readers=[_prometheus_reader(host, port)]))


def enable_prometheus_endpoint_from_env(environ: Mapping[str, str]) -> None:
    """Start the endpoint only when ATTRIBUTION_METRICS_ADDR is set.

    Args:
        environ: Environment variables for this process.
    """
    address = environ.get("ATTRIBUTION_METRICS_ADDR")
    if address is None or address == "":
        return
    enable_prometheus_endpoint(*_parse_address(address))


def check_export_settings(environ: Mapping[str, str]) -> None:
    """Check every metrics and traces export setting, so a malformed one stops the CLI before any export starts.

    Args:
        environ: Environment variables for this process.

    Raises:
        ValueError: A setting is malformed.
    """
    if address := environ.get("ATTRIBUTION_METRICS_ADDR"):
        _parse_address(address)
    if endpoint := environ.get(OTLP_ENDPOINT_VARIABLE):
        _metrics_url(endpoint)
    if endpoint := environ.get(TRACES_ENDPOINT_VARIABLE):
        _signal_url(endpoint, "traces", TRACES_ENDPOINT_VARIABLE)


class MetricsExport:
    """The metric export this process started; ``shutdown`` pushes the final values before the process exits."""

    def __init__(self, provider: Any = None) -> None:
        self._provider = provider

    def shutdown(self) -> None:
        """Push final metrics and stop, within ``EXIT_FLUSH_MILLIS``; a failure is logged, never raised."""
        if self._provider is None:
            return
        provider, self._provider = self._provider, None
        try:
            provider.shutdown(timeout_millis=EXIT_FLUSH_MILLIS)
        except Exception as error:
            logger.warning(f"final metrics were not exported: {type(error).__name__}")


def enable_metrics_from_env(environ: Mapping[str, str]) -> MetricsExport:
    """Start the metric export that the environment asks for: a scrape endpoint, an OTLP push, both or neither.

    ``ATTRIBUTION_METRICS_ADDR`` starts the scrape endpoint. ``ATTRIBUTION_METRICS_OTLP_ENDPOINT``, the base URL of
    an OTLP/HTTP receiver, pushes metrics periodically and once more when the process exits, so a run shorter than
    a scrape interval still reports. The exporter reads the standard ``OTEL_EXPORTER_OTLP_*`` settings, such as
    headers and certificates, and ``OTEL_METRIC_EXPORT_INTERVAL``.

    Args:
        environ: Environment variables for this process.

    Returns:
        The export, to shut down before exit.

    Raises:
        ValueError: A setting is malformed.
        RuntimeError: The metrics extra is missing or the endpoint cannot start.
    """
    address = environ.get("ATTRIBUTION_METRICS_ADDR") or ""
    endpoint = environ.get(OTLP_ENDPOINT_VARIABLE) or ""
    if not address and not endpoint:
        return MetricsExport()
    url = _metrics_url(endpoint) if endpoint else ""
    try:
        from opentelemetry.sdk.metrics import MeterProvider
        from opentelemetry.sdk.resources import Resource
    except ImportError as error:
        raise RuntimeError(_MISSING_EXTRA) from error
    readers = []
    if address:
        readers.append(_prometheus_reader(*_parse_address(address)))
    if url:
        readers.append(_otlp_reader(url, environ))
    resource = Resource.create({"service.name": "attribution-blueprint", "service.version": installed_version()})
    provider = MeterProvider(metric_readers=readers, resource=resource)
    metrics.set_meter_provider(provider)
    return MetricsExport(provider)


class TracesExport:
    """The trace export this process started; ``shutdown`` sends the remaining spans before the process exits."""

    def __init__(self, provider: Any = None) -> None:
        self._provider = provider

    def shutdown(self) -> None:
        """Send remaining spans and stop, within ``EXIT_FLUSH_MILLIS`` in all; a failure is logged, never raised.

        Supported SDK versions can block past the time limit: some export on the calling thread when flushing, and
        some wait for the export worker without a limit when stopping. Both steps therefore run on a daemon thread
        that the process leaves behind when the time is up. The provider is created without the SDK's own exit
        handler, which would wait for that worker again, without a limit, when the interpreter exits.
        """
        if self._provider is None:
            return
        provider, self._provider = self._provider, None
        outcome: list[str] = []
        stopping = threading.Thread(target=self._stop, args=(provider, outcome), name="traces-shutdown", daemon=True)
        stopping.start()
        stopping.join(EXIT_FLUSH_MILLIS / 1000)
        problem = outcome[0] if outcome else self._timed_out()
        if problem:
            logger.warning(problem)

    @classmethod
    def _stop(cls, provider: Any, outcome: list[str]) -> None:
        """Flush and stop ``provider``, then append the problem to report, or an empty string when there is none."""
        try:
            flushed = provider.force_flush(timeout_millis=EXIT_FLUSH_MILLIS)
            provider.shutdown()
        except Exception as error:
            outcome.append(f"final traces were not exported: {type(error).__name__}")
            return
        outcome.append("" if flushed else cls._timed_out())

    @staticmethod
    def _timed_out() -> str:
        return f"final traces were not all exported within {EXIT_FLUSH_MILLIS} ms"


def enable_traces_from_env(environ: Mapping[str, str]) -> TracesExport:
    """Send pass, execution and stage spans to the OTLP/HTTP receiver at ``ATTRIBUTION_TRACES_OTLP_ENDPOINT``.

    Traces are off when the variable is unset. The exporter reads the standard ``OTEL_EXPORTER_OTLP_*`` settings.

    Raises:
        ValueError: The URL is malformed.
        RuntimeError: The metrics extra, which holds the exporter, is missing.
    """
    endpoint = environ.get(TRACES_ENDPOINT_VARIABLE) or ""
    if not endpoint:
        return TracesExport()
    url = _signal_url(endpoint, "traces", TRACES_ENDPOINT_VARIABLE)
    try:
        from opentelemetry import trace
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor
    except ImportError as error:
        raise RuntimeError(_MISSING_EXTRA) from error
    resource = Resource.create({"service.name": "attribution-blueprint", "service.version": installed_version()})
    # This shutdown is bounded; the SDK's exit handler would wait for a blocked export worker without a limit.
    provider = TracerProvider(resource=resource, shutdown_on_exit=False)
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=url)))
    trace.set_tracer_provider(provider)
    logger.info("Sending traces to {}", _without_credentials(url))
    return TracesExport(provider)


def _prometheus_reader(host: str, port: int) -> Any:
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


TEMPORALITY_VARIABLE = "OTEL_EXPORTER_OTLP_METRICS_TEMPORALITY_PREFERENCE"


def _otlp_reader(url: str, environ: Mapping[str, str]) -> Any:
    """Return a reader that pushes to ``url``.

    Counters and histograms are pushed as deltas unless the operator sets the standard temporality variable: each
    short run then adds its own increments, which a collector's ``deltatocumulative`` processor sums across runs,
    whereas cumulative values that restart at zero in every process give ``rate()`` only one sample per run.
    """
    try:
        from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
        from opentelemetry.sdk.metrics import Counter, Histogram, ObservableCounter
        from opentelemetry.sdk.metrics.export import AggregationTemporality, PeriodicExportingMetricReader
    except ImportError as error:
        raise RuntimeError(_MISSING_EXTRA) from error
    delta = None
    if not environ.get(TEMPORALITY_VARIABLE):
        delta = {kind: AggregationTemporality.DELTA for kind in (Counter, Histogram, ObservableCounter)}
    logger.info("Pushing metrics to {}", _without_credentials(url))
    return PeriodicExportingMetricReader(OTLPMetricExporter(endpoint=url, preferred_temporality=delta))


def _metrics_url(endpoint: str) -> str:
    """Return the OTLP/HTTP metrics URL for a receiver's base URL, such as ``http://collector:4318``."""
    return _signal_url(endpoint, "metrics", OTLP_ENDPOINT_VARIABLE)


def _signal_url(endpoint: str, signal: str, variable: str) -> str:
    """Return the OTLP/HTTP URL of one signal for a receiver's base URL."""
    parts = urlsplit(endpoint)
    if (
        parts.scheme not in ("http", "https")
        or not parts.hostname
        or parts.query
        or parts.fragment
        or not _has_valid_port(parts)
    ):
        raise ValueError(f"{variable} must be an http or https URL with a host, such as http://host:4318")
    path = parts.path.rstrip("/")
    if not path.endswith(f"/v1/{signal}"):
        path += f"/v1/{signal}"
    return f"{parts.scheme}://{parts.netloc}{path}"


def _has_valid_port(parts: SplitResult) -> bool:
    """Whether the URL's port, if it has one, is a number in range; ``urlsplit`` checks it only when it is read."""
    try:
        parts.port  # noqa: B018 - reading the port validates it
    except ValueError:
        return False
    return True


def _without_credentials(url: str) -> str:
    """Return ``url`` without user information, for logging; the exporter still receives the URL as configured."""
    parts = urlsplit(url)
    return parts._replace(netloc=parts.netloc.rpartition("@")[2]).geturl()


def _parse_address(address: str) -> tuple[str, int]:
    host, _, port_text = address.rpartition(":")
    host = host.strip("[]")
    try:
        port = int(port_text)
        if host == "" or not 1 <= port <= 65535:
            raise ValueError
    except ValueError as error:
        raise ValueError(
            "ATTRIBUTION_METRICS_ADDR must use host:port with a non-empty host and port in 1..65535"
        ) from error
    return host, port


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
