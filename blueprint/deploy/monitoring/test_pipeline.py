# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Opt-in local Docker tests; all containers belong to disposable, uniquely named projects."""

import contextlib
import http.client
import json
import math
import os
import secrets
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import NamedTuple

import pytest
import smoke

pytestmark = pytest.mark.skipif(os.environ.get("MONITORING_PIPELINE_TEST") != "1", reason="opt-in Docker tests")
ROOT = Path(__file__).parent
REPOSITORY = ROOT.parents[2]
EXAMPLE = "blueprint/examples/static/configs/workload-0001.toml"
TARGET = "attribution-service:8000"
MONITORS = ("collector", "prometheus", "loki", "grafana")
HTTP_LABELS = 'job="attribution-service",handler="/metrics",method="GET"'


def compose_runner(
    project: str, *, overlays: Sequence[str] = (), settings: Mapping[str, str] | None = None
) -> Callable[..., str]:
    """Isolate the test project, clear inherited profiles and let Docker assign free localhost ports.

    ``overlays`` are Compose files applied after compose.yaml, and ``settings`` the variables they need.
    """
    environment = {
        **os.environ,
        "COMPOSE_PROFILES": "",
        **{f"MONITORING_{name}_PORT": "0" for name in ("SERVICE", "GRAFANA", "PROMETHEUS", "OTLP", "OTLP_GRPC")},
        **(settings or {}),
    }
    files = [option for name in ("compose.yaml", *overlays) for option in ("-f", str(ROOT / name))]

    def run(*args: str, target: str = TARGET) -> str:
        # Include the optional Service in cleanup; start() names exactly what may run.
        return subprocess.run(
            ["docker", "compose", "-p", project, *files, "--profile", "demo", *args],
            env={**environment, "MONITORING_SERVICE_TARGET": target},
            check=True,
            capture_output=True,
            text=True,
            timeout=180,
        ).stdout.strip()

    return run


@contextlib.contextmanager
def disposable_project(
    *, overlays: Sequence[str] = (), settings: Mapping[str, str] | None = None
) -> Iterator[Callable[..., str]]:
    """Run a uniquely named project; clean up only its containers and never delete monitoring volumes."""
    project = f"attribution-monitoring-test-{uuid.uuid4().hex[:12]}"
    run = compose_runner(project, overlays=overlays, settings=settings)
    try:
        yield run
    finally:
        run("down")


@pytest.fixture
def compose():
    with disposable_project() as run:
        yield run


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


