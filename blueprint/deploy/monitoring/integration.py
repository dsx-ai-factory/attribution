# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Test existing-Service monitoring, Collector failure, recovery and retained history locally."""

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


def main() -> None:
    """Operate only a dedicated monitoring test project; never stop the supplied Service."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target", required=True, help="Existing local Service host:port, reachable from Docker")
    parser.add_argument("--project", default="attribution-monitoring-test-existing")
    parser.add_argument("--grafana-port", type=int, default=13001)
    parser.add_argument("--prometheus-port", type=int, default=19091)
    args = parser.parse_args()
    if not re.fullmatch(r"attribution-monitoring-test-[a-z0-9-]+", args.project):
        parser.error("--project must start with attribution-monitoring-test- and use lowercase letters/digits/hyphens")
    if not re.fullmatch(r"[a-zA-Z0-9.-]+:[0-9]+", args.target):
        parser.error("--target must be host:port without a URL, path or credentials")
    if not all(1 <= port <= 65535 for port in (args.grafana_port, args.prometheus_port)):
        parser.error("ports must be in 1..65535")
    environment = {
        **os.environ,
        "COMPOSE_PROFILES": "",
        "MONITORING_SERVICE_TARGET": args.target,
        "MONITORING_GRAFANA_PORT": str(args.grafana_port),
        "MONITORING_PROMETHEUS_PORT": str(args.prometheus_port),
    }
    command = ["docker", "compose", "-p", args.project, "-f", str(Path(__file__).with_name("compose.yaml"))]

    def compose(*arguments: str) -> str:
        result = subprocess.run(
            [*command, *arguments], env=environment, capture_output=True, text=True, check=True, timeout=180
        )
        return result.stdout

    # Refuse to touch someone else's running project, even with the test prefix.
    if compose("ps", "--all", "--quiet").strip():
        parser.error("the test project already has containers; choose a fresh --project")
    url = f"http://127.0.0.1:{args.grafana_port}"
    try:
        compose("up", "-d")
        wait_for(lambda: smoke.check(url))
        services = set(compose("ps", "--services", "--status", "running").split())
        assert services == {"collector", "prometheus", "grafana"}, services
        print("PASS: existing Service monitored without starting another Attribution Service", flush=True)

        history_time = time.time()
        history = smoke.query(url, smoke.VERSION_QUERY, at=history_time)
        smoke.assert_current(history, require_version=True)
        compose("stop", "collector")

        def collector_is_down() -> None:
            rows = smoke.query(url, smoke.COLLECTOR_QUERY)
            assert len(rows) == 1 and float(rows[0]["value"][1]) == 0
            try:
                smoke.check(url)
            except ValueError:
                return
            raise AssertionError("a failed Collector scrape must fail the smoke check")

        wait_for(collector_is_down)
        print("PASS: Collector outage visible and smoke check fails", flush=True)
        compose("start", "collector")
        wait_for(lambda: smoke.check(url))
        print("PASS: fresh metrics recover after Collector restart", flush=True)

        compose("down")  # Deliberately preserve named volumes.
        compose("up", "-d")
        wait_for(lambda: smoke.check(url))
        assert smoke.query(url, smoke.VERSION_QUERY, at=history_time) == history
        print("PASS: pre-restart history survives stack recreation and fresh metrics resume", flush=True)
    finally:
        compose("down")
        print("Stopped test monitoring containers; retained their volumes; existing Service untouched", flush=True)


if __name__ == "__main__":
    main()
