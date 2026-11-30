# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The catalog of operational metrics: names, units, bounded labels and the series budget.

The catalog lists every metric that Blueprint and the Attribution Service export
today and every metric that the observability work adds. Tests check the
existing entries against the instruments in the code, apply the label rules,
and keep each process within the series budget, so a new metric cannot add an
unbounded label or exceed the budget unnoticed.
"""

import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from enum import StrEnum

# One scrape of one process may return at most this many samples. It matches the
# default `sample_limit` of a Prometheus scrape job, so a process within the
# budget is never truncated by such a collector.
SERIES_BUDGET = 10_000

# A label whose name matches this pattern carries per-run identity, a location or
# free text, which would give every run, host or failure its own series.
_UNBOUNDED_LABEL = re.compile(
    r"(^|[._])(id|uid|uuid|url|uri|endpoint|host|hostname|node|pod|message|exception|traceback|user|job|attempt|run)$"
)


class Instrument(StrEnum):
    """The OpenTelemetry instrument that records a metric."""

    COUNTER = "counter"
    HISTOGRAM = "histogram"
    GAUGE = "gauge"


class Status(StrEnum):
    """Whether the code exports a metric yet."""

    EXISTING = "existing"
    PLANNED = "planned"


class Area(StrEnum):
    """An area of the coverage that the observability design asks operators to see."""

    AVAILABILITY = "availability"
    EXECUTION = "execution"
    PROGRESS = "progress"
    BACKLOG = "backlog"
    EVIDENCE = "evidence"
    DELIVERY = "delivery"
    FRESHNESS = "freshness"
    VERSIONS = "versions"
    KAFKA = "kafka"
    RECOVERY = "recovery"


class ProgressState(StrEnum):
    """Progress labels shown beside the health states; they describe progress, not health."""

    IDLE = "idle"
    STALLED = "stalled"
    CATCHING_UP = "catching_up"
    CURRENT = "current"
    RECOVERING = "recovering"


@dataclass(frozen=True, slots=True)
class Label:
    """One metric label and the most distinct values it can take in one process.

    Attributes:
        name: Label name as recorded; exporters may replace dots with underscores.
        limit: Most distinct values in one process.
        values: The complete value set, when the code fixes it.
    """

    name: str
    limit: int
    values: frozenset[str] = frozenset()


@dataclass(frozen=True, slots=True)
class Metric:
    """One operational metric.

    Attributes:
        name: OpenTelemetry instrument name.
        instrument: Instrument type.
        unit: UCUM unit, or an annotation such as ``{request}``.
        labels: Every label the metric records.
        area: Coverage area the metric serves.
        component: Component that exports it.
        description: What one increment or observation means.
        status: Whether the code exports it yet.
        boundaries: Histogram bucket boundaries.
        max_series: Series bound when labels are correlated, such as an operation
            that belongs to one connector; at most the product of label limits.
    """

    name: str
    instrument: Instrument
    unit: str
    labels: tuple[Label, ...]
    area: Area
    component: str
    description: str
    status: Status = Status.EXISTING
    boundaries: tuple[float, ...] = ()
    max_series: int | None = None

    def series(self) -> int:
        """Return the most label combinations the metric can produce in one process."""
        product = self.series_product()
        return product if self.max_series is None else min(self.max_series, product)

    def samples(self) -> int:
        """Return the most samples one scrape returns for the metric.

        A histogram series returns one bucket per boundary, the ``+Inf`` bucket, a
        sum and a count.
        """
        per_series = len(self.boundaries) + 3 if self.instrument is Instrument.HISTOGRAM else 1
        return self.series() * per_series

    def violations(self) -> Iterator[str]:
        """Yield each rule the metric breaks."""
        if not self.name.startswith("attribution.") and self.component == "blueprint":
            yield f"{self.name}: Blueprint metrics start with 'attribution.'"
        if self.instrument is Instrument.HISTOGRAM and not self.boundaries:
            yield f"{self.name}: a histogram needs bucket boundaries"
        if self.instrument is not Instrument.HISTOGRAM and self.boundaries:
            yield f"{self.name}: only a histogram has bucket boundaries"
        if self.max_series is not None and self.max_series > self.series_product():
            yield f"{self.name}: max_series exceeds the product of label limits"
        names = [label.name for label in self.labels]
        if len(names) != len(set(names)):
            yield f"{self.name}: repeated label"
        for label in self.labels:
            yield from _label_violations(self.name, label)

    def series_product(self) -> int:
        """Return the product of label limits, ignoring ``max_series``."""
        product = 1
        for label in self.labels:
            product *= label.limit
        return product


def _label_violations(metric: str, label: Label) -> Iterator[str]:
    """Yield each rule one label breaks."""
    if _UNBOUNDED_LABEL.search(label.name):
        yield f"{metric}: label {label.name!r} would carry identity, a location or free text"
    if label.limit < 1:
        yield f"{metric}: label {label.name!r} needs a positive limit"
    if label.values and len(label.values) > label.limit:
        yield f"{metric}: label {label.name!r} lists more values than its limit"


def _fixed(name: str, *values: str) -> Label:
    """Return a label whose code fixes every value."""
    return Label(name, len(values), frozenset(values))


def _enum(name: str, enum: Iterable[StrEnum]) -> Label:
    """Return a label whose values are an enumeration's values."""
    return _fixed(name, *(str(member) for member in enum))


