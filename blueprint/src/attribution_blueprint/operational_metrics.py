# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Export pass and execution progress as metrics, beside the operational records.

The metrics use the OpenTelemetry API, so they cost nothing unless an SDK is
configured, such as the scrape endpoint that ``ATTRIBUTION_METRICS_ADDR``
starts. They work whether or not ``[reporting]`` is set. Every method is
contained: a failure here never reaches attribution. Labels follow the catalog
in ``attribution_blueprint.operations.catalog``.
"""

from __future__ import annotations

import functools
import hashlib
import heapq
import json
import os
import re
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from datetime import datetime
from typing import Any

from loguru import logger
from opentelemetry import metrics
from opentelemetry.metrics import CallbackOptions, Observation

from attribution_blueprint.build_info import installed_version
from attribution_blueprint.operations import Stage, is_label
from attribution_blueprint.reporting import (
    PassScope,
    ReportingSettings,
    delivery_status,
    error_code,
    evidence_status,
    pass_outcome,
)
from attribution_blueprint.result import ConnectorReport, IngestionReport

_meter = metrics.get_meter("attribution_blueprint")


class _RetainedGauge:
    """A gauge that shows each label set's last value at every collection, until it is set again.

    A synchronous gauge of an OpenTelemetry SDK before 1.45 reports a value at one collection only, so a pass
    waiting in one stage for longer than a scrape interval would drop out of the later scrapes.
    """

    def __init__(self, name: str, *, unit: str, description: str) -> None:
        self._values: dict[frozenset[tuple[str, str]], tuple[dict[str, str], float]] = {}
        self._lock = threading.Lock()
        _meter.create_observable_gauge(name, callbacks=[self._observe], unit=unit, description=description)

    def set(self, value: float, attributes: Mapping[str, str]) -> None:
        with self._lock:
            self._values[frozenset(attributes.items())] = (dict(attributes), value)

    def _observe(self, _options: CallbackOptions) -> list[Observation]:
        with self._lock:
            return [Observation(value, attributes) for attributes, value in self._values.values()]


_passes = _meter.create_counter("attribution.passes", unit="{pass}", description="Passes that finished.")
_pass_duration = _meter.create_histogram(
    "attribution.pass.duration",
    unit="s",
    description="Time from a pass's start to its end.",
    explicit_bucket_boundaries_advisory=[1, 5, 15, 30, 60, 120, 300, 600, 1200, 1800, 3600, 7200],
)
_last_finished = _RetainedGauge(
    "attribution.pass.last_finished.timestamp", unit="s", description="Unix time a pass last finished."
)
_last_started = _RetainedGauge(
    "attribution.pass.last_started.timestamp", unit="s", description="Unix time a pass last started."
)
_last_progress = _RetainedGauge(
    "attribution.last_progress.timestamp", unit="s", description="Unix time an execution last finished."
)
_in_stage = _RetainedGauge(
    "attribution.contexts.in_stage",
    unit="{context}",
    description="Work of the running pass in each stage: discovery, or executions not yet finished.",
)
_contexts = _meter.create_counter("attribution.contexts", unit="{context}", description="Executions that finished.")
_pending = _RetainedGauge(
    "attribution.contexts.pending", unit="{context}", description="Executions discovered and not yet finished."
)
_oldest_pending = _RetainedGauge(
    "attribution.contexts.oldest_pending.end.timestamp",
    unit="s",
    description="Unix end time of the oldest job that the running pass discovered and has not finished; 0 when none.",
)
_context_duration = _meter.create_histogram(
    "attribution.context.duration",
    unit="s",
    description="Time spent on each execution.",
    explicit_bucket_boundaries_advisory=[0.1, 0.5, 1, 2.5, 5, 10, 30, 60, 120, 300, 600, 1800, 3600, 7200],
)
_stage_duration = _meter.create_histogram(
    "attribution.stage.duration",
    unit="s",
    description="Time spent in each stage of an execution or pass.",
    explicit_bucket_boundaries_advisory=[0.1, 0.5, 1, 2.5, 5, 10, 30, 60, 120, 300, 600, 1800, 3600, 7200],
)
_watermark = _RetainedGauge(
    "attribution.discovery.watermark.timestamp",
    unit="s",
    description="End of the last window that every adapter discovered completely.",
)
_collections = _meter.create_counter(
    "attribution.source.collections", unit="{context}", description="Evidence collections per source, by result."
)
_ingest_failures = _meter.create_counter(
    "attribution.evidence.ingest_failures",
    unit="{observation}",
    description="Observations that failed to reach the Attribution Service.",
)
_writes = _meter.create_counter("attribution.output.writes", unit="{write}", description="Writes to each output.")
_last_written = _RetainedGauge(
    "attribution.output.last_success.timestamp", unit="s", description="Unix time an output last accepted a result."
)
_write_duration = _meter.create_histogram(
    "attribution.output.write.duration",
    unit="s",
    description="Time spent on each output write.",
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
_latency = _meter.create_histogram(
    "attribution.latency",
    unit="s",
    description="Time from a job's end to its result being written.",
    explicit_bucket_boundaries_advisory=[60, 300, 600, 900, 1800, 3600, 7200, 14400, 28800, 43200, 86400, 172800],
)
_latency_skew = _meter.create_counter(
    "attribution.latency.skew",
    unit="{context}",
    description="Jobs whose end time is later than their attribution time.",
)
_settle = _meter.create_histogram(
    "attribution.evidence.settle",
    unit="s",
    description="Time from a job's end to the collection of its evidence from one source, by outcome.",
    explicit_bucket_boundaries_advisory=[60, 300, 600, 900, 1800, 3600, 7200, 14400, 28800, 43200, 86400, 172800],
)
# Whether evidence collected this late was complete, or worth collecting again later.
_SETTLE_OUTCOME = {
    "ok": "complete",
    "empty": "complete",
    "unavailable": "retryable",
    "collection_failed": "retryable",
    "not_sent": "retryable",
}
_build_info = _RetainedGauge("attribution.build.info", unit="1", description="The installed build.")
_config_info = _RetainedGauge("attribution.config.info", unit="1", description="Each configuration's fingerprint.")

COMMIT_VARIABLE = "ATTRIBUTION_BUILD_COMMIT"
_COMMIT = re.compile(r"[0-9a-f]{7,40}")
_SECRET_KEY = re.compile(r"auth|token|secret|password|passwd|credential|key", re.IGNORECASE)


def _contained(method: Callable[..., None]) -> Callable[..., None]:
    """Keep a metrics failure away from attribution; interruptions still propagate."""

    @functools.wraps(method)
    def contained(self: Any, *args: Any, **kwargs: Any) -> None:
        try:
            method(self, *args, **kwargs)
        except Exception as error:
            logger.debug(f"operational metrics failed: {type(error).__name__}")

    return contained


def config_fingerprint(merged: Mapping[str, Any]) -> str:
    """Return a short hash of a configuration's effective settings, leaving out credentials.

    Two passes with the same fingerprint ran with the same settings, so a change
    of fingerprint marks a configuration change on a dashboard.
    """
    canonical = json.dumps(_without_secrets(merged), sort_keys=True, default=str, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()[:12]


def _without_secrets(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {key: _without_secrets(item) for key, item in value.items() if not _SECRET_KEY.search(str(key))}
    if isinstance(value, list | tuple):
        return [_without_secrets(item) for item in value]
    return value


def build_labels(environ: Mapping[str, str] = os.environ) -> dict[str, str]:
    """Return the build labels: the installed version and, when the deployment sets it, the source commit."""
    labels = {"component": "blueprint", "version": installed_version()}
    commit = environ.get(COMMIT_VARIABLE, "").strip().lower()
    if _COMMIT.fullmatch(commit):
        labels["commit"] = commit
    return labels


class PassMetrics:
    """Measure one pass: its outcome, duration, progress and discovery watermark."""

    def __init__(
        self,
        scope: PassScope,
        settings: ReportingSettings | None,
        destinations: Mapping[int, str] | None = None,
        fingerprint: str | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._scope = scope
        self._destinations = dict(destinations or {})
        self._fingerprint = fingerprint
        self._clock = clock
        self.labels = _pass_labels(scope, settings)
        self.cluster = None if settings is None else settings.cluster
        self.installation = {k: v for k, v in self.labels.items() if k == "installation"}
        self.counts: dict[str, int] = {"attempted": 0, "succeeded": 0, "failed": 0, "conflicted": 0, "finished": 0}
        self._discovered = 0
        self._started = time.monotonic()
        self._finished = False
        self._in_stage = dict.fromkeys(Stage, 0)
        self._waiting = _EndTimes()

    @_contained
    def started(self) -> None:
        _build_info.set(1, {**self.installation, **build_labels()})
        if self._fingerprint is not None:
            _config_info.set(1, {**self.labels, "fingerprint": self._fingerprint})
        _last_started.set(self._clock(), self.labels)
        self.move(None, Stage.DISCOVER)

    @_contained
    def discovered(self, count: int, contexts: Iterable[Mapping[str, Any]] = ()) -> None:
        _stage_duration.record(time.monotonic() - self._started, {"stage": Stage.DISCOVER.value})
        self._discovered = count
        _pending.set(count, self.labels)
        self._waiting = _EndTimes(end_seconds(ctx) for ctx in contexts)
        _oldest_pending.set(self._waiting.oldest(), self.labels)
        self.move(Stage.DISCOVER, None)

    def move(self, left: Stage | None, entered: Stage | None) -> None:
        """Count one unit of work leaving one stage and entering another, so a hung pass shows where it waits."""
        for stage, step in ((left, -1), (entered, 1)):
            if stage is not None:
                self._in_stage[stage] = max(self._in_stage[stage] + step, 0)
                _in_stage.set(self._in_stage[stage], {**self.labels, "stage": stage.value})

    def attempt(self, ctx: Mapping[str, Any]) -> AttemptMetrics | _NoAttemptMetrics:
        self.counts["attempted"] += 1
        try:
            return AttemptMetrics(self, ctx)
        except Exception as error:
            logger.debug(f"operational metrics failed: {type(error).__name__}")
            return NO_ATTEMPT_METRICS

    @_contained
    def output_closed(self, sink: object, error: BaseException) -> None:
        _writes.add(1, {"output": self.destination(sink), "result": "flush_failed"})

    @_contained
    def finish(self) -> None:
        status, code, _stage = pass_outcome(self.counts, not_configured=self._scope.not_configured)
        self._finish(status, None if code is None else code.value)
        if not self._scope.not_configured and self._scope.until is not None:
            _watermark.set(self._scope.until.timestamp(), self.labels)

    @_contained
    def finish_incomplete_discovery(self) -> None:
        self._finish("failed", "discovery_incomplete")

    @_contained
    def finish_raised(self, error: BaseException) -> None:
        self._finish("failed", error_code(error).value)

    @_contained
    def skipped(self) -> None:
        self._finish("skipped", "earlier_config_failed", timed=False)

    def destination(self, sink: object) -> str:
        return self._destinations.get(id(sink), type(sink).__name__)

    def context_finished(self, outcome: str, end: float | None = None) -> None:
        """Count one finished execution, whose job ended at Unix time ``end``, and advance last progress."""
        self.counts["finished"] += 1
        key = {"ok": "succeeded", "conflicted": "conflicted"}.get(outcome, "failed")
        self.counts[key] += 1
        _last_progress.set(self._clock(), self.labels)
        _pending.set(max(self._discovered - self.counts["finished"], 0), self.labels)
        self._waiting.remove(end)
        _oldest_pending.set(self._waiting.oldest(), self.labels)

    def _finish(self, status: str, reason: str | None, *, timed: bool = True) -> None:
        if self._finished:
            return
        self._finished = True
        outcome = {**self.labels, "status": status}
        _passes.add(1, {**outcome, "reason": reason or "none"})
        if timed:
            _pass_duration.record(time.monotonic() - self._started, outcome)
        _last_finished.set(self._clock(), outcome)
        # The pass is over: nothing it discovered is still waiting in it.
        _pending.set(0, self.labels)
        _oldest_pending.set(0, self.labels)
        for stage in Stage:
            self._in_stage[stage] = 0
            _in_stage.set(0, {**self.labels, "stage": stage.value})


def start_pass_metrics(
    scope: PassScope,
    settings: ReportingSettings | None,
    outputs: Iterable[tuple[object, str]] = (),
    fingerprint: str | None = None,
) -> PassMetrics:
    """Return the metrics for one pass, after recording the build and configuration it runs."""
    pass_metrics = PassMetrics(scope, settings, {id(sink): name for sink, name in outputs}, fingerprint)
    pass_metrics.started()
    return pass_metrics


class AttemptMetrics:
    """Measure one execution: stage times, evidence per source, writes per output and its outcome."""

    def __init__(self, pass_metrics: PassMetrics, ctx: Mapping[str, Any]) -> None:
        self._pass = pass_metrics
        cluster = ctx.get("cluster") or pass_metrics.cluster
        self._cluster = {"cluster": cluster} if is_label(cluster) else {}
        self._end = end_seconds(ctx)
        self._started = self._mark = time.monotonic()
        self._stage = Stage.COLLECT
        self._finished = False
        pass_metrics.move(None, Stage.COLLECT)

    @_contained
    def stage(self, stage: Stage) -> None:
        self._lap()
        self._pass.move(self._stage, stage)
        self._stage = stage

    @_contained
    def evidence(
        self,
        framework: str,
        report: ConnectorReport,
        ingestion: IngestionReport,
        error: BaseException | None = None,
        *,
        collected_at: float,
    ) -> None:
        """Count one source's evidence; its settle time ends at ``collected_at``, the Unix time its collector returned."""
        source = str(report.get("source", "")).lower()
        labels = {"source": source if is_label(source) else "unknown", "framework": framework, **self._cluster}
        status = evidence_status(report, ingestion, error)
        _collections.add(1, {**labels, "result": status})
        if self._end is not None:
            delay = collected_at - self._end
            if delay >= 0:
                outcome = _SETTLE_OUTCOME.get(status, "incomplete")
                _settle.record(delay, {"source": labels["source"], "outcome": outcome, **self._pass.installation})
        if ingestion["failed"]:
            _ingest_failures.add(ingestion["failed"], {"source": labels["source"], **self._cluster})

    @_contained
    def delivered(self, sink: object, error: BaseException | None = None, *, seconds: float) -> None:
        """Count one write and the ``seconds`` it took, measured around the write alone."""
        result = "ok" if error is None else delivery_status(error)
        labels = {"output": self._pass.destination(sink), "result": result}
        _writes.add(1, labels)
        _write_duration.record(seconds, labels)
        if error is None:
            _last_written.set(time.time(), {**self._pass.installation, "output": labels["output"]})

    @_contained
    def attributed(self, accepted: bool) -> None:
        self._finish("ok" if accepted else "output_failed")
        if accepted:
            self._record_latency()

    @_contained
    def verdict_failed(self) -> None:
        self._finish("no_result")

    @_contained
    def conflicted(self) -> None:
        self._finish("conflicted")

    @_contained
    def raised(self, error: BaseException) -> None:
        self._finish("error")

    def cleanup_failed(self, error: BaseException) -> None:
        """Do nothing: ``attribution.connector.errors`` with ``operation="delete_attributor"`` counts the failure."""

    def _finish(self, outcome: str) -> None:
        if self._finished:
            return
        self._finished = True
        self._lap()
        self._pass.move(self._stage, None)
        labels = {"outcome": outcome, **self._cluster}
        _contexts.add(1, {**self._pass.installation, **labels})
        _context_duration.record(time.monotonic() - self._started, labels)
        self._pass.context_finished(outcome, self._end)

    def _lap(self) -> None:
        now = time.monotonic()
        _stage_duration.record(now - self._mark, {"stage": self._stage.value})
        self._mark = now

    def _record_latency(self) -> None:
        if self._end is None:
            return
        labels = {**self._pass.installation, **self._cluster}
        latency = time.time() - self._end
        if latency < 0:
            _latency_skew.add(1, labels)
        else:
            _latency.record(latency, labels)