def verify_cached_timestamp(rows: list[smoke.Sample], cached: list[smoke.Sample]) -> None:
    """An observed restamp is terminal; later cache expiry must not hide it."""
    if rows and (len(rows) != 1 or len(cached) != 1 or rows[0].value != cached[0].value):
        pytest.fail("cached Service sample was restamped")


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

    def http_metrics_present():
        names = "http_requests_total|http_request_duration_seconds_count"
        rows = smoke.query(url, smoke.service_query(f'{{__name__=~"{names}",{HTTP_LABELS}}}', target))
        assert {row.labels["__name__"] for row in rows} == {
            "http_requests_total",
            "http_request_duration_seconds_count",
        }
        assert all(math.isfinite(row.value) and row.value >= 0 for row in rows)

    wait_for(http_metrics_present)
    version = smoke.service_query(smoke.VERSION_QUERY, target)
    at = smoke.stored_timestamp(url, version)
    history = smoke.query(url, version, at=at)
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
    assert smoke.stored_timestamp(url, version, at=at) == at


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
    at = smoke.stored_timestamp(url, version)
    history = smoke.query(url, version, at=at)
    compose("stop", "attribution-service")
    wait_for(lambda: assert_down(url, source))
    cached = smoke.query(url, f"timestamp({version})")
    downstream = smoke.stored_timestamp(url, smoke.COLLECTOR_QUERY)

    def cached_sample_is_not_restamped():
        assert smoke.stored_timestamp(url, smoke.COLLECTOR_QUERY) > downstream
        rows = smoke.query(url, f"timestamp({version})")
        verify_cached_timestamp(rows, cached)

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
    assert smoke.stored_timestamp(url, version, at=at) == at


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

        def metric(expression):
            rows = smoke.query(url, expression)
            assert len(rows) == 1 and math.isfinite(rows[0].value) and rows[0].value >= 0
            return rows[0].value

        def recovered():
            smoke.check(url, target=TARGET)
            assert metric(smoke.service_query(f'http_requests_total{{{HTTP_LABELS},status="5xx"}}', TARGET)) == 1

        control("/fail-next")
        wait_for(recovered)
        counter = smoke.service_query(f"http_requests_total{{{HTTP_LABELS}}}", TARGET)
        count = smoke.service_query(f"http_request_duration_seconds_count{{{HTTP_LABELS}}}", TARGET)
        bucket = smoke.service_query(f'http_request_duration_seconds_bucket{{{HTTP_LABELS},le="+Inf"}}', TARGET)
        assert len(smoke.query(url, count)) == 1, "expected one histogram count series"
        assert len(smoke.query(url, bucket)) == 1, "expected one histogram bucket series"
        # Each equality uses one query's storage view, not two separately timed reads.
        assert metric(f"sum({counter}) == bool sum({count})") == 1
        assert metric(f"sum({count}) == bool sum({bucket})") == 1
        metric(smoke.service_query(f"http_request_duration_seconds_sum{{{HTTP_LABELS}}}", TARGET))
        version = smoke.service_query(smoke.VERSION_QUERY, TARGET)
        at = smoke.stored_timestamp(url, version)
        history = smoke.query(url, version, at=at)
        assert len(history) == 1 and history[0].labels["version"] == "fixture-before"
        control("/upgrade")

        def upgraded():
            smoke.check(url, target=TARGET)
            assert smoke.query(url, version)[0].labels["version"] == "fixture-after"

        wait_for(upgraded)
        assert smoke.query(url, version, at=at) == history
        assert smoke.stored_timestamp(url, version, at=at) == at
    finally:
        # `compose down` does not stop one-off `compose run` containers.
        subprocess.run(["docker", "stop", fixture], check=True, capture_output=True, timeout=30)


def service_log_lines(grafana_url: str) -> list[str]:
    """Return the Service's log lines in this project's Loki, read through the provisioned Grafana datasource."""
    query = urllib.parse.urlencode({"query": '{service_name="attribution-service"}', "limit": 100, "since": "1h"})
    url = f"{grafana_url}/api/datasources/proxy/uid/attribution-loki/loki/api/v1/query_range?{query}"
    # Bypass host proxies, as smoke.query does; wait_for retries while Grafana or Loki is still starting.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(url, timeout=10) as response:
            streams = json.load(response)["data"]["result"]
    except OSError as error:
        raise smoke.SmokeFailure("Loki datasource unavailable") from error
    return [line for stream in streams for _, line in stream["values"]]


def assert_service_startup_logged(grafana_url: str) -> None:
    """The Service's startup line is in this project's Loki."""
    assert any(line.startswith("Current Version:") for line in service_log_lines(grafana_url))


def test_service_logs_reach_loki_through_the_collector(compose):
    """The demo Service sends its logs over OTLP/gRPC; each project's Loki holds only its own Service's lines."""
    url = start(compose, service=True)
    wait_for(lambda: assert_service_startup_logged(url))


