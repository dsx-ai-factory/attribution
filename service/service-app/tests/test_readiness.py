# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Check the liveness and readiness probes and their metrics."""

from importlib import metadata

import attribution_lib
import pytest
from fastapi.testclient import TestClient
from loguru import logger
from prometheus_client import REGISTRY

from app.factory import create_app
from app.readiness import ReadinessProbe
from tests.conftest import make_up_attributor_info, post_attributor


@pytest.fixture
def running():
    """An application whose startup has run, as a deployed service's has."""
    with TestClient(create_app()) as client:
        yield client


def test_a_started_service_is_live_and_ready(running):
    live = running.get("/livez")
    assert (live.status_code, live.json()) == (200, {"status": "live"})
    response = running.get("/readyz")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ready"
    assert body["checks"] == {"rules": "ok", "startup": "ok", "cleanup": "ok"}
    assert body["version"] == metadata.version("nvidia-attribution-service")


def test_healthz_is_unchanged(running):
    response = running.get("/v2/healthz")
    assert (response.status_code, response.json()) == (200, None)


def test_a_service_whose_startup_has_not_run_is_not_ready():
    client = TestClient(create_app())  # without the context manager, startup does not run
    response = client.get("/readyz")
    assert response.status_code == 503
    assert response.json()["status"] == "not-ready"
    assert response.json()["checks"]["startup"].startswith("startup has not validated")
    assert response.json()["checks"]["cleanup"].startswith("the expired-attributor cleanup task has not started")


def test_a_stopped_cleanup_task_makes_the_service_not_ready(running):
    task = running.app.state.cleanup_task
    # The task belongs to the client's event loop, which runs on another thread.
    task.get_loop().call_soon_threadsafe(task.cancel)
    running.get("/livez")  # let the event loop process the cancellation
    response = running.get("/readyz")
    assert response.status_code == 503
    assert "cleanup task stopped" in response.json()["checks"]["cleanup"]


class _EmptyEngine:
    symptom_declarations: list = []


@pytest.mark.parametrize("engine", [None, _EmptyEngine()], ids=["not-initialized", "no-rules"])
def test_missing_rules_make_the_service_not_ready_in_the_probe_and_the_metrics(running, monkeypatch, engine):
    monkeypatch.setattr(attribution_lib, "_rules_engine", engine)
    response = running.get("/readyz")
    assert response.status_code == 503
    assert response.json()["checks"]["rules"] == "no attribution rules are loaded"
    assert REGISTRY.get_sample_value("nvidia_attribution_service_ready") == 0.0
    assert REGISTRY.get_sample_value("nvidia_attribution_service_readiness_check", {"check": "rules"}) == 0.0
    assert REGISTRY.get_sample_value("nvidia_attribution_service_readiness_check", {"check": "startup"}) == 1.0


def test_a_check_that_raises_is_logged_and_reported_not_ready(running, monkeypatch):
    def broken():
        raise RuntimeError("boom")

    monkeypatch.setattr(attribution_lib, "get_rules_engine", broken)
    logged: list[str] = []
    sink = logger.add(lambda message: logged.append(str(message)), level="ERROR")
    try:
        response = running.get("/readyz")
    finally:
        logger.remove(sink)
    assert response.status_code == 503
    assert response.json()["checks"]["rules"] == "check failed: RuntimeError"
    assert any("readiness check 'rules' raised" in line and "RuntimeError: boom" in line for line in logged)


def test_a_check_with_an_empty_problem_is_not_reported_ok(monkeypatch):
    monkeypatch.setattr(ReadinessProbe, "_rules", lambda self: "")
    with TestClient(create_app()) as client:
        response = client.get("/readyz")
        assert (response.status_code, response.json()["status"]) == (503, "not-ready")
        assert response.json()["checks"] == {"rules": "", "startup": "ok", "cleanup": "ok"}
        assert REGISTRY.get_sample_value("nvidia_attribution_service_readiness_check", {"check": "rules"}) == 0.0


def test_the_probes_are_not_part_of_the_versioned_api(running):
    paths = running.app.openapi()["paths"]
    assert "/readyz" not in paths and "/livez" not in paths


def test_readiness_and_attributors_are_exported_as_metrics(running):
    running.get("/readyz")
    assert REGISTRY.get_sample_value("nvidia_attribution_service_ready") == 1.0
    assert REGISTRY.get_sample_value("nvidia_attribution_service_readiness_check", {"check": "cleanup"}) == 1.0
    assert REGISTRY.get_sample_value("nvidia_attribution_service_attributors") == 0.0
    text = running.get("/metrics").text
    assert "nvidia_attribution_service_ready 1.0" in text


def test_the_attributors_gauge_counts_active_attributors(client):
    with client:  # runs startup and shutdown, which closes the attributor
        post_attributor(client, make_up_attributor_info(id="readiness-gauge"))
        assert REGISTRY.get_sample_value("nvidia_attribution_service_attributors") == 1.0


def test_one_scrape_runs_a_raising_check_once(running, monkeypatch):
    def broken():
        raise RuntimeError("boom")

    monkeypatch.setattr(attribution_lib, "get_rules_engine", broken)
    logged: list[str] = []
    sink = logger.add(lambda message: logged.append(str(message)), level="ERROR")
    try:
        text = running.get("/metrics").text
    finally:
        logger.remove(sink)
    assert len([line for line in logged if "readiness check 'rules' raised" in line]) == 1
    assert "nvidia_attribution_service_ready 0.0" in text
    assert 'nvidia_attribution_service_readiness_check{check="rules"} 0.0' in text