def end_seconds(ctx: Mapping[str, Any]) -> float | None:
    """Return the Unix end time of an execution's job, or None when its end time is unknown or has no time zone."""
    end = ctx.get("end_time")
    if isinstance(end, datetime) and end.tzinfo is not None:
        return end.timestamp()
    return None


class _EndTimes:
    """The end times of jobs that still wait in a pass, oldest first; finishing one removes it in O(log n)."""

    def __init__(self, ends: Iterable[float | None] = ()) -> None:
        self._heap = [end for end in ends if end is not None]
        heapq.heapify(self._heap)
        self._done: Counter[float] = Counter()

    def remove(self, end: float | None) -> None:
        if end is not None:
            self._done[end] += 1

    def oldest(self) -> float:
        """Return the oldest end time still waiting, or 0 when none does."""
        while self._heap and self._done[self._heap[0]]:
            self._done[heapq.heappop(self._heap)] -= 1
        return self._heap[0] if self._heap else 0.0


class _NoAttemptMetrics:
    """Stands in for AttemptMetrics when one could not be created."""

    def stage(self, stage: Stage) -> None:
        pass

    def evidence(
        self,
        framework: str,
        report: ConnectorReport,
        ingestion: IngestionReport,
        error: BaseException | None = None,
        *,
        collected_at: float,
    ) -> None:
        pass

    def delivered(self, sink: object, error: BaseException | None = None, *, seconds: float) -> None:
        pass

    def attributed(self, accepted: bool) -> None:
        pass

    def verdict_failed(self) -> None:
        pass

    def conflicted(self) -> None:
        pass

    def raised(self, error: BaseException) -> None:
        pass

    def cleanup_failed(self, error: BaseException) -> None:
        pass


