# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Export the state of each pass as metrics, with the values its operational records carry.

Blueprint records them only when reporting is on (``[reporting] installation_id``); they reach a backend only when a
metrics export is on. The instruments are process-global, as every OpenTelemetry instrument is. Their labels are
limited to installation, config, status, reason and stage, whose values are labels or documented codes, with config
empty for a pass whose records carry no config, so identifiers stay in the records.
"""

import functools
import threading
import time
from collections.abc import Callable, Mapping

from loguru import logger
from opentelemetry import metrics
from opentelemetry.metrics import CallbackOptions, Observation

from attribution_blueprint.operations import OperationalRecord

# The label value for a field that the pass_finished record leaves out.
NO_VALUE = "none"

_meter = metrics.get_meter("attribution_blueprint")


class RetainedGauge:
    """A gauge that shows the last value set for each label set at every collection, until it is set again.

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


def _contained(method: Callable[..., None]) -> Callable[..., None]:
    """Keep a metrics failure away from the pass and its records.

    The first failure of a pass is logged as a warning that names the error class and the config label of the pass;
    the pass, its records and the exit code do not change. No traceback is logged, since its frames can show values
    that records leave out.
    """

    @functools.wraps(method)
    def contained(self: "PassMetrics", *args: object, **kwargs: object) -> None:
        try:
            method(self, *args, **kwargs)
        except Exception as error:  # the boundary between metrics and the pass: metrics never stop attribution
            if not self._failed:
                self._failed = True
                logger.warning(
                    "operational metrics failed, the metrics of this pass may be incomplete: {} (config: {})",
                    type(error).__name__,
                    self._labels["config"] or NO_VALUE,
                )

    return contained


class PassMetrics:
    """Export one pass's start and end, with the values of its records.

    A pass whose configuration never ran is counted by ``skipped`` instead.
    """

    def __init__(self, *, installation: str, config: str | None) -> None:
        """Label the metrics of the pass with ``installation`` and with ``config``, empty when it is None."""
        self._labels = {"installation": installation, "config": "" if config is None else config}
        self._failed = False

    @_contained
    def started(self) -> None:
        """Set the time that the pass started."""
        _last_started.set(time.time(), self._labels)

    @_contained
    def finished(self, record: OperationalRecord) -> None:
        """Count the pass by how its pass_finished ``record`` says it ended, and set the time it ended under its status."""
        status = record["status"]
        reason = record.get("reason")
        reason_label = NO_VALUE if reason is None else reason["code"]
        stage_label = record.get("stage", NO_VALUE)
        _passes.add(1, {**self._labels, "status": status, "reason": reason_label, "stage": stage_label})
        _last_finished.set(time.time(), {**self._labels, "status": status})

    @_contained
    def skipped(self) -> None:
        """Count the pass of a configuration that never ran. It sets no time, since the pass never started."""
        _passes.add(1, {**self._labels, "status": "skipped", "reason": NO_VALUE, "stage": NO_VALUE})
