# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Check the daemon's readiness, disabled-watch, history-gap and version gauges."""

import json
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import textwrap
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from attribution_blueprint.kubernetes.daemon import cli
from attribution_blueprint.kubernetes.daemon.health import HealthState
from attribution_blueprint.kubernetes.daemon.metrics import DaemonMetrics


class _Store:
    def __init__(self):
        self.gaps = []
        self.error = None

    def count_unrecovered_coverage_gaps(self, cluster_id, namespace, *, timeout_seconds):
        if self.error is not None:
            raise self.error
        return sum(1 for gap in self.gaps if gap.recovered_at is None)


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
        if point.attributes.get("cluster_id") == "cluster-d"
    ]
    return points[0].value if points else None


def test_each_gauge_names_its_cluster_and_watched_namespace_without_scrape_label_names(reader, daemon):
    """cluster_id and watch_namespace, not cluster and namespace, which a scraper's own labels would rename."""
    data = reader.get_metrics_data()
    namespaces = {
        metric.name: {
            (point.attributes.get("cluster_id"), point.attributes.get("watch_namespace"))
            for point in metric.data.data_points
            if "cluster" not in point.attributes and "namespace" not in point.attributes
        }
        for resource in data.resource_metrics
        for scope in resource.scope_metrics
        for metric in scope.metrics
        if metric.name.startswith("attribution.daemon.")
    }
    assert namespaces == dict.fromkeys(
        (
            "attribution.daemon.ready",
            "attribution.daemon.watches.disabled",
            "attribution.daemon.coverage.gaps",
            "attribution.daemon.version_info",
        ),
        {("cluster-d", "team-a")},
    )


def test_the_metrics_port_cannot_be_the_health_port():
    chart = Path(__file__).parents[3] / "deploy" / "kubernetes-daemon"
    schema = json.loads((chart / "values.schema.json").read_text())
    health_port = re.search(
        r"name: health\s+containerPort: (\d+)", (chart / "templates" / "statefulset.yaml").read_text()
    )
    assert schema["properties"]["metrics"]["properties"]["port"]["not"] == {"const": int(health_port.group(1))}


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


def test_an_unreadable_store_leaves_the_gap_gauge_out():
    store = _Store()
    store.error = sqlite3.OperationalError("database is locked")
    assert DaemonMetrics(HealthState(), store, "cluster-d", "team-a")._gaps(None) == []


def test_the_gap_gauge_does_not_hide_an_error_the_store_does_not_document():
    """Only sqlite3.Error is expected; the metrics SDK logs anything else with its traceback."""
    store = _Store()
    store.error = TypeError("bug")
    with pytest.raises(TypeError):
        DaemonMetrics(HealthState(), store, "cluster-d", "team-a")._gaps(None)


def test_a_malformed_metrics_address_stops_the_daemon_with_exit_2(monkeypatch):
    pytest.importorskip("kubernetes")
    monkeypatch.setattr(sys, "argv", ["kubernetes-daemon", "--namespace", "team-a"])
    monkeypatch.setenv("ATTRIBUTION_METRICS_ADDR", "no-port")
    with pytest.raises(SystemExit) as exit_info:
        cli.main()
    assert exit_info.value.code == 2