NO_ATTEMPT_METRICS = _NoAttemptMetrics()


class PassObservers:
    """Pass each pass event to every observer, such as the record reporter and the metrics.

    An observer that fails never stops the others; each observer also contains
    its own failures.
    """

    def __init__(self, observers: Iterable[Any]) -> None:
        self._observers = tuple(observers)

    def attempt(self, ctx: Mapping[str, Any]) -> _Fanout:
        attempts = []
        for observer in self._observers:
            try:
                attempts.append(observer.attempt(ctx))
            except Exception as error:
                logger.debug(f"operational observer failed: {type(error).__name__}")
        return _Fanout(attempts)

    def __getattr__(self, name: str) -> Callable[..., None]:
        return _Fanout(self._observers).__getattr__(name)


class _Fanout:
    """Call one method on every observer in turn."""

    def __init__(self, observers: Iterable[Any]) -> None:
        self._observers = tuple(observers)

    def __getattr__(self, name: str) -> Callable[..., None]:
        if name.startswith("_"):
            raise AttributeError(name)

        def call(*args: Any, **kwargs: Any) -> None:
            for observer in self._observers:
                try:
                    getattr(observer, name)(*args, **kwargs)
                except Exception as error:
                    logger.debug(f"operational observer failed: {type(error).__name__}")

        return call


def _pass_labels(scope: PassScope, settings: ReportingSettings | None) -> dict[str, str]:
    labels: dict[str, str] = {}
    if settings is not None:
        labels["installation"] = settings.installation_id
        if settings.path is not None:
            labels["path"] = settings.path
    if is_label(scope.config):
        labels["config"] = scope.config
    return labels
