# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Check the daemon's readiness, disabled-watch and history-gap gauges."""

import sys
from types import SimpleNamespace

import pytest

from attribution_blueprint.kubernetes.daemon import cli
from attribution_blueprint.kubernetes.daemon.health import HealthState
from attribution_blueprint.kubernetes.daemon.metrics import DaemonMetrics


class _Store:
    def __init__(self):
        self.gaps = []
        self.error = None

    def list_coverage_gaps(self, cluster_id, namespace):
        if self.error is not None:
            raise self.error
        return self.gaps


@pytest.fixture(scope="module")
def daemon(reader):
    """Register the gauges once: an instrument name can be registered only once per process."""
    health = HealthState()
    store = _Store()
    DaemonMetrics(health, store, "cluster-d", "team-a").register()
    return health, store


def _gauge(reader, name):
    data = reader.get_metrics_data()
    points = [
        point
        for resource in data.resource_metrics
        for scope in resource.scope_metrics
        for metric in scope.metrics
        if metric.name == name
        for point in metric.data.data_points
        if point.attributes.get("cluster") == "cluster-d"
    ]
    return points[0].value if points else None


def test_readiness_follows_the_health_state(reader, daemon):
    health, _store = daemon
    assert _gauge(reader, "attribution.daemon.ready") == 0
    health.update(initial_list_complete=True)
    assert _gauge(reader, "attribution.daemon.ready") == 1
    health.update(persistence_failed=True)
    assert _gauge(reader, "attribution.daemon.ready") == 0
    health.update(persistence_failed=False)


def test_disabled_watches_are_counted(reader, daemon):
    health, _store = daemon
    health.disable_watch("kueue-workloads", "api-not-found")
    assert _gauge(reader, "attribution.daemon.watches.disabled") == 1


def test_only_unrecovered_gaps_are_counted(reader, daemon):
    _health, store = daemon
    store.gaps = [SimpleNamespace(recovered_at=None), SimpleNamespace(recovered_at="2026-11-27T00:00:00Z")]
    assert _gauge(reader, "attribution.daemon.coverage.gaps") == 1


def test_an_unreadable_store_leaves_the_gap_gauge_out(reader, daemon):
    _health, store = daemon
    store.error = OSError("locked")
    assert _gauge(reader, "attribution.daemon.coverage.gaps") is None
    store.error = None


def test_a_malformed_metrics_address_stops_the_daemon_with_exit_2(monkeypatch):
    pytest.importorskip("kubernetes")
    monkeypatch.setattr(sys, "argv", ["kubernetes-daemon", "--namespace", "team-a"])
    monkeypatch.setenv("ATTRIBUTION_METRICS_ADDR", "no-port")
    with pytest.raises(SystemExit) as exit_info:
        cli.main()
    assert exit_info.value.code == 2