def run_blueprint(
    service: str, otlp: str, namespace: str, database: Path, *, push_settings: Mapping[str, str] | None = None
) -> float:
    """Run the real, short-lived Blueprint CLI with its OTLP push on; return how long it took.

    ``push_settings`` are further ``OTEL_EXPORTER_OTLP_*`` variables, such as a CA certificate and headers.
    """
    environment = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("OTEL_", "ATTRIBUTION_", "NVAB_")) and not key.lower().endswith("_proxy")
    }
    environment.update(
        ATTRIBUTION_METRICS_OTLP_ENDPOINT=otlp,
        OTEL_RESOURCE_ATTRIBUTES=f"service.namespace={namespace}",
        NO_PROXY="127.0.0.1,localhost",
        **(push_settings or {}),
    )
    started = time.monotonic()
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "attribution_blueprint.cli",
            "--config",
            EXAMPLE,
            "--connector",
            "attribution",
            "service_url",
            service,
            "--connector",
            "output",
            "db",
            "sqlite",
            "path",
            str(database),
        ],
        cwd=REPOSITORY,
        env=environment,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stderr[-2000:]
    assert "1/1 execution contexts succeeded" in result.stderr
    return time.monotonic() - started


def test_real_blueprint_totals_stay_per_installation_survive_an_outage_reset_on_restart_and_expire(compose, tmp_path):
    """Each run exits before any scrape; the Collector adds its deltas to per-installation totals in memory."""
    # Imported here: the monitoring tests are also collected where Blueprint is not installed.
    from attribution_blueprint.telemetry import EXIT_PUSH_TIMEOUT_SECONDS

    url = start(compose, service=True)
    service = "http://" + compose("port", "attribution-service", "8000")
    otlp = "http://" + compose("port", "collector", "4318")
    site_a, site_b = (f"otlp-test-{name}-{uuid.uuid4().hex[:8]}" for name in ("a", "b"))
    durations = [
        run_blueprint(service, otlp, namespace, tmp_path / f"run-{index}.db")
        for index, namespace in enumerate((site_a, site_a, site_b))
    ]

    def total(namespace: str, metric: str = "attribution_connector_requests_total") -> float:
        # A series has no current value 30 s after its push, so read the latest sample in a window.
        rows = smoke.query(url, f'sum(last_over_time({metric}{{job="{namespace}/attribution-blueprint"}}[5m]))')
        assert len(rows) == 1
        return rows[0].value

    def accumulated() -> None:
        assert total(site_b) > 0
        assert total(site_a) == 2 * total(site_b)
        assert total(site_a, "attribution_connector_request_duration_seconds_count") == 2 * total(site_b)

    wait_for(accumulated)
    one_run = total(site_b)
    created = (
        f'attribution_connector_requests_total{{job="{site_a}/attribution-blueprint",operation="create_attributor"}}'
    )
    latest = smoke.query(url, f"max_over_time(timestamp({created})[5m:1s])")
    assert len(latest) == 1
    at = latest[0].value
    history = smoke.query(url, created, at=at)
    assert [row.value for row in history] == [2]

    # The push has no queue: a run during an outage keeps its result and exit code and loses its metrics.
    compose("stop", "collector")
    # The failed push adds at most its exit bound to the run, plus a margin for a slow host.
    outage = run_blueprint(service, otlp, site_a, tmp_path / "outage.db")
    assert outage < max(durations) + EXIT_PUSH_TIMEOUT_SECONDS + 5
    since = time.time()
    compose("start", "collector")
    wait_for(lambda: smoke.check(url, target=TARGET, since=since))
    otlp = "http://" + compose("port", "collector", "4318")
    run_blueprint(service, otlp, site_a, tmp_path / "after-restart.db")
    # The restarted Collector starts the totals again; Prometheus sees a counter reset.
    wait_for(lambda: assert_total(total(site_a), one_run))
    assert smoke.query(url, created, at=at) == history

    # Once the Collector expires the series, it has no current value, but its stored samples remain.
    wait_for(lambda: assert_total(len(smoke.query(url, created)), 0))
    assert smoke.query(url, created, at=at) == history


def assert_total(actual: float, expected: float) -> None:
    """Fail with both values, so wait_for retries until the pushed totals converge."""
    assert actual == expected, f"{actual} != {expected}"