# Labels shared by several metrics.
CONNECTOR = _fixed(
    "connector",
    "promql",
    "loki",
    "victorialogs",
    "slurm",
    "kubectl_logs",
    "attribution_service",
    "kafka",
    "kubernetes",
    "kubernetes_daemon",
)
OPERATION = Label("operation", 16)
ERROR_TYPE = Label("error.type", 16)  # HTTP status codes and exception class names, never messages.
INSTALLATION = Label("installation", 1)
PATH = Label("path", 4)
CONFIG = Label("config", 16)
CLUSTER = Label("cluster", 8)
SOURCE = Label("source", 16)
OUTPUT = Label("output", 8)
TOPIC = Label("topic", 2)
PARTITION = Label("partition", 64)
CONSUMER_GROUP = Label("consumer_group", 2)
DAEMON_NAMESPACE = Label("namespace", 1)  # The one namespace a Kubernetes daemon watches.
STAGE = _fixed("stage", "discover", "collect", "attribute", "output")
PASS_STATUS = _fixed("status", "succeeded", "partial", "failed", "no_work", "skipped")
CONTEXT_OUTCOME = _fixed("outcome", "ok", "output_failed", "no_result", "conflicted", "error")
EVIDENCE_RESULT = _fixed(
    "result", "ok", "partial", "empty", "collection_failed", "not_sent", "rejected", "unavailable", "truncated"
)
FRAMEWORK = _fixed("framework", "log", "metrics")
WRITE_RESULT = _fixed("result", "ok", "failed", "uncertain", "flush_failed")
TRUNCATION = _fixed("reason", "page_limit", "missing_timestamp", "timestamp_tie", "window_start", "request_error")
PASS_REASON = Label("reason", 29)  # The documented reason codes, plus "none".

_DURATION = (0.005, 0.01, 0.025, 0.05, 0.075, 0.1, 0.25, 0.5, 0.75, 1, 2.5, 5, 7.5, 10, 30, 60, 120)
_PASS_DURATION = (1, 5, 15, 30, 60, 120, 300, 600, 1200, 1800, 3600, 7200)
_CONTEXT_DURATION = (0.1, 0.5, 1, 2.5, 5, 10, 30, 60, 120, 300, 600, 1800, 3600, 7200)
_LATENCY = (60, 300, 600, 900, 1800, 3600, 7200, 14400, 28800, 43200, 86400, 172800)

_CONNECTOR_PAIRS = 24  # Each operation belongs to one connector.
_KAFKA_PARTITIONS = TOPIC.limit * PARTITION.limit

