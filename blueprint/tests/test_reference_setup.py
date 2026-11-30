# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Check that the reference monitoring setup is wired together and safe by default."""

import os
import shutil
import stat
import subprocess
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


def test_the_collector_sends_a_records_line_it_cannot_parse_on_rather_than_dropping_it():
    (parser,) = _load("otelcol.yaml")["receivers"]["filelog/records"]["operators"]
    assert (parser["type"], parser["on_error"]) == ("json_parser", "send")


def test_the_collector_runs_in_utc_so_collected_at_is_utc():
    assert _load("docker-compose.yaml")["services"]["collector"]["environment"]["TZ"] == "UTC"
    assert "TZ=UTC" in (REFERENCE / "otelcol.yaml").read_text()


def test_rule_files_mounted_are_those_the_renderer_writes():
    prometheus = _load("prometheus.yml")
    assert prometheus["rule_files"] == [f"/etc/prometheus/rules/{monitoring_cli.PROMETHEUS_RULES}"]
    # Loki gets the directory, not the file: a mounted file would keep the version Loki started with.
    ruler = _load("loki.yaml")["ruler"]["storage"]["local"]["directory"]
    assert f"./rules/loki:{ruler}:ro" in _load("docker-compose.yaml")["services"]["loki"]["volumes"]
    up = (REFERENCE / "up.sh").read_text()
    assert "monitoring" in up and f"mv -f rules/{monitoring_cli.LOKI_RULES} rules/loki/fake/" in up


_FAKE_DOCKER = """#!/usr/bin/env bash
echo "$*" >>"$DOCKER_LOG"
case "$*" in
"compose ps -q --status running prometheus")
	if [ "$(grep -c '^compose ps' "$DOCKER_LOG")" = 1 ]; then echo "$BEFORE"; else echo "$AFTER"; fi ;;
"compose up -d") echo "GRAFANA_UID=$GRAFANA_UID" >>"$DOCKER_LOG" ;;
esac
"""
_FAKE_RENDERER = """#!/usr/bin/env bash
mkdir -p "$3" && echo 'groups: []' >"$3/attribution-prometheus-rules.yaml" && echo 'groups: []' >"$3/attribution-loki-rules.yaml"
"""


# up.sh refuses a password file that root owns, which every file a root user creates is.
_NOT_ROOT = pytest.mark.skipif(os.geteuid() == 0, reason="up.sh refuses to run Grafana as root")


def _run_up(tmp_path: Path, before: str, after: str) -> list[str]:
    """Run up.sh with stand-ins for Docker and the renderer; return the Docker commands it ran."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, text in (("docker", _FAKE_DOCKER), ("nvidia-attribution-monitoring", _FAKE_RENDERER)):
        (bin_dir / name).write_text(text)
        (bin_dir / name).chmod(0o755)
    shutil.copy(REFERENCE / "up.sh", tmp_path / "up.sh")
    log = tmp_path / "docker.log"
    env = {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}", "DOCKER_LOG": str(log)}
    env.update(BEFORE=before, AFTER=after)
    env.pop("GRAFANA_ADMIN_PASSWORD_FILE", None)
    result = subprocess.run(
        ["bash", str(tmp_path / "up.sh"), "expectations.yaml"], env=env, capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr
    return log.read_text().splitlines()


@_NOT_ROOT
@pytest.mark.parametrize(
    ("before", "after", "signalled"),
    [("", "new", False), ("same", "same", True), ("old", "new", False)],
    ids=["created", "kept-running", "recreated"],
)
def test_up_reloads_only_a_prometheus_that_kept_running(tmp_path, before, after, signalled):
    """A created or recreated Prometheus reads the rules at start; a signal could arrive before it handles one."""
    commands = _run_up(tmp_path, before, after)
    assert ("compose kill -s SIGHUP prometheus" in commands) is signalled


@_NOT_ROOT
def test_up_moves_the_loki_rules_into_their_directory_and_keeps_the_password_private(tmp_path):
    commands = _run_up(tmp_path, "", "new")
    assert (tmp_path / "rules" / "loki" / "fake" / "attribution.yaml").is_file()
    assert not (tmp_path / "rules" / monitoring_cli.LOKI_RULES).exists()
    password = tmp_path / "grafana-admin-password"
    assert stat.S_IMODE(password.stat().st_mode) == 0o600
    assert f"GRAFANA_UID={password.stat().st_uid}" in commands


def test_grafana_runs_as_the_password_files_owner_instead_of_sharing_its_group():
    grafana = _load("docker-compose.yaml")["services"]["grafana"]
    assert grafana["user"] == "${GRAFANA_UID:-472}:0" and "group_add" not in grafana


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
