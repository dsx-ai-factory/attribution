# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Check that the reference monitoring setup is wired together and safe by default."""

from pathlib import Path

import pytest
import yaml

from attribution_blueprint.monitoring import (
    Expectations,
    RuleRenderer,
    cli as monitoring_cli,
)
from tests.test_monitoring import EXAMPLE

REFERENCE = Path(__file__).parents[1] / "deploy" / "observability" / "reference"


def _load(name: str):
    return yaml.safe_load((REFERENCE / name).read_text())


def test_every_collector_pipeline_uses_defined_components():
    config = _load("otelcol.yaml")
    for pipeline in config["service"]["pipelines"].values():
        for kind in ("receivers", "processors", "exporters"):
            assert set(pipeline[kind]) <= set(config[kind]), (kind, pipeline[kind])
    assert "transform/collected_at" in config["service"]["pipelines"]["logs/records"]["processors"]
    pushed = config["service"]["pipelines"]["metrics/pushed"]["processors"]
    assert pushed.index("resource/runs") < pushed.index("deltatocumulative")
    assert "deltatocumulative" not in config["service"]["pipelines"]["metrics/scraped"]["processors"]
    for exporter in config["exporters"].values():
        assert exporter["retry_on_failure"]["max_elapsed_time"] == "300s"


def test_compose_mounts_existing_files_pins_images_and_listens_on_localhost_only():
    compose = _load("docker-compose.yaml")
    for name, service in compose["services"].items():
        image = service["image"]
        assert ":" in image and not image.endswith(":latest"), name
        assert "mem_limit" in service, name
        for port in service.get("ports", []):
            assert port.startswith("127.0.0.1:"), (name, port)
        for volume in service.get("volumes", []):
            source = volume.split(":", 1)[0]
            if source.startswith(".") and "rules" not in source and "records" not in source:
                assert (REFERENCE / source).exists(), (name, source)


def test_the_collector_runs_in_utc_so_collected_at_is_utc():
    assert _load("docker-compose.yaml")["services"]["collector"]["environment"]["TZ"] == "UTC"
    assert "TZ=UTC" in (REFERENCE / "otelcol.yaml").read_text()


def test_rule_files_mounted_are_those_the_renderer_writes():
    prometheus = _load("prometheus.yml")
    assert prometheus["rule_files"] == [f"/etc/prometheus/rules/{monitoring_cli.PROMETHEUS_RULES}"]
    loki_volumes = _load("docker-compose.yaml")["services"]["loki"]["volumes"]
    assert any(v.startswith(f"./rules/{monitoring_cli.LOKI_RULES}:") for v in loki_volumes)
    assert "monitoring" in (REFERENCE / "up.sh").read_text()


def test_alertmanager_routes_every_severity_and_inhibits_during_maintenance():
    config = _load("alertmanager.yml")
    renderer = RuleRenderer(Expectations.load(EXAMPLE), "https://runbooks.example")
    rules = [r for doc in (renderer.prometheus(), renderer.loki()) for g in doc["groups"] for r in g["rules"]]
    severities = {r["labels"]["severity"] for r in rules if "alert" in r}
    routed = {m.split('"')[1] for route in config["route"]["routes"] for m in route["matchers"]}
    assert severities - {"ticket"} <= routed  # ticket is the default receiver
    assert config["route"]["routes"][0] == {"matchers": ['alerts="ticket"'], "receiver": "ticket"}
    (inhibit,) = config["inhibit_rules"]
    assert inhibit["source_matchers"] == ['alertname="AttributionMaintenance"']
    assert inhibit["equal"] == ["installation"]
    assert all(
        r["labels"].get("installation") or "installation" in r["expr"]
        for r in rules
        if "alert" in r and r["alert"].startswith("AttributionRequired")
    )


def test_grafana_provisions_the_data_sources_the_dashboards_use():
    sources = {d["uid"] for d in _load("grafana/provisioning/datasources/attribution.yaml")["datasources"]}
    assert sources == {"prometheus", "loki", "tempo"}
    dashboards = _load("docker-compose.yaml")["services"]["grafana"]["volumes"]
    assert any(v.startswith("../dashboards:") for v in dashboards)


@pytest.mark.parametrize("name", ["rules/", "records/", "grafana-admin-password"])
def test_generated_and_secret_files_are_not_committed(name):
    assert name in (REFERENCE / ".gitignore").read_text().splitlines()
