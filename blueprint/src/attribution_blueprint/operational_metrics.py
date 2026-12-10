# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Export the state of each pass as metrics, with the values its operational records carry.

Blueprint records them only when reporting is on (``[reporting] installation_id``); they reach a backend only when a
metrics export is on. The instruments are process-global, as every OpenTelemetry instrument is. Their labels are
limited to installation, config, evidence_source, status, reason, outcome and stage, whose values are labels or
documented codes, with config, reason and stage empty when the records carry none, so identifiers stay in the records.
"""

import threading
import time
from collections.abc import Mapping
from time import monotonic

from opentelemetry import metrics
from opentelemetry.metrics import CallbackOptions, Observation

from attribution_blueprint.operations import (
    STATUSES_BY_KIND,
    Count,
    EvidenceCount,
    Kind,
    OperationalRecord,
    SkippedEventReason,
    Stage,
)

# The outcomes of an execution whose processing ended, as its counts name them.
_OUTCOMES = tuple(sorted(STATUSES_BY_KIND[Kind.CONTEXT_FINISHED]))
# The counts of a pass before its first execution starts; discovered is None until discovery returns.
_NOTHING_STARTED = {Count.DISCOVERED: None, Count.STARTED: 0, Count.SUCCEEDED: 0, **dict.fromkeys(_OUTCOMES, 0)}
# The bucket bounds of a stage visit, in seconds: discovery and collection, such as sacct and paged log queries, take
# seconds to minutes, and writing a result takes milliseconds.
_STAGE_SECONDS = (0.1, 0.5, 1, 2.5, 5, 10, 30, 60, 120, 300, 600, 1800, 3600)
_MS_PER_SECOND = 10**3
# The outcome label of the observations and of the entries of an ingestion record, and the count that gives it.
_OBSERVATION_OUTCOMES = (
    ("invalid", EvidenceCount.OBSERVATIONS_INVALID),
    ("rejected", EvidenceCount.OBSERVATIONS_REJECTED),
    ("duplicate", EvidenceCount.OBSERVATIONS_DUPLICATE),
    ("uncertain", EvidenceCount.OBSERVATIONS_UNCERTAIN),
)
_ENTRY_OUTCOMES = (
    ("accepted", EvidenceCount.ENTRIES_ACCEPTED),
    ("filtered", EvidenceCount.ENTRIES_FILTERED),
    ("dropped", EvidenceCount.ENTRIES_DROPPED),
)

_meter = metrics.get_meter("attribution_blueprint")


class RetainedGauge:
    """A gauge that shows the last value set for each label set at every collection, until it is set again or cleared.

    A label set never set has no point, so a value that was never measured shows no series rather than zero. An
    observable gauge, because a synchronous gauge of an SDK before 1.45 (the ``metrics`` extra allows 1.30) reports a
    value at one collection only. Callers set values and the exporter's thread reads them, so both hold a lock.
    """

    def __init__(self, name: str, *, unit: str, description: str) -> None:
        self._values: dict[frozenset[tuple[str, str]], float] = {}
        self._lock = threading.Lock()
        _meter.create_observable_gauge(name, callbacks=[self._observe], unit=unit, description=description)

    def set(self, value: float, labels: Mapping[str, str]) -> None:
        """Keep ``value`` for ``labels``."""
        with self._lock:
            self._values[frozenset(labels.items())] = value

    def clear(self, labels: Mapping[str, str]) -> None:
        """Show no value for ``labels`` until it is set again."""
        with self._lock:
            self._values.pop(frozenset(labels.items()), None)

    def _observe(self, _options: CallbackOptions) -> list[Observation]:
        """Return the value kept for each label set, and nothing before the first one is set."""
        with self._lock:
            return [Observation(value, dict(labels)) for labels, value in self._values.items()]


class _AgeGauge(RetainedGauge):
    """A retained gauge of monotonic times that shows, at each collection, the seconds since each one.

    Monotonic, so a step of the wall clock cannot change an age.
    """

    def _observe(self, _options: CallbackOptions) -> list[Observation]:
        """Return the seconds since the time kept for each label set."""
        with self._lock:  # read the clock inside, so that no time set after it gives a negative age
            now = monotonic()
            return [Observation(now - start, dict(labels)) for labels, start in self._values.items()]


_passes = _meter.create_counter(
    "attribution.passes",
    unit="{pass}",
    description="Passes that ended, by how their pass_finished record says they ended.",
)
_last_started = RetainedGauge(
    "attribution.pass.last_started.timestamp",
    unit="s",
    description="Unix time a pass of the configuration last started.",
)
_last_finished = RetainedGauge(
    "attribution.pass.last_finished.timestamp",
    unit="s",
    description="Unix time a pass of the configuration last ended with this status.",
)
_last_progress = RetainedGauge(
    "attribution.pass.last_progress.timestamp",
    unit="s",
    description="Unix time the running or last pass of the configuration last progressed.",
)
_discovered = RetainedGauge(
    "attribution.contexts.discovered",
    unit="{context}",
    description="Executions that the discovery of the running or last pass of the configuration returned.",
)
_started = RetainedGauge(
    "attribution.contexts.started",
    unit="{context}",
    description="Executions whose processing began in the running or last pass of the configuration.",
)
_finished = RetainedGauge(
    "attribution.contexts.finished",
    unit="{context}",
    description="Executions whose processing ended in the running or last pass of the configuration, by outcome.",
)
_succeeded = RetainedGauge(
    "attribution.contexts.succeeded",
    unit="{context}",
    description="Executions of the running or last pass of the configuration whose result an output accepted.",
)
_remaining = RetainedGauge(
    "attribution.contexts.remaining",
    unit="{context}",
    description="Discovered executions of the running or last pass of the configuration that have not finished.",
)
_oldest = _AgeGauge(
    "attribution.contexts.oldest_remaining_age",
    unit="s",
    description="Seconds since the running pass of the configuration discovered the executions that remain.",
)
_skipped_events = RetainedGauge(
    "attribution.discovery.skipped_events",
    unit="{event}",
    description="Events that the discovery of the last pass of the configuration skipped on purpose, by reason.",
)
_running = RetainedGauge(
    "attribution.pass.running",
    unit="{pass}",
    description="1 for the stage that the running pass of the configuration is in, and 0 for the other stages.",
)
_stage_duration = _meter.create_histogram(
    "attribution.stage.duration",
    unit="s",
    description="Seconds of one stage visit: the discovery of a pass, or a stage that an execution entered.",
    explicit_bucket_boundaries_advisory=_STAGE_SECONDS,
)
_collections = _meter.create_counter(
    "attribution.evidence.collections",
    unit="{collection}",
    description="Collections of an evidence source for an execution, by how their evidence record says they ended.",
)
_last_collected = RetainedGauge(
    "attribution.evidence.last_collected.timestamp",
    unit="s",
    description="Unix time a collection of the evidence source last ended with this status.",
)
_ingestions = _meter.create_counter(
    "attribution.evidence.ingestions",
    unit="{ingestion}",
    description="Ingestions of an evidence source's observations for an execution, by their ingestion record's status.",
)
_last_ingested = RetainedGauge(
    "attribution.evidence.last_ingested.timestamp",
    unit="s",
    description="Unix time an ingestion of the evidence source's observations last ended with this status.",
)
_observations = _meter.create_counter(
    "attribution.evidence.observations",
    unit="{observation}",
    description="Observations that an evidence source collected, by what became of them.",
)
_entries = _meter.create_counter(
    "attribution.evidence.entries",
    unit="{entry}",
    description="Entries of the observations that the Attribution Service answered, by what it did with them.",
)


class PassMetrics:
    """Export one pass's start, progress, stages and end, and the collection and ingestion of each evidence source of
    its executions, with the values of its records.

    A pass whose configuration never ran is counted by ``skipped`` instead.
    """

    def __init__(self, *, installation: str, config: str | None) -> None:
        """Label the metrics of the pass with ``installation`` and with ``config``, empty when it is None."""
        self._labels = {"installation": installation, "config": "" if config is None else config}
        self._discovered_at: float | None = None  # the monotonic time that discovery returned the pass's executions

    def started(self) -> None:
        """Set the time that the pass started, show it discovering, and reset the progress gauges of an earlier pass."""
        _last_started.set(time.time(), self._labels)
        for gauge in (_discovered, _remaining, _oldest, _last_progress):
            gauge.clear(self._labels)
        self._show_skipped_events(None)
        self._show_counts(_NOTHING_STARTED)
        self._show_stage(Stage.DISCOVER)

    def progressed(self, counts: Mapping[str, int | None], progress_at: float) -> None:
        """Set the Unix time ``progress_at`` that the pass progressed, and show its counts then, as its records do."""
        _last_progress.set(progress_at, self._labels)
        self._show_counts(counts)

    def entered(self, stage: Stage) -> None:
        """Show that the pass is in ``stage`` now."""
        self._show_stage(stage)

    def timed(self, stage_ms: Mapping[str, int]) -> None:
        """Record one visit of each stage in ``stage_ms``, with the milliseconds that the records give it."""
        for stage, ms in stage_ms.items():
            self._time_stage(stage, ms)

    def finished(self, record: OperationalRecord) -> None:
        """Count the pass by how its pass_finished ``record`` says it ended, and show that record's counts and skips.

        It also sets the time that the pass ended under its status, and times its discovery only, from the ``discover``
        entry of the record's ``stage_ms``: ``timed`` times the stages of its executions. The work that the pass left no
        longer ages, and the pass is in no stage.
        """
        status = record["status"]
        reason = record.get("reason")
        reason_label = "" if reason is None else reason["code"]
        stage_label = record.get("stage", "")
        _passes.add(1, {**self._labels, "status": status, "reason": reason_label, "stage": stage_label})
        _last_finished.set(time.time(), {**self._labels, "status": status})
        self._show_counts(record["counts"])
        _oldest.clear(self._labels)
        self._show_skipped_events(record.get("skipped_events"))
        self._time_stage(Stage.DISCOVER, record["stage_ms"][Stage.DISCOVER])
        self._show_stage(None)

    def collected(self, record: OperationalRecord) -> None:
        """Count a collection by how its evidence ``record`` says it ended, and set when one last ended so."""
        labels = {**self._labels, "evidence_source": record["evidence_source"], "status": record["status"]}
        reason = record.get("reason")
        _collections.add(1, {**labels, "reason": "" if reason is None else reason["code"]})
        _last_collected.set(time.time(), labels)

    def ingested(self, record: OperationalRecord) -> None:
        """Count an ingestion, and its observations and entries by outcome, as its ingestion ``record`` gives them.

        It also sets when one last ended with the record's status. An entry count that is null adds nothing.
        """
        source = {**self._labels, "evidence_source": record["evidence_source"]}
        labels = {**source, "status": record["status"]}
        _ingestions.add(1, labels)
        _last_ingested.set(time.time(), labels)
        counts = record["counts"]
        for outcome, count in _observation_outcomes(record["status"], counts).items():
            _observations.add(count, {**source, "outcome": outcome})
        for outcome, name in _ENTRY_OUTCOMES:
            if counts[name] is not None:
                _entries.add(counts[name], {**source, "outcome": outcome})

    def skipped(self) -> None:
        """Count the pass of a configuration that never ran. It sets no time, since the pass never started."""
        _passes.add(1, {**self._labels, "status": "skipped", "reason": "", "stage": ""})

    def _show_counts(self, counts: Mapping[str, int | None]) -> None:
        """Show the pass's counts, and its remaining work and the age of that work when ``discovered`` is measured."""
        _started.set(counts[Count.STARTED], self._labels)
        _succeeded.set(counts[Count.SUCCEEDED], self._labels)
        for outcome in _OUTCOMES:
            _finished.set(counts[outcome], {**self._labels, "outcome": outcome})
        discovered = counts[Count.DISCOVERED]
        if discovered is None:  # not measured: discovery has not returned, raised or did not complete
            return
        if self._discovered_at is None:  # the first counts with discovered are those of the moment discovery returned
            self._discovered_at = monotonic()
        remaining = discovered - sum(counts[outcome] for outcome in _OUTCOMES)
        _discovered.set(discovered, self._labels)
        _remaining.set(remaining, self._labels)
        if remaining > 0:
            _oldest.set(self._discovered_at, self._labels)
        else:
            _oldest.clear(self._labels)

    def _show_skipped_events(self, skipped_events: Mapping[str, int | None] | None) -> None:
        """Show the events that discovery skipped by reason, or none when ``skipped_events`` or a reason's count is None."""
        for reason in SkippedEventReason:
            labels = {**self._labels, "reason": reason}
            count = None if skipped_events is None else skipped_events[reason]
            if count is None:
                _skipped_events.clear(labels)
            else:
                _skipped_events.set(count, labels)

    def _show_stage(self, stage: Stage | None) -> None:
        """Show 1 for ``stage`` and 0 for every other stage, or 0 for all when ``stage`` is None.

        Each series is set on its own, as the count gauges are, so a collection during a change of stage can see it
        half done; the next collection shows it whole.
        """
        for each in Stage:
            _running.set(int(each == stage), {**self._labels, "stage": each})

    def _time_stage(self, stage: str, ms: int) -> None:
        """Record one visit of ``stage`` that lasted ``ms`` milliseconds."""
        _stage_duration.record(ms / _MS_PER_SECOND, {**self._labels, "stage": stage})


def _observation_outcomes(status: str, counts: Mapping[str, int | None]) -> dict[str, int]:
    """Split the observations of an ingestion record by what became of them, so that they add up to those collected."""
    collected = counts[EvidenceCount.OBSERVATIONS_COLLECTED]
    if status == "not_sent":
        return {"not_sent": collected}
    outcomes = {outcome: counts[name] for outcome, name in _OBSERVATION_OUTCOMES}
    return {"answered": collected - sum(outcomes.values()), **outcomes}
