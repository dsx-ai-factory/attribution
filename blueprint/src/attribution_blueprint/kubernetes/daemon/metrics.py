# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Export the Kubernetes daemon's readiness, disabled watches, unrecovered history gaps and version as metrics.

The gauges are read when the metrics are collected, such as at each scrape, so
they always show the current state. A failure to read the store leaves the gap
gauge out of that collection rather than reporting zero.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable
from typing import Protocol

from loguru import logger
from opentelemetry import metrics
from opentelemetry.metrics import CallbackOptions, Observation

from attribution_blueprint.build_info import installed_version
from attribution_blueprint.kubernetes.daemon.health import HealthState

_meter = metrics.get_meter("attribution_blueprint")
# How long a scrape waits for the placement store; a busy or locked store leaves the gap gauge out of that scrape.
SCRAPE_TIMEOUT_SECONDS = 1.0


class GapCounter(Protocol):
    """The part of a placement store that the gap gauge reads."""

    def count_unrecovered_coverage_gaps(self, cluster_id: str, namespace: str, *, timeout_seconds: float) -> int:
        """Count the gaps not yet recovered, waiting at most ``timeout_seconds`` for the store."""
        ...


class DaemonMetrics:
    """Report one daemon's health and version through observable gauges."""

    def __init__(self, health: HealthState, store: GapCounter, cluster_id: str, namespace: str) -> None:
        """Keep what the gauges read.

        Args:
            health: The daemon's health state.
            store: The placement store, which counts unrecovered coverage gaps.
            cluster_id: Value of the ``cluster_id`` label.
            namespace: Namespace the daemon watches: the ``watch_namespace`` label.
        """
        self._health = health
        self._store = store
        self._cluster_id = cluster_id
        self._namespace = namespace
        # Scrapers attach their own cluster and namespace labels, which would rename these to exported_*; distinct
        # names keep both. The namespace keeps daemons of one cluster apart when no instance label is attached.
        self._labels = {"cluster_id": cluster_id, "watch_namespace": namespace}
        self._version_labels = {**self._labels, "version": installed_version()}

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
        _meter.create_observable_gauge(
            "attribution.daemon.version_info",
            callbacks=[self._version_info],
            unit="1",
            description="1 for the running version, named in the version label.",
        )

    def _ready(self, _options: CallbackOptions) -> Iterable[Observation]:
        return [Observation(1 if self._health.ready() else 0, self._labels)]

    def _disabled(self, _options: CallbackOptions) -> Iterable[Observation]:
        return [Observation(len(self._health.disabled_watch_status()), self._labels)]

    def _version_info(self, _options: CallbackOptions) -> Iterable[Observation]:
        return [Observation(1, self._version_labels)]

    def _gaps(self, _options: CallbackOptions) -> Iterable[Observation]:
        try:
            count = self._store.count_unrecovered_coverage_gaps(
                self._cluster_id, self._namespace, timeout_seconds=SCRAPE_TIMEOUT_SECONDS
            )
        except sqlite3.Error as error:  # a busy or locked store leaves the gauge out of this scrape
            logger.warning(f"daemon gap metric unavailable: {type(error).__name__}: {error}")
            return []
        return [Observation(count, self._labels)]
