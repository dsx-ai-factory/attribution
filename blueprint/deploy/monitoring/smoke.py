# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Verify Service metrics through the provisioned Grafana datasource, without third-party packages."""

from __future__ import annotations

import argparse
import json
import math
import time
import urllib.error
import urllib.parse
import urllib.request

DATASOURCE = "attribution-prometheus"
VERSION_QUERY = 'nvidia_attribution_service_version_info{job="attribution-service"}'
SOURCE_QUERY = 'up{job="attribution-service"}'
COLLECTOR_QUERY = 'up{job="attribution-collector"}'


def query(grafana_url: str, expression: str, *, at: float | None = None) -> list[dict]:
    """Query Prometheus through Grafana; never accept warnings or a partial response as proof."""
    parameters = {"query": expression}
    if at is not None:
        parameters["time"] = str(at)
    params = urllib.parse.urlencode(parameters)
    url = f"{grafana_url.rstrip('/')}/api/datasources/proxy/uid/{DATASOURCE}/api/v1/query?{params}"
    # This local smoke check must not send requests through a host's HTTP proxy.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(url, timeout=3) as response:
        payload = json.load(response)
    if payload.get("status") != "success" or payload.get("warnings"):
        raise ValueError("The datasource query did not return a complete successful response")
    data = payload["data"]
    if data["resultType"] != "vector":
        raise ValueError("Expected an instant-vector response")
    return data["result"]


def assert_current(rows: list[dict], *, require_version: bool = False) -> None:
    """Require one positive result with a recent evaluation time; check() also verifies stored sample time."""
    if len(rows) != 1:
        raise ValueError("Expected exactly one metric series")
    row = rows[0]
    timestamp, value = row["value"]
    age = time.time() - float(timestamp)
    if not 0 <= age <= 30 or float(value) != 1:
        raise ValueError("Expected a current metric with value 1")
    if require_version and not row["metric"].get("version"):
        raise ValueError("The Service version label is missing")


def check(grafana_url: str, *, since: float | None = None) -> None:
    """Check both scrape hops and the Service's actual version metric."""
    for expression in (COLLECTOR_QUERY, SOURCE_QUERY, VERSION_QUERY):
        assert_current(query(grafana_url, expression), require_version=expression == VERSION_QUERY)
        # Instant-vector response timestamps are evaluation times, not sample times.
        stamps = query(grafana_url, f"timestamp({expression})")
        if len(stamps) != 1 or not 0 <= time.time() - float(stamps[0]["value"][1]) <= 30:
            raise ValueError("The underlying metric sample is stale or missing")
        if since is not None and float(stamps[0]["value"][1]) <= since:
            raise ValueError("Waiting for a metric sample collected after recovery")


def main() -> None:
    """Wait for the monitoring path to become queryable, then report success or failure."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--grafana-url", default="http://127.0.0.1:13000")
    parser.add_argument("--timeout", type=float, default=90)
    args = parser.parse_args()
    if not math.isfinite(args.timeout) or args.timeout <= 0:
        parser.error("--timeout must be positive and finite")
    deadline = time.monotonic() + args.timeout
    while True:
        try:
            check(args.grafana_url)
        except (OSError, ValueError, KeyError, TypeError) as error:
            if time.monotonic() >= deadline:
                # Do not echo endpoints, backend responses or credentials.
                parser.exit(1, f"Monitoring smoke test failed ({type(error).__name__}). Refer to README.md.\n")
            time.sleep(1)
        else:
            print("PASS: Service version and both scrape hops are queryable through Grafana.")
            return


if __name__ == "__main__":
    main()
