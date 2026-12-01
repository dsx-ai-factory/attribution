# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Opt-in local Docker tests; all containers belong to disposable, uniquely named projects."""

import math
import os
import subprocess
import time
import urllib.request
import uuid
from collections.abc import Callable
from pathlib import Path

import pytest
import smoke

pytestmark = pytest.mark.skipif(os.environ.get("MONITORING_PIPELINE_TEST") != "1", reason="opt-in Docker tests")
ROOT = Path(__file__).parent
TARGET = "attribution-service:8000"
MONITORS = ("collector", "prometheus", "grafana")
HTTP_LABELS = 'job="attribution-service",handler="/metrics",method="GET"'


def compose_runner(project: str) -> Callable[..., str]:
    """Isolate the test project, clear inherited profiles and let Docker assign free localhost ports."""
    environment = {
        **os.environ,
        "COMPOSE_PROFILES": "",
        **{f"MONITORING_{name}_PORT": "0" for name in ("SERVICE", "GRAFANA", "PROMETHEUS")},
    }

    def run(*args: str, target: str = TARGET) -> str:
        # Include the optional Service in cleanup; start() names exactly what may run.
        return subprocess.run(
            ["docker", "compose", "-p", project, "-f", str(ROOT / "compose.yaml"), "--profile", "demo", *args],
            env={**environment, "MONITORING_SERVICE_TARGET": target},
            check=True,
            capture_output=True,
            text=True,
            timeout=180,
        ).stdout.strip()

    return run


@pytest.fixture
def compose():
    """Clean up only this test's containers; never delete monitoring volumes."""
    run = compose_runner(f"attribution-monitoring-test-{uuid.uuid4().hex[:12]}")
    try:
        yield run
    finally:
        run("down")


def wait_for(check: Callable[[], None]) -> None:
    """Allow startup and scrape intervals to converge without hiding the final failure."""
    deadline = time.monotonic() + 90
    while True:
        try:
            check()
            return
        except (smoke.SmokeFailure, AssertionError):
            if time.monotonic() >= deadline:
                raise
            time.sleep(1)


def start(compose: Callable[..., str], *, service: bool = False, target: str = TARGET) -> str:
    """Start monitoring, with a real disposable Service only when explicitly requested."""
    services = (*MONITORS, "attribution-service") if service else MONITORS
    build = ("--build",) if service else ()
    compose("up", "-d", *build, *services, target=target)
    url = "http://" + compose("port", "grafana", "3000")
    wait_for(lambda: smoke.check(url, target=target))
    return url


@pytest.mark.parametrize("existing", [False, True], ids=["disposable-service", "existing-service"])
def test_collector_recovery_and_exact_history_after_stack_recreation(compose, existing):
    """The existing-Service path starts no second Service and never operates the supplied target."""
    if existing and not os.environ.get("MONITORING_TEST_TARGET"):
        pytest.skip("set MONITORING_TEST_TARGET to a local test Service reachable from Docker")
    target = smoke.validate_target(os.environ["MONITORING_TEST_TARGET"]) if existing else TARGET
    url = start(compose, service=not existing, target=target)
    if existing:
        assert set(compose("ps", "--services", "--status", "running").split()) == set(MONITORS)
    at = time.time()
    version = smoke.service_query(smoke.VERSION_QUERY, target)
    history = smoke.query(url, version, at=at)
    stamp = smoke.stored_timestamp(url, version, at=at)
    compose("stop", "collector")
    wait_for(lambda: assert_down(url, smoke.COLLECTOR_QUERY, target=target))
    since = time.time()
    compose("start", "collector")
    wait_for(lambda: smoke.check(url, target=target, since=since))
    compose("down")
    since = time.time()
    url = start(compose, service=not existing, target=target)
    wait_for(lambda: smoke.check(url, target=target, since=since))
    assert smoke.query(url, version, at=at) == history
    assert smoke.stored_timestamp(url, version, at=at) == stamp


def assert_down(url: str, expression: str, *, target: str = TARGET) -> None:
    """A failed scrape must fail normal smoke verification, even with retained version data."""
    rows = smoke.query(url, expression)
    assert len(rows) == 1 and rows[0].value == 0
    with pytest.raises(smoke.SmokeFailure):
        smoke.check(url, target=target)