_EXISTING_BLUEPRINT = (
    Metric(
        "attribution.connector.requests",
        Instrument.COUNTER,
        "{request}",
        (CONNECTOR, OPERATION),
        Area.EVIDENCE,
        "blueprint",
        "Connector requests started.",
        max_series=_CONNECTOR_PAIRS,
    ),
    Metric(
        "attribution.connector.successes",
        Instrument.COUNTER,
        "{request}",
        (CONNECTOR, OPERATION),
        Area.EVIDENCE,
        "blueprint",
        "Connector requests that succeeded.",
        max_series=_CONNECTOR_PAIRS,
    ),
    Metric(
        "attribution.connector.errors",
        Instrument.COUNTER,
        "{request}",
        (CONNECTOR, OPERATION, ERROR_TYPE),
        Area.EVIDENCE,
        "blueprint",
        "Connector requests that failed, by HTTP status or exception class.",
        max_series=_CONNECTOR_PAIRS * 4,
    ),
    Metric(
        "attribution.connector.response.size",
        Instrument.COUNTER,
        "By",
        (CONNECTOR, OPERATION),
        Area.EVIDENCE,
        "blueprint",
        "Decoded response bytes received.",
        max_series=_CONNECTOR_PAIRS,
    ),
    Metric(
        "attribution.connector.request.duration",
        Instrument.HISTOGRAM,
        "s",
        (CONNECTOR, OPERATION, ERROR_TYPE),
        Area.EVIDENCE,
        "blueprint",
        "Time spent on each connector request; failed requests carry error.type.",
        boundaries=_DURATION,
        max_series=_CONNECTOR_PAIRS * 5,
    ),
    Metric(
        "attribution.connector.query.entries",
        Instrument.HISTOGRAM,
        "{entry}",
        (CONNECTOR, OPERATION),
        Area.EVIDENCE,
        "blueprint",
        "Log entries returned by each paginated query, across all of its pages.",
        boundaries=(0, 10, 100, 1_000, 5_000, 10_000, 25_000, 50_000, 100_000),
        max_series=4,
    ),
    Metric(
        "attribution.connector.query.pages",
        Instrument.HISTOGRAM,
        "{page}",
        (CONNECTOR, OPERATION),
        Area.EVIDENCE,
        "blueprint",
        "Pages fetched by each paginated query.",
        boundaries=(1, 2, 3, 5, 10, 20),
        max_series=4,
    ),
    Metric(
        "attribution.connector.query.truncations",
        Instrument.COUNTER,
        "{query}",
        (CONNECTOR, OPERATION, TRUNCATION),
        Area.EVIDENCE,
        "blueprint",
        "Paginated queries that may have left entries unread, by reason.",
        max_series=4 * 5,
    ),
    Metric(
        "attribution.connector.query.series",
        Instrument.HISTOGRAM,
        "{series}",
        (CONNECTOR, OPERATION),
        Area.EVIDENCE,
        "blueprint",
        "Series returned by each PromQL query.",
        boundaries=(0, 1, 10, 100, 1_000, 10_000),
        max_series=2,
    ),
)


def _kafka(
    name: str, instrument: Instrument, unit: str, description: str, *extra: Label, per_partition: int = 1
) -> Metric:
    """Return a Kafka input metric labelled by partition.

    Args:
        name: Name after ``attribution.kafka.consumer.``.
        instrument: Instrument type.
        unit: Metric unit.
        description: What one increment or observation means.
        *extra: Labels beyond the partition labels.
        per_partition: Most series one partition produces through the extra labels.
    """
    return Metric(
        f"attribution.kafka.consumer.{name}",
        instrument,
        unit,
        (TOPIC, PARTITION, CONSUMER_GROUP, INSTALLATION, *extra),
        Area.KAFKA,
        "blueprint",
        description,
        max_series=_KAFKA_PARTITIONS * per_partition,
    )


_EXISTING_KAFKA = (
    _kafka("consumed", Instrument.COUNTER, "{record}", "Records read from the broker."),
    _kafka("accepted", Instrument.COUNTER, "{record}", "Records accepted as execution contexts."),
    _kafka("raw.delivered", Instrument.COUNTER, "{record}", "Records delivered unparsed to a raw reader."),
    _kafka(
        "skipped",
        Instrument.COUNTER,
        "{record}",
        "Records skipped as filtered or malformed.",
        _fixed("reason", "filtered", "malformed"),
        per_partition=2,
    ),
    _kafka("acknowledged", Instrument.COUNTER, "{record}", "Receipts acknowledged for the first time."),
    _kafka("commits", Instrument.COUNTER, "{commit}", "Partition offset commits the broker confirmed."),
    _kafka(
        "commit.errors",
        Instrument.COUNTER,
        "{commit}",
        "Partition offset commits that failed.",
        ERROR_TYPE,
        per_partition=2,
    ),
    Metric(
        "attribution.kafka.consumer.errors",
        Instrument.COUNTER,
        "{error}",
        (TOPIC, CONSUMER_GROUP, INSTALLATION, ERROR_TYPE),
        Area.KAFKA,
        "blueprint",
        "Errors returned or raised by consumer polls.",
    ),
    Metric(
        "attribution.kafka.consumer.last_error.timestamp",
        Instrument.GAUGE,
        "s",
        (TOPIC, CONSUMER_GROUP, INSTALLATION),
        Area.KAFKA,
        "blueprint",
        "Unix time of the last poll or commit error on a topic; absent until the first error.",
    ),
    _kafka(
        "rebalances",
        Instrument.COUNTER,
        "{partition}",
        "Partitions assigned, revoked, or lost in rebalance callbacks.",
        _fixed("change", "assigned", "revoked", "lost"),
        per_partition=3,
    ),
    _kafka("lag", Instrument.GAUGE, "{record}", "High watermark minus the committed offset for each owned partition."),
    _kafka("position.lag", Instrument.GAUGE, "{record}", "High watermark minus the consumer's fetch position."),
    _kafka("unacknowledged", Instrument.GAUGE, "{record}", "Delivered records the caller has not acknowledged."),
    _kafka(
        "oldest_unacknowledged.age",
        Instrument.GAUGE,
        "s",
        "Time since the earliest unacknowledged record was delivered.",
    ),
)

