# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Test local monitoring recovery using an existing Service or an opt-in disposable Service."""

import argparse
import os
import re
import subprocess
import time
from collections.abc import Callable
from pathlib import Path

import smoke


def wait_for(check: Callable[[], None], timeout: float = 90) -> None:
    """Retry a read-only assertion while the local services converge."""
    deadline = time.monotonic() + timeout
    while True:
        try:
            check()
            return
        except (OSError, ValueError, KeyError, TypeError, AssertionError):
            if time.monotonic() >= deadline:
                raise
            time.sleep(1)


def parse_arguments() -> argparse.Namespace:
    """Validate the dedicated project name, target and local ports before operating Docker."""
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--target", help="Existing local Service host:port, reachable from Docker; never stopped")
    source.add_argument("--demo", action="store_true", help="Build a disposable Service and test its outage too")
    parser.add_argument("--project", default="attribution-monitoring-test-existing")
    parser.add_argument("--grafana-port", type=int, default=13_001)
    parser.add_argument("--prometheus-port", type=int, default=19_091)
    parser.add_argument("--service-port", type=int, default=18_001, help="Localhost Service port for --demo only")
    args = parser.parse_args()
    if not re.fullmatch(r"attribution-monitoring-test-[a-z0-9-]+", args.project):
        parser.error("--project must start with attribution-monitoring-test- and use lowercase letters/digits/hyphens")
    try:
        args.target = smoke.validate_target("attribution-service:8000" if args.demo else args.target)
    except smoke.SmokeFailure as error:
        parser.error(str(error))
    if not all(1 <= port <= 65_535 for port in (args.grafana_port, args.prometheus_port, args.service_port)):
        parser.error("ports must be in 1..65535")
    return args


def compose_command(args: argparse.Namespace) -> Callable[..., str]:
    """Build a Compose runner scoped to this test project, with an explicit optional demo profile."""
    environment = {
        **os.environ,
        "COMPOSE_PROFILES": "",
        "MONITORING_SERVICE_TARGET": args.target,
        "MONITORING_SERVICE_PORT": str(args.service_port),
        "MONITORING_GRAFANA_PORT": str(args.grafana_port),
        "MONITORING_PROMETHEUS_PORT": str(args.prometheus_port),
    }
    command = ["docker", "compose", "-p", args.project, "-f", str(Path(__file__).with_name("compose.yaml"))]
    if args.demo:
        command.extend(["--profile", "demo"])

    def compose(*arguments: str) -> str:
        result = subprocess.run(
            [*command, *arguments], env=environment, capture_output=True, text=True, check=True, timeout=180
        )
        return result.stdout

    return compose


def scrape_is_down(url: str, expression: str, *, target: str) -> None:
    """Require a failed scrape and rejection by the normal smoke check."""
    rows = smoke.query(url, expression)
    if len(rows) != 1 or rows[0].value != 0:
        raise ValueError("Target has not yet been observed down")
    try:
        smoke.check(url, target=target)
    except ValueError:
        return
    raise AssertionError("a failed scrape must fail the smoke check")


def assert_cached_timestamp(url: str, expression: str, *, previous_scrape: float, expected: float) -> None:
    """Allow stale-series removal, but never allow cached Service samples to be restamped."""
    if smoke.stored_timestamp(url, smoke.COLLECTOR_QUERY) <= previous_scrape:
        raise ValueError("Waiting for another Prometheus scrape of the Collector")
    stamps = smoke.query(url, f"timestamp({expression})")
    if stamps and (len(stamps) != 1 or stamps[0].value != expected):
        raise AssertionError("a cached Service sample was given a new timestamp")


def check_service_recovery(compose: Callable[..., str], url: str, *, target: str) -> None:
    """Stop and restore only the explicitly opted-in Service owned by the dedicated test project."""
    source = smoke.service_query(smoke.SOURCE_QUERY, target)
    version = smoke.service_query(smoke.VERSION_QUERY, target)
    stamp = smoke.stored_timestamp(url, version)
    compose("stop", "attribution-service")
    wait_for(lambda: scrape_is_down(url, source, target=target))
    # The stopped Service cannot produce a fresh version sample. Wait for another
    # downstream scrape to prove any cached value keeps its original source time.
    # A stale marker may instead remove the series from current queries.
    previous_scrape = smoke.stored_timestamp(url, smoke.COLLECTOR_QUERY)
    wait_for(lambda: assert_cached_timestamp(url, version, previous_scrape=previous_scrape, expected=stamp))
    print("PASS: disposable Service outage visible and smoke check fails", flush=True)
    print("PASS: absent or cached Service sample cannot acquire a fresh source timestamp", flush=True)
    recovery_time = time.time()
    compose("start", "attribution-service")
    wait_for(lambda: smoke.check(url, target=target, since=recovery_time))
    print("PASS: fresh metrics recover after disposable Service restart", flush=True)