class TlsStack(NamedTuple):
    """A project started with compose.tls.yaml, the CA that signed its Collector certificate, and its token."""

    compose: Callable[..., str]
    ca: Path
    token: str


@pytest.fixture
def tls_stack(tmp_path):
    """A disposable project with compose.tls.yaml, throwaway certificates and a random token."""
    certificates = tmp_path / "tls"
    subprocess.run(["bash", str(ROOT / "tls-certs.sh"), str(certificates)], check=True, capture_output=True, timeout=60)
    token = secrets.token_hex(32)
    settings = {"MONITORING_TLS_DIR": str(certificates), "MONITORING_OTLP_TOKEN": token}
    with disposable_project(overlays=("compose.tls.yaml",), settings=settings) as run:
        yield TlsStack(run, certificates / "ca.crt", token)


def otlp_push_status(url: str, *, ca: Path | None, token: str | None) -> int:
    """POST an empty OTLP/HTTP metrics request and return its HTTP status.

    ``ca`` is the CA to trust, or None for the system's CAs; ``token`` is sent as a bearer token when given.
    """
    headers = {"Content-Type": "application/x-protobuf"}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(f"{url}/v1/metrics", data=b"", headers=headers, method="POST")
    # Bypass host proxies, as smoke.query does.
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=ssl.create_default_context(cafile=ca))
    )
    try:
        with opener.open(request, timeout=10) as response:
            return response.status
    except urllib.error.HTTPError as error:
        return error.code


def test_the_tls_collector_accepts_only_verified_pushes_that_carry_its_token(tls_stack):
    compose, ca, token = tls_stack
    compose("up", "-d", "collector")
    address = compose("port", "collector", "4318")

    def accepted() -> None:
        try:
            status = otlp_push_status(f"https://{address}", ca=ca, token=token)
        except OSError as error:  # wait_for retries while the Collector is still starting
            raise smoke.SmokeFailure("Collector OTLP receiver unavailable") from error
        assert status == http.client.OK

    wait_for(accepted)
    assert otlp_push_status(f"https://{address}", ca=ca, token=None) == http.client.UNAUTHORIZED
    assert otlp_push_status(f"https://{address}", ca=ca, token="not-the-token") == http.client.UNAUTHORIZED
    # Go's TLS server answers a plain HTTP request with 400 Bad Request.
    assert otlp_push_status(f"http://{address}", ca=ca, token=token) == http.client.BAD_REQUEST
    with pytest.raises(urllib.error.URLError) as untrusted:
        otlp_push_status(f"https://{address}", ca=None, token=token)
    assert isinstance(untrusted.value.reason, ssl.SSLCertVerificationError)


def test_service_logs_and_blueprint_metrics_reach_the_backends_over_tls_with_the_token(tls_stack, tmp_path):
    """The Service sends logs over OTLP/gRPC and Blueprint pushes metrics over OTLP/HTTP, both verifying the CA."""
    compose, ca, token = tls_stack
    url = start(compose, service=True)
    wait_for(lambda: assert_service_startup_logged(url))

    service = "http://" + compose("port", "attribution-service", "8000")
    otlp = "https://" + compose("port", "collector", "4318")
    namespace = f"otlp-tls-test-{uuid.uuid4().hex[:8]}"
    run_blueprint(
        service,
        otlp,
        namespace,
        tmp_path / "run.db",
        push_settings={
            "OTEL_EXPORTER_OTLP_CERTIFICATE": str(ca),
            # The SDK URL-decodes header values, so the space after Bearer is written as %20.
            "OTEL_EXPORTER_OTLP_HEADERS": f"Authorization=Bearer%20{token}",
        },
    )

    def pushed() -> None:
        rows = smoke.query(
            url,
            f'sum(last_over_time(attribution_connector_requests_total{{job="{namespace}/attribution-blueprint"}}[5m]))',
        )
        assert len(rows) == 1
        assert rows[0].value > 0

    wait_for(pushed)