_SERVICE_HANDLERS = Label("handler", 12)
_EXISTING_SERVICE = (
    Metric(
        "nvidia_attribution_service_version_info",
        Instrument.GAUGE,
        "1",
        (Label("version", 1),),
        Area.VERSIONS,
        "attribution_service",
        "Always 1; the version label is the installed Service build.",
    ),
    Metric(
        "http_requests_total",
        Instrument.COUNTER,
        "{request}",
        (_SERVICE_HANDLERS, Label("method", 4), Label("status", 5)),
        Area.AVAILABILITY,
        "attribution_service",
        "HTTP requests by handler, method and status class (instrumentation library default).",
    ),
    Metric(
        "http_request_duration_seconds",
        Instrument.HISTOGRAM,
        "s",
        (_SERVICE_HANDLERS, Label("method", 4)),
        Area.AVAILABILITY,
        "attribution_service",
        "HTTP request latency by handler and method (instrumentation library default).",
        boundaries=(0.1, 0.5, 1),
    ),
)

# Each configuration runs on one path of one installation, so pass labels add one series per configuration.
_SERVICE_READINESS = (
    Metric(
        "nvidia_attribution_service_ready",
        Instrument.GAUGE,
        "1",
        (),
        Area.AVAILABILITY,
        "attribution_service",
        "1 while every readiness check passes, otherwise 0; /readyz answers the same.",
    ),
    Metric(
        "nvidia_attribution_service_readiness_check",
        Instrument.GAUGE,
        "1",
        (_fixed("check", "rules", "startup", "cleanup"),),
        Area.AVAILABILITY,
        "attribution_service",
        "1 while one readiness check passes, otherwise 0.",
    ),
    Metric(
        "nvidia_attribution_service_attributors",
        Instrument.GAUGE,
        "{attributor}",
        (),
        Area.BACKLOG,
        "attribution_service",
        "Attributors the Service holds.",
    ),
    Metric(
        "nvidia_attribution_service_pending_cleanups",
        Instrument.GAUGE,
        "{attributor}",
        (),
        Area.AVAILABILITY,
        "attribution_service",
        "Attributors whose resources wait to be released after a failed cleanup.",
    ),
)

_PASS = (INSTALLATION, PATH, CONFIG)


def _added(
    name: str,
    instrument: Instrument,
    unit: str,
    labels: tuple[Label, ...],
    area: Area,
    description: str,
    status: Status = Status.EXISTING,
    **kw: object,
) -> Metric:
    """Return a Blueprint metric that the observability work adds."""
    return Metric(name, instrument, unit, labels, area, "blueprint", description, status, **kw)  # type: ignore[arg-type]


