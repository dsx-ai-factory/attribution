# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Export the Kubernetes daemon's readiness, disabled watches and unrecovered history gaps as metrics.

The gauges are read when the metrics are collected, such as at each scrape, so
they always show the current state. A failure to read the store leaves the gap
gauge out of that collection rather than reporting zero.
"""

from __future__ import annotations

from collections.abc import Iterable

from loguru import logger
from opentelemetry import metrics
from opentelemetry.metrics import CallbackOptions, Observation

from attribution_blueprint.kubernetes.daemon.health import HealthState

_meter = metrics.get_meter("attribution_blueprint")


class DaemonMetrics:
    """Report one daemon's health through observable gauges."""

    def __init__(self, health: HealthState, store: object, cluster_id: str, namespace: str) -> None:
        """Keep what the gauges read.

        Args:
            health: The daemon's health state.
            store: The placement store, which lists coverage gaps.
            cluster_id: Cluster label value.
            namespace: Namespace the daemon watches.
        """
        self._health = health
        self._store = store
        self._namespace = namespace
        # The namespace keeps daemons of one cluster apart when their metrics are pushed without an instance label.
        self._labels = {"cluster": cluster_id, "namespace": namespace}

    def register(self) -> None:
        """Register the gauges with the process meter."""
        _meter.create_observable_gauge(
            "attribution.daemon.ready", callbacks=[self._ready], unit="1", description="1 while the daemon is ready."
        )
        _meter.create_observable_gauge(
            "attribution.daemon.watches.disabled",
            callbacks=[self._disabled],
            unit="{watch}",
            description="Watches the daemon has disabled.",
        )
        _meter.create_observable_gauge(
            "attribution.daemon.coverage.gaps",
            callbacks=[self._gaps],
            unit="{gap}",
            description="History gaps detected and not yet recovered.",
        )

    def _ready(self, _options: CallbackOptions) -> Iterable[Observation]:
        return [Observation(1 if self._health.ready() else 0, self._labels)]

    def _disabled(self, _options: CallbackOptions) -> Iterable[Observation]:
        return [Observation(len(self._health.disabled_watch_status()), self._labels)]

    def _gaps(self, _options: CallbackOptions) -> Iterable[Observation]:
        try:
            gaps = self._store.list_coverage_gaps(self._labels["cluster"], self._namespace)  # type: ignore[attr-defined]
        except Exception as error:
            logger.warning(f"daemon gap metric unavailable: {type(error).__name__}: {error}")
            return []
        return [Observation(sum(1 for gap in gaps if gap.recovered_at is None), self._labels)]