def test_service_outage_cached_timestamps_and_retargeting(compose):
    """Stop only the owned Service; cache removal is valid, timestamp restamping is not."""
    url = start(compose, service=True)
    version = smoke.service_query(smoke.VERSION_QUERY, TARGET)
    source = smoke.service_query(smoke.SOURCE_QUERY, TARGET)
    at = time.time()
    history = smoke.query(url, version, at=at)
    stamp = smoke.stored_timestamp(url, version, at=at)
    compose("stop", "attribution-service")
    wait_for(lambda: assert_down(url, source))
    cached = smoke.query(url, f"timestamp({version})")
    downstream = smoke.stored_timestamp(url, smoke.COLLECTOR_QUERY)

    def cached_sample_is_not_restamped():
        assert smoke.stored_timestamp(url, smoke.COLLECTOR_QUERY) > downstream
        rows = smoke.query(url, f"timestamp({version})")
        assert not rows or (len(rows) == len(cached) == 1 and rows[0].value == cached[0].value)

    wait_for(cached_sample_is_not_restamped)
    since = time.time()
    compose("start", "attribution-service")
    wait_for(lambda: smoke.check(url, target=TARGET, since=since))
    address = compose(
        "exec",
        "-T",
        "attribution-service",
        "/app/.venv/bin/python",
        "-c",
        "import socket; print(socket.gethostbyname('attribution-service'))",
    )
    target = smoke.validate_target(f"{address}:8000")
    compose("up", "-d", *MONITORS, target=target)
    wait_for(lambda: smoke.check(url, target=target))
    assert smoke.query(url, version, at=at) == history
    assert smoke.stored_timestamp(url, version, at=at) == stamp


def test_http_error_recovery_conversion_and_same_address_upgrade(compose):
    """Use controlled counters for conversion checks; the normal smoke check does not compare them."""
    compose("build", "attribution-service")
    fixture = compose(
        "run",
        "-d",
        "--rm",
        "--no-deps",
        "--service-ports",
        "--use-aliases",
        "--volume",
        f"{ROOT / 'metrics_fixture.py'}:/metrics_fixture.py:ro",
        "--entrypoint",
        "/app/.venv/bin/python",
        "attribution-service",
        "/metrics_fixture.py",
    )
    try:
        address = subprocess.run(
            ["docker", "port", fixture, "8000/tcp"], check=True, capture_output=True, text=True, timeout=10
        ).stdout.strip()
        url = start(compose)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

        def control(path):
            with opener.open(urllib.request.Request(f"http://{address}{path}", data=b""), timeout=3):
                pass

        def metric(expression, *, at=None):
            rows = smoke.query(url, expression, at=at)
            assert len(rows) == 1 and math.isfinite(rows[0].value) and rows[0].value >= 0
            return rows[0].value

        def recovered():
            smoke.check(url, target=TARGET)
            assert metric(smoke.service_query(f'http_requests_total{{{HTTP_LABELS},status="5xx"}}', TARGET)) == 1

        control("/fail-next")
        wait_for(recovered)
        at = time.time()
        counter = smoke.service_query(f"http_requests_total{{{HTTP_LABELS}}}", TARGET)
        count = metric(smoke.service_query(f"http_request_duration_seconds_count{{{HTTP_LABELS}}}", TARGET), at=at)
        assert metric(f"sum({counter})", at=at) == count
        assert (
            metric(
                smoke.service_query(f'http_request_duration_seconds_bucket{{{HTTP_LABELS},le="+Inf"}}', TARGET), at=at
            )
            == count
        )
        metric(smoke.service_query(f"http_request_duration_seconds_sum{{{HTTP_LABELS}}}", TARGET), at=at)
        version = smoke.service_query(smoke.VERSION_QUERY, TARGET)
        history = smoke.query(url, version, at=at)
        stamp = smoke.stored_timestamp(url, version, at=at)
        assert len(history) == 1 and history[0].labels["version"] == "fixture-before"
        control("/upgrade")

        def upgraded():
            smoke.check(url, target=TARGET)
            assert smoke.query(url, version)[0].labels["version"] == "fixture-after"

        wait_for(upgraded)
        assert smoke.query(url, version, at=at) == history
        assert smoke.stored_timestamp(url, version, at=at) == stamp
    finally:
        # `compose down` does not stop one-off `compose run` containers.
        subprocess.run(["docker", "stop", fixture], check=True, capture_output=True, timeout=30)