_ADDED_BLUEPRINT = (
    _added(
        "attribution.passes",
        Instrument.COUNTER,
        "{pass}",
        (*_PASS, PASS_STATUS, PASS_REASON),
        Area.EXECUTION,
        "Passes that finished, by outcome and reason.",
        max_series=16 * 12,
    ),
    _added(
        "attribution.pass.duration",
        Instrument.HISTOGRAM,
        "s",
        (*_PASS, PASS_STATUS),
        Area.EXECUTION,
        "Time from a pass's start to its end.",
        boundaries=_PASS_DURATION,
        max_series=CONFIG.limit * 5,
    ),
    _added(
        "attribution.pass.last_finished.timestamp",
        Instrument.GAUGE,
        "s",
        (*_PASS, PASS_STATUS),
        Area.FRESHNESS,
        "Unix time each configuration last finished a pass with this outcome.",
        max_series=CONFIG.limit * 5,
    ),
    _added(
        "attribution.pass.last_started.timestamp",
        Instrument.GAUGE,
        "s",
        _PASS,
        Area.EXECUTION,
        "Unix time each configuration last started a pass; later than its last finish while a pass runs.",
        max_series=CONFIG.limit,
    ),
    _added(
        "attribution.contexts.in_stage",
        Instrument.GAUGE,
        "{context}",
        (*_PASS, STAGE),
        Area.PROGRESS,
        "Work of the running pass in each stage: 1 in discover while discovery runs, then executions not yet"
        " finished by the stage they are in; 0 once the pass ends.",
        max_series=CONFIG.limit * 4,
    ),
    _added(
        "attribution.last_progress.timestamp",
        Instrument.GAUGE,
        "s",
        _PASS,
        Area.PROGRESS,
        "Unix time an execution last finished; a heartbeat never advances it.",
        max_series=CONFIG.limit,
    ),
    _added(
        "attribution.contexts",
        Instrument.COUNTER,
        "{context}",
        (INSTALLATION, CONTEXT_OUTCOME, CLUSTER),
        Area.PROGRESS,
        "Executions that finished, by outcome.",
    ),
    _added(
        "attribution.contexts.pending",
        Instrument.GAUGE,
        "{context}",
        _PASS,
        Area.BACKLOG,
        "Executions discovered by the running pass and not yet finished.",
        max_series=CONFIG.limit,
    ),
    _added(
        "attribution.contexts.oldest_pending.end.timestamp",
        Instrument.GAUGE,
        "s",
        _PASS,
        Area.BACKLOG,
        "Unix end time of the oldest job that the running pass discovered and has not finished; 0 when none waits.",
        max_series=CONFIG.limit,
    ),
    _added(
        "attribution.context.duration",
        Instrument.HISTOGRAM,
        "s",
        (CONTEXT_OUTCOME, CLUSTER),
        Area.PROGRESS,
        "Time spent on each execution.",
        boundaries=_CONTEXT_DURATION,
        max_series=5 * 8,
    ),
    _added(
        "attribution.stage.duration",
        Instrument.HISTOGRAM,
        "s",
        (STAGE,),
        Area.PROGRESS,
        "Time spent in each stage of an execution or pass.",
        boundaries=_CONTEXT_DURATION,
    ),
    _added(
        "attribution.discovery.watermark.timestamp",
        Instrument.GAUGE,
        "s",
        _PASS,
        Area.RECOVERY,
        "End of the last window that every adapter discovered completely.",
        max_series=CONFIG.limit,
    ),
    _added(
        "attribution.source.collections",
        Instrument.COUNTER,
        "{context}",
        (SOURCE, FRAMEWORK, EVIDENCE_RESULT, CLUSTER),
        Area.EVIDENCE,
        "Evidence collections per configured source, by result; each source belongs to one framework.",
        max_series=SOURCE.limit * 8 * CLUSTER.limit,
    ),
    _added(
        "attribution.evidence.ingest_failures",
        Instrument.COUNTER,
        "{observation}",
        (SOURCE, CLUSTER),
        Area.EVIDENCE,
        "Observations that failed to reach the Attribution Service.",
        max_series=16 * 8,
    ),
    _added(
        "attribution.output.writes",
        Instrument.COUNTER,
        "{write}",
        (OUTPUT, WRITE_RESULT),
        Area.DELIVERY,
        "Writes to each output, by result; flush_failed counts failures when an output is closed.",
    ),
    _added(
        "attribution.output.last_success.timestamp",
        Instrument.GAUGE,
        "s",
        (INSTALLATION, OUTPUT),
        Area.DELIVERY,
        "Unix time each output last accepted a result: the last successful delivery.",
    ),
    _added(
        "attribution.output.write.duration",
        Instrument.HISTOGRAM,
        "s",
        (OUTPUT, WRITE_RESULT),
        Area.DELIVERY,
        "Time spent on each output write.",
        boundaries=_DURATION,
    ),
    _added(
        "attribution.output.read_backs",
        Instrument.COUNTER,
        "{result}",
        (OUTPUT, _fixed("result", "verified", "not_found", "mismatch", "error")),
        Area.DELIVERY,
        "Acknowledged results looked up in their output, by result.",
    ),
    _added(
        "attribution.evidence.settle",
        Instrument.HISTOGRAM,
        "s",
        (INSTALLATION, SOURCE, _fixed("outcome", "complete", "retryable", "incomplete")),
        Area.FRESHNESS,
        "Time from a job's end to the collection of its evidence from one source: complete, retryable (the source"
        " failed or could not be reached) or incomplete (partial, truncated or rejected).",
        boundaries=_LATENCY,
    ),
    _added(
        "attribution.latency",
        Instrument.HISTOGRAM,
        "s",
        (INSTALLATION, CLUSTER),
        Area.FRESHNESS,
        "Time from a job's end to its result being written.",
        boundaries=_LATENCY,
    ),
    _added(
        "attribution.latency.skew",
        Instrument.COUNTER,
        "{context}",
        (INSTALLATION, CLUSTER),
        Area.FRESHNESS,
        "Jobs whose end time is later than their attribution time, so no latency was recorded.",
    ),
    _added(
        "attribution.build.info",
        Instrument.GAUGE,
        "1",
        (INSTALLATION, _fixed("component", "blueprint"), Label("version", 1), Label("commit", 1)),
        Area.VERSIONS,
        "Always 1; labels name the installed build.",
    ),
    _added(
        "attribution.config.info",
        Instrument.GAUGE,
        "1",
        (*_PASS, Label("fingerprint", 1)),
        Area.VERSIONS,
        "Always 1; the fingerprint is a hash of each configuration's effective settings.",
        max_series=CONFIG.limit,
    ),
    _added(
        "attribution.reporting.dropped",
        Instrument.COUNTER,
        "{record}",
        (),
        Area.AVAILABILITY,
        "Operational records that could not be written.",
    ),
    _added(
        "attribution.reporting.last_dropped.timestamp",
        Instrument.GAUGE,
        "s",
        (),
        Area.AVAILABILITY,
        "Unix time an operational record was last dropped; absent until the first drop.",
    ),
    _added(
        "attribution.daemon.ready",
        Instrument.GAUGE,
        "1",
        (CLUSTER, DAEMON_NAMESPACE),
        Area.AVAILABILITY,
        "1 while the Kubernetes daemon is ready.",
        max_series=1,
    ),
    _added(
        "attribution.daemon.watches.disabled",
        Instrument.GAUGE,
        "{watch}",
        (CLUSTER, DAEMON_NAMESPACE),
        Area.AVAILABILITY,
        "Watches the Kubernetes daemon has disabled.",
        max_series=1,
    ),
    _added(
        "attribution.daemon.coverage.gaps",
        Instrument.GAUGE,
        "{gap}",
        (CLUSTER, DAEMON_NAMESPACE),
        Area.RECOVERY,
        "History gaps the Kubernetes daemon has detected and not yet recovered.",
        max_series=1,
    ),
)

