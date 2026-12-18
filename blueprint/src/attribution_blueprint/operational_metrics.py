# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Export the state of each pass as metrics, with the values its operational records carry.

Blueprint records them only when reporting is on (``[reporting] installation_id``); they reach a backend only when a
metrics export is on. The instruments are process-global, as every OpenTelemetry instrument is. Their labels are
limited to installation, config, status, reason, stage and outcome, whose values are labels or documented codes, with
config, reason and stage empty when the records carry none, so identifiers stay in the records.
"""

import threading
import time
from collections.abc import Mapping

from opentelemetry import metrics
from opentelemetry.metrics import CallbackOptions, Observation

from attribution_blueprint.operations import STATUSES_BY_KIND, Count, Kind, OperationalRecord

# The outcomes of an execution whose processing ended, in the order of the counts of a pass.
_OUTCOMES = tuple(count for count in Count if count in STATUSES_BY_KIND[Kind.CONTEXT_FINISHED])
_MS_PER_S = 10**3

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
_last_duration = RetainedGauge(
    "attribution.pass.last_duration",
    unit="s",
    description="Seconds from the start to the end of the last pass of the configuration.",
)
_discovered = RetainedGauge(
    "attribution.contexts.discovered",
    unit="{context}",
    description="Executions that the discovery of the last pass of the configuration returned.",
)
_started = RetainedGauge(
    "attribution.contexts.started",
    unit="{context}",
    description="Executions whose processing began in the last pass of the configuration.",
)
_finished = RetainedGauge(
    "attribution.contexts.finished",
    unit="{context}",
    description="Executions whose processing ended in the last pass of the configuration, by outcome.",
)
_succeeded = RetainedGauge(
    "attribution.contexts.succeeded",
    unit="{context}",
    description="Executions of the last pass of the configuration whose result an output accepted.",
)


class PassMetrics:
    """Export one pass's start and end, with the values of its records."""

    def __init__(self, *, installation: str, config: str | None) -> None:
        """Label the metrics of the pass with ``installation`` and with ``config``, empty when it is None."""
        self._labels = {"installation": installation, "config": "" if config is None else config}

    def started(self) -> None:
        """Set the time that the pass started."""
        _last_started.set(time.time(), self._labels)

    def finished(self, record: OperationalRecord) -> None:
        """Count the pass by how its pass_finished ``record`` says it ended; set its end time, duration and counts.

        The end time is set under the status of the pass. A ``discovered`` count that is None clears its gauge, so
        that gauge shows no earlier pass's value beside the counts of this pass.
        """
        status = record["status"]
        reason = record.get("reason")
        reason_label = "" if reason is None else reason["code"]
        stage_label = record.get("stage", "")
        _passes.add(1, {**self._labels, "status": status, "reason": reason_label, "stage": stage_label})
        _last_finished.set(time.time(), {**self._labels, "status": status})
        _last_duration.set(record["duration_ms"] / _MS_PER_S, self._labels)
        counts = record["counts"]
        if counts[Count.DISCOVERED] is None:
            _discovered.clear(self._labels)
        else:
            _discovered.set(counts[Count.DISCOVERED], self._labels)
        _started.set(counts[Count.STARTED], self._labels)
        _succeeded.set(counts[Count.SUCCEEDED], self._labels)
        for outcome in _OUTCOMES:
            _finished.set(counts[outcome], {**self._labels, "outcome": outcome})