def test_a_metrics_endpoint_that_cannot_start_stops_the_daemon_with_exit_2(monkeypatch):
    pytest.importorskip("kubernetes")
    monkeypatch.setitem(sys.modules, "opentelemetry.exporter.prometheus", None)  # the metrics extra is missing
    monkeypatch.setattr(sys, "argv", ["kubernetes-daemon", "--namespace", "team-a"])
    monkeypatch.setenv("ATTRIBUTION_METRICS_ADDR", "127.0.0.1:9464")
    with pytest.raises(SystemExit) as exit_info:
        cli.main()
    assert exit_info.value.code == 2


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture(scope="module")
def started_daemon(tmp_path_factory):
    """Run the daemon's main in its own process, as deployed, and return what it prints.

    It prints its log, the address its API listens on, a scrape of the endpoint it starts and its readiness.
    """
    pytest.importorskip("kubernetes")
    pytest.importorskip("opentelemetry.exporter.prometheus")
    tmp_path = tmp_path_factory.mktemp("daemon")
    metrics_port, health_port = _free_port(), _free_port()
    script = textwrap.dedent(
        f"""
        import sys, urllib.error, urllib.request
        from unittest import mock
        from loguru import logger
        from attribution_blueprint import build_info
        from attribution_blueprint.kubernetes.daemon import cli
        from attribution_blueprint.kubernetes.daemon.health import HealthState

        logger.remove()  # every option that shapes the printed text is set, so no LOGURU_* variable changes it
        logger.add(sys.stdout, level="INFO", format="{{message}}", filter=None, colorize=False, serialize=False,
                   backtrace=False, diagnose=False, enqueue=False)
        local = urllib.request.build_opener(urllib.request.ProxyHandler({{}}))  # no proxy from the environment

        class FakeDaemon:  # stands in for the watches; main still builds the store, metrics and API
            def __init__(self, *args, **kwargs):
                self.health = HealthState()

            def run(self):
                print(local.open("http://127.0.0.1:{metrics_port}/metrics", timeout=10).read().decode())
                try:
                    readiness = local.open("http://127.0.0.1:{health_port}/readyz", timeout=10)
                except urllib.error.HTTPError as error:  # 503 while not ready
                    readiness = error
                print("readyz", readiness.status, readiness.read().decode())

            def stop(self):
                pass

        real_serve_api = cli.serve_api

        def serve_api(*args, **kwargs):  # report the address the API listens on
            server = real_serve_api(*args, **kwargs)
            print("api listens on", server.server_address[0])
            return server

        sys.argv = ["kubernetes-daemon", "--namespace", "team-a", "--cluster-id", "cluster-e",
                    "--kubeconfig", "unused", "--sqlite-path", {str(tmp_path / "placements.sqlite")!r},
                    "--health-host", "127.0.0.1", "--health-port", "{health_port}"]
        installed = {{"nvidia-attribution-blueprint": "0.1.0+12"}}.__getitem__  # not the committed __version__
        with mock.patch.object(cli, "KubernetesDaemon", FakeDaemon), mock.patch("kubernetes.config.load_kube_config"):
            with mock.patch.object(cli, "serve_api", serve_api), mock.patch.object(build_info, "version", installed):
                cli.main()
        """
    )
    env = {**os.environ, "ATTRIBUTION_METRICS_ADDR": f"127.0.0.1:{metrics_port}"}
    result = subprocess.run([sys.executable, "-c", script], env=env, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr[-2000:]
    return result.stdout


def test_a_started_daemon_serves_its_gauges_on_the_scrape_endpoint(started_daemon):
    for name in (
        "attribution_daemon_ready",
        "attribution_daemon_watches_disabled",
        "attribution_daemon_coverage_gaps",
        "attribution_daemon_version_info",
    ):
        (line,) = re.findall(rf"^{name}{{.*}} .*$", started_daemon, re.MULTILINE)
        assert 'cluster_id="cluster-e"' in line and 'watch_namespace="team-a"' in line, line


def test_a_started_daemon_api_listens_on_the_health_host(started_daemon):
    assert "api listens on 127.0.0.1" in started_daemon


def test_a_started_daemon_logs_its_installed_version_when_it_starts(started_daemon):
    assert "starting KubernetesDaemon version 0.1.0+12\n" in started_daemon


def test_a_started_daemon_serves_its_installed_version_on_the_scrape_endpoint(started_daemon):
    (line,) = re.findall(r"^attribution_daemon_version_info{.*} .*$", started_daemon, re.MULTILINE)
    assert 'version="0.1.0+12"' in line and line.endswith(" 1.0"), line


def test_a_started_daemon_that_is_not_ready_names_its_installed_version_in_readyz(started_daemon):
    (body,) = re.findall(r"^readyz 503 (.*)$", started_daemon, re.MULTILINE)
    assert json.loads(body) == {"status": "not-ready", "version": "0.1.0+12", "disabledWatches": {}}


_CHART = Path(__file__).parents[3] / "deploy" / "kubernetes-daemon"


def _render(*settings: str, chart: Path = _CHART) -> str:
    # --set-string: Kubernetes annotation values are strings, and the chart schema requires them.
    command = ["helm", "template", "release", str(chart)]
    command += [
        arg for setting in settings for arg in ("--set-string" if "podAnnotations" in setting else "--set", setting)
    ]
    return subprocess.run(command, check=True, capture_output=True, text=True).stdout


@pytest.mark.skipif(shutil.which("helm") is None, reason="helm is not installed")
@pytest.mark.parametrize(
    "settings",
    [(), ("metrics=null",), ("metrics.enabled=false", "metrics.podAnnotations.prometheus\\.io/scrape=true")],
    ids=["defaults", "metrics-absent", "annotations-while-disabled"],
)
def test_the_chart_renders_without_metrics(settings):
    """A release upgraded with --reuse-values may lack metrics; disabled metrics leave no port or annotation."""
    rendered = _render(*settings)
    assert "kind: StatefulSet" in rendered
    assert "ATTRIBUTION_METRICS_ADDR" not in rendered
    assert "name: metrics" not in rendered
    assert "prometheus.io/scrape" not in rendered


@pytest.mark.skipif(shutil.which("helm") is None, reason="helm is not installed")
def test_the_chart_renders_metrics_when_enabled():
    rendered = _render("metrics.enabled=true", "metrics.podAnnotations.prometheus\\.io/scrape=true")
    assert re.search(r'- name: ATTRIBUTION_METRICS_ADDR\s+value: "0\.0\.0\.0:9464"', rendered)
    assert re.search(r"- name: metrics\s+containerPort: 9464", rendered)
    assert re.search(r'\n      annotations:\n        prometheus\.io/scrape: "true"\n', rendered)


@pytest.mark.skipif(shutil.which("helm") is None, reason="helm is not installed")
def test_the_chart_gets_port_9464_when_an_upgrade_with_reused_values_enables_metrics(tmp_path):
    """--reuse-values renders with the values.yaml of the chart the release came from, which has no metrics."""
    chart = tmp_path / "kubernetes-daemon"
    shutil.copytree(_CHART, chart)
    values = yaml.safe_load((chart / "values.yaml").read_text())
    del values["metrics"]
    (chart / "values.yaml").write_text(yaml.safe_dump(values))
    rendered = _render("metrics.enabled=true", chart=chart)
    assert re.search(r'- name: ATTRIBUTION_METRICS_ADDR\s+value: "0\.0\.0\.0:9464"', rendered)
    assert re.search(r"- name: metrics\s+containerPort: 9464", rendered)


def test_a_locked_store_leaves_the_gap_gauge_out_without_holding_the_scrape(tmp_path, monkeypatch):
    """Another process holding the store's lock costs a scrape at most the scrape timeout, not the store's 30 s."""
    import time

    from attribution_blueprint.kubernetes.daemon import metrics as daemon_metrics
    from attribution_blueprint.kubernetes.daemon.sqlite_store import SQLitePlacementStore

    store = SQLitePlacementStore(str(tmp_path / "placements.sqlite"))
    monkeypatch.setattr(daemon_metrics, "SCRAPE_TIMEOUT_SECONDS", 0.2)
    holder = sqlite3.connect(store.path)
    holder.execute("PRAGMA locking_mode = EXCLUSIVE")
    holder.execute("BEGIN EXCLUSIVE")
    try:
        started = time.monotonic()
        observations = DaemonMetrics(HealthState(), store, "cluster-l", "team-a")._gaps(None)
        elapsed = time.monotonic() - started
    finally:
        holder.rollback()
        holder.close()
    assert observations == []
    # Well under the default one second, so a callback that ignored the scrape timeout would fail here.
    assert elapsed < 0.8


def test_the_gap_count_waits_for_a_lock_held_briefly(tmp_path):
    """A lock held for 0.1 s, well within the 1 s scrape timeout, does not cost the gauge."""
    import threading
    import time

    from attribution_blueprint.kubernetes.daemon.sqlite_store import SQLitePlacementStore

    store = SQLitePlacementStore(str(tmp_path / "placements.sqlite"))
    holder = sqlite3.connect(store.path, check_same_thread=False)
    holder.execute("PRAGMA locking_mode = EXCLUSIVE")
    holder.execute("BEGIN EXCLUSIVE")

    def release():
        time.sleep(0.1)
        holder.rollback()
        holder.close()

    releaser = threading.Thread(target=release)
    releaser.start()
    try:
        (observation,) = DaemonMetrics(HealthState(), store, "cluster-l", "team-a")._gaps(None)
    finally:
        releaser.join()
    assert observation.value == 0


def test_the_gap_count_reads_only_unrecovered_gaps_of_its_cluster_and_namespace(tmp_path):

    from attribution_blueprint.kubernetes.daemon.sqlite_store import SQLitePlacementStore

    store = SQLitePlacementStore(str(tmp_path / "placements.sqlite"))
    now = "2026-11-30T12:00:00+00:00"
    gaps = [  # (cluster, namespace, source, recovered_at)
        ("cluster-l", "team-a", "open-1", None),
        ("cluster-l", "team-a", "open-2", None),
        ("cluster-l", "team-a", "recovered", now),
        ("cluster-l", "team-b", "other-namespace", None),
        ("cluster-x", "team-a", "other-cluster", None),
    ]
    with sqlite3.connect(store.path) as connection:
        connection.executemany(
            """
            INSERT INTO coverage_gap(
                cluster_id, namespace, source_name, api_version, kind, reason,
                start_resource_version, started_at, detected_at, end_resource_version, recovered_at
            ) VALUES (?, ?, ?, 'v1', 'Pod', 'RESOURCE_VERSION_EXPIRED', '1', ?, ?, NULL, ?)
            """,
            [(cluster, namespace, source, now, now, recovered) for cluster, namespace, source, recovered in gaps],
        )
    connection.close()
    (observation,) = DaemonMetrics(HealthState(), store, "cluster-l", "team-a")._gaps(None)
    assert observation.value == 2