CATALOG: tuple[Metric, ...] = (
    *_EXISTING_BLUEPRINT,
    *_EXISTING_KAFKA,
    *_EXISTING_SERVICE,
    *_SERVICE_READINESS,
    *_ADDED_BLUEPRINT,
)

# Operational records that serve each area beside the metrics; see operational_status.md.
RECORDS_BY_AREA: dict[Area, tuple[str, ...]] = {
    Area.AVAILABILITY: ("probe",),
    Area.EXECUTION: ("pass_started", "pass_finished"),
    Area.PROGRESS: ("context_started", "context_finished", "heartbeat"),
    Area.BACKLOG: (),
    Area.EVIDENCE: ("evidence",),
    Area.DELIVERY: ("delivery",),
    Area.FRESHNESS: ("pass_finished",),
    Area.VERSIONS: (),
    Area.KAFKA: (),
    Area.RECOVERY: ("pass_finished",),
}


def metrics_for(area: Area, component: str | None = None) -> tuple[Metric, ...]:
    """Return the catalog metrics that serve one area, optionally for one component."""
    return tuple(m for m in CATALOG if m.area is area and (component is None or m.component == component))


def violations(catalog: Iterable[Metric] = CATALOG) -> list[str]:
    """Return every rule the catalog breaks, including a process that exceeds the series budget."""
    metrics = list(catalog)
    problems = [problem for metric in metrics for problem in metric.violations()]
    names = [metric.name for metric in metrics]
    problems += [f"{name}: listed twice" for name in sorted({n for n in names if names.count(n) > 1})]
    blueprint = sum(metric.samples() for metric in metrics if metric.component == "blueprint")
    if blueprint > SERIES_BUDGET:
        problems.append(f"Blueprint can return {blueprint} samples per scrape, more than {SERIES_BUDGET}")
    return problems