def check_recovery(compose: Callable[..., str], url: str, *, target: str) -> None:
    """Check Collector recovery and persistence across monitoring-stack recreation."""
    history_time = time.time()
    version = smoke.service_query(smoke.VERSION_QUERY, target)
    history = smoke.query(url, version, at=history_time)
    history_timestamp = smoke.stored_timestamp(url, version, at=history_time)
    smoke.assert_current(history, require_version=True)
    compose("stop", "collector")
    wait_for(lambda: scrape_is_down(url, smoke.COLLECTOR_QUERY, target=target))
    print("PASS: Collector outage visible and smoke check fails", flush=True)
    recovery_time = time.time()
    compose("start", "collector")
    wait_for(lambda: smoke.check(url, target=target, since=recovery_time))
    print("PASS: fresh metrics recover after Collector restart", flush=True)
    compose("down")  # Deliberately preserve named volumes.
    recovery_time = time.time()
    compose("up", "-d")
    wait_for(lambda: smoke.check(url, target=target, since=recovery_time))
    if (
        smoke.query(url, version, at=history_time) != history
        or smoke.stored_timestamp(url, version, at=history_time) != history_timestamp
    ):
        raise AssertionError("pre-restart history was not preserved")
    print("PASS: pre-restart history survives stack recreation and fresh metrics resume", flush=True)


def check_retargeting(compose: Callable[..., str], args: argparse.Namespace, url: str) -> None:
    """Retarget only the disposable fixture; retain and distinguish both instance histories."""
    history_time = time.time()
    old_source = smoke.service_query(smoke.SOURCE_QUERY, args.target)
    history = smoke.query(url, old_source, at=history_time)
    smoke.assert_current(history)
    history_timestamp = smoke.stored_timestamp(url, old_source, at=history_time)
    compose("down")
    compose("up", "-d", "attribution-service")
    # Resolve only the disposable Service on its private network. Derived
    # container names can exceed DNS's label-length limit for long project names.
    address = compose(
        "exec",
        "-T",
        "attribution-service",
        "/app/.venv/bin/python",
        "-c",
        "import socket; print(socket.gethostbyname('attribution-service'))",
    ).strip()
    changed = argparse.Namespace(**vars(args))
    changed.target = smoke.validate_target(f"{address}:8000")
    retargeted = compose_command(changed)
    retargeted("up", "-d")
    wait_for(lambda: smoke.check(url, target=changed.target))
    if (
        smoke.query(url, old_source, at=history_time) != history
        or smoke.stored_timestamp(url, old_source, at=history_time) != history_timestamp
    ):
        raise AssertionError("retargeting test did not retain old-target history")
    print("PASS: retargeted checks succeed while old-target history remains", flush=True)


def main() -> None:
    """Operate only a dedicated test project; never stop a supplied external Service."""
    args = parse_arguments()
    compose = compose_command(args)

    # Refuse to touch someone else's running project, even with the test prefix.
    if compose("ps", "--all", "--quiet").strip():
        raise SystemExit("the test project already has containers; choose a fresh --project")
    url = f"http://127.0.0.1:{args.grafana_port}"
    try:
        startup = ("up", "--build", "-d") if args.demo else ("up", "-d")
        compose(*startup)
        wait_for(lambda: smoke.check(url, target=args.target))
        services = set(compose("ps", "--services", "--status", "running").split())
        expected = {"collector", "prometheus", "grafana"}
        if args.demo:
            expected.add("attribution-service")
        if services != expected:
            raise AssertionError("unexpected services in dedicated test project")
        if args.demo:
            check_service_recovery(compose, url, target=args.target)
        else:
            print("PASS: existing Service monitored without starting another Attribution Service", flush=True)

        check_recovery(compose, url, target=args.target)
        if args.demo:
            check_retargeting(compose, args, url)
    finally:
        compose("down")
        print("Stopped dedicated test containers; retained volumes; external Services untouched", flush=True)


if __name__ == "__main__":
    main()
