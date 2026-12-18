# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Render the attribution-monitoring chart and keep its Collector in step with the Compose reference."""

import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

CHART = Path(__file__).parents[1] / "attribution-monitoring"
COMPOSE_COLLECTOR = Path(__file__).parent / "collector.yaml"

VALUES = CHART / "values.yaml"
COMPOSE = Path(__file__).parent / "compose.yaml"
needs_helm = pytest.mark.skipif(shutil.which("helm") is None, reason="helm is not installed")


def render(*settings: str) -> list[dict]:
    command = ["helm", "template", "rel", str(CHART), "--namespace", "mon"]
    for setting in settings:
        command += ["--set", setting]
    output = subprocess.run(command, check=True, capture_output=True, text=True).stdout
    return [doc for doc in yaml.safe_load_all(output) if doc]


def collector_config(docs: list[dict]) -> dict:
    configmap = next(doc for doc in docs if doc["kind"] == "ConfigMap")
    return yaml.safe_load(configmap["data"]["config.yaml"])


@needs_helm
def test_defaults_scrape_the_service_and_run_one_collector_without_logs():
    docs = render()
    assert sorted(doc["kind"] for doc in docs) == [
        "ConfigMap",
        "Deployment",
        "Service",
        "ServiceMonitor",
        "ServiceMonitor",
    ]
    deployment = next(doc for doc in docs if doc["kind"] == "Deployment")
    assert deployment["spec"]["replicas"] == 1
    assert next(doc for doc in docs if doc["kind"] == "Service")["spec"].get("type", "ClusterIP") == "ClusterIP"
    assert "logs" not in collector_config(docs)["service"]["pipelines"]
    jobs = {
        doc["metadata"]["name"]: doc["spec"]["endpoints"][0]["relabelings"][0]["replacement"]
        for doc in docs
        if doc["kind"] == "ServiceMonitor"
    }
    assert jobs == {"rel-attribution-service": "attribution-service", "rel-collector": "attribution-collector"}


@needs_helm
def test_a_replaced_collector_pod_keeps_the_target_labels_of_its_series():
    monitor = next(
        doc for doc in render() if doc["kind"] == "ServiceMonitor" and doc["metadata"]["name"] == "rel-collector"
    )
    assert monitor["spec"]["endpoints"][0]["relabelings"] == [
        {"targetLabel": "job", "replacement": "attribution-collector"},
        {"targetLabel": "instance", "replacement": "attribution-collector"},
        {"action": "labeldrop", "regex": "pod"},
    ]


@needs_helm
def test_the_collector_converts_blueprint_metrics_as_the_compose_reference_does():
    chart = collector_config(render())
    compose = yaml.safe_load(COMPOSE_COLLECTOR.read_text())
    for section, name in [
        ("processors", "delta_to_cumulative"),
        ("processors", "batch"),
        ("exporters", "prometheus"),
        ("receivers", "otlp"),
    ]:
        assert chart[section][name] == compose[section][name], name
    blueprint = compose["service"]["pipelines"]["metrics/blueprint"]
    assert chart["service"]["pipelines"]["metrics/blueprint"] == blueprint


@needs_helm
def test_options_add_logs_the_daemon_and_monitor_labels_or_drop_the_collector():
    docs = render("collector.lokiEndpoint=http://loki/otlp", "daemon.enabled=true", "monitorLabels.release=kps")
    config = collector_config(docs)
    assert config["exporters"]["otlp_http/loki"] == {"endpoint": "http://loki/otlp"}
    assert config["service"]["pipelines"]["logs"]["exporters"] == ["otlp_http/loki"]
    monitors = [doc for doc in docs if doc["kind"] in ("ServiceMonitor", "PodMonitor")]
    assert sorted(doc["kind"] for doc in monitors) == ["PodMonitor", "ServiceMonitor", "ServiceMonitor"]
    assert all(doc["metadata"]["labels"]["release"] == "kps" for doc in monitors)

    assert [doc["kind"] for doc in render("collector.enabled=false")] == ["ServiceMonitor"]


def test_the_chart_pins_the_compose_collector_image():
    image = yaml.safe_load(VALUES.read_text())["collector"]["image"]
    compose = yaml.safe_load(COMPOSE.read_text())["services"]["collector"]["image"]
    assert f"{image['repository']}:{image['tag']}" == compose


@needs_helm
def test_custom_selectors_and_namespaces_replace_the_defaults():
    docs = render("service.selector.app=api", "service.namespaces={a}", "daemon.enabled=true", "daemon.selector.app=d")
    spec = {doc["metadata"]["name"]: doc["spec"] for doc in docs if doc["kind"] in ("ServiceMonitor", "PodMonitor")}
    assert spec["rel-attribution-service"]["selector"]["matchLabels"] == {"app": "api"}
    assert spec["rel-attribution-service"]["namespaceSelector"]["matchNames"] == ["a"]
    assert spec["rel-kubernetes-daemon"]["selector"]["matchLabels"] == {"app": "d"}


@needs_helm
def test_pushed_samples_outlive_a_slow_scrape():
    assert collector_config(render("collector.interval=60s"))["exporters"]["prometheus"]["metric_expiration"] == "120s"
