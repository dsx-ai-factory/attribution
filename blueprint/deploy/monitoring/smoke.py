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
MAX_SAMPLE_AGE_SECONDS = 30
HTTP_LABELS = 'job="attribution-service",handler="/metrics",method="GET"'
HTTP_COUNTER_QUERY = f'http_requests_total{{{HTTP_LABELS},status="2xx"}}'
HTTP_COUNT_QUERY = f"http_request_duration_seconds_count{{{HTTP_LABELS}}}"
HTTP_SUM_QUERY = f"http_request_duration_seconds_sum{{{HTTP_LABELS}}}"
HTTP_BUCKET_QUERY = f'http_request_duration_seconds_bucket{{{HTTP_LABELS},le="+Inf"}}'


class SmokeFailure(ValueError):
    """A monitoring failure with an operator-safe explanation, never backend content."""


def query(grafana_url: str, expression: str, *, at: float | None = None) -> list[dict]:
    """Query Prometheus through Grafana; never accept warnings or a partial response as proof."""
    parameters = {"query": expression}
    if at is not None:
        parameters["time"] = str(at)
    params = urllib.parse.urlencode(parameters)
    url = f"{grafana_url.rstrip('/')}/api/datasources/proxy/uid/{DATASOURCE}/api/v1/query?{params}"
    # This local smoke check must not send requests through a host's HTTP proxy.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(url, timeout=3) as response:
            payload = json.load(response)
    except OSError as error:
        raise SmokeFailure("datasource unavailable; check Grafana and its backend connection") from error
    except ValueError as error:
        raise SmokeFailure("datasource returned an unreadable response") from error
    if not isinstance(payload, dict):
        raise SmokeFailure("datasource returned a malformed response")
    if payload.get("status") != "success" or payload.get("warnings"):
        raise SmokeFailure("datasource query failed or returned a partial response")
    data = payload["data"]
    if data["resultType"] != "vector":
        raise SmokeFailure("datasource did not return an instant vector")
    return data["result"]


def assert_current(rows: list[dict], *, require_version: bool = False) -> None:
    """Require one positive result with a recent evaluation time; check() also verifies stored sample time."""
    if len(rows) != 1:
        raise SmokeFailure("expected exactly one metric series")
    row = rows[0]
    timestamp, value = row["value"]
    age = time.time() - float(timestamp)
    if not 0 <= age <= MAX_SAMPLE_AGE_SECONDS:
        raise SmokeFailure("query result is stale or has a future timestamp")
    if float(value) != 1:
        raise SmokeFailure("expected version value 1" if require_version else "scrape failed (up is not 1)")
    if require_version and not row["metric"].get("version"):
        raise SmokeFailure("Service version label is missing")


def check_freshness(grafana_url: str, expression: str, *, since: float | None, at: float | None = None) -> None:
    """Check stored sample time, including after restart, rather than query evaluation time."""
    stamps = query(grafana_url, f"timestamp({expression})", at=at)
    if len(stamps) != 1 or not 0 <= time.time() - float(stamps[0]["value"][1]) <= MAX_SAMPLE_AGE_SECONDS:
        raise SmokeFailure("sample stale or missing; check collection and target connectivity")
    if since is not None and float(stamps[0]["value"][1]) <= since:
        raise SmokeFailure("waiting for a metric sample collected after recovery")


def check_http_metrics(grafana_url: str, *, since: float | None = None) -> None:
    """Verify an HTTP counter and histogram retain their names, labels and consistent values."""
    # A fixed evaluation time avoids comparing samples from different scrapes.
    at = time.time()
    values = []
    for expression in (HTTP_COUNTER_QUERY, HTTP_COUNT_QUERY, HTTP_SUM_QUERY, HTTP_BUCKET_QUERY):
        rows = query(grafana_url, expression, at=at)
        if len(rows) != 1:
            raise SmokeFailure("HTTP metrics missing or ambiguous; check counter/histogram names and labels")
        value = float(rows[0]["value"][1])
        if not math.isfinite(value) or value < 0:
            raise SmokeFailure("HTTP metrics contain an invalid counter or histogram value")
        values.append(value)
        check_freshness(grafana_url, expression, since=since, at=at)
    counter, count, _, bucket = values
    if counter < 1 or counter != count or count != bucket:
        raise SmokeFailure("HTTP counter, histogram count and +Inf bucket do not agree")


def check(grafana_url: str, *, since: float | None = None) -> None:
    """Check scrape hops, Service version and representative HTTP metrics."""
    for expression, label in (
        (COLLECTOR_QUERY, "Collector scrape"),
        (SOURCE_QUERY, "Service scrape"),
        (VERSION_QUERY, "Service version"),
    ):
        try:
            assert_current(query(grafana_url, expression), require_version=expression == VERSION_QUERY)
            check_freshness(grafana_url, expression, since=since)
        except SmokeFailure as error:
            raise SmokeFailure(f"{label}: {error}") from error
        except (ValueError, KeyError, TypeError, IndexError) as error:
            raise SmokeFailure(f"{label}: malformed metric sample") from error
    try:
        check_http_metrics(grafana_url, since=since)
    except SmokeFailure:
        raise
    except (ValueError, KeyError, TypeError, IndexError) as error:
        raise SmokeFailure("HTTP metrics: malformed sample") from error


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
        except (OSError, ValueError, KeyError, TypeError, IndexError) as error:
            if time.monotonic() >= deadline:
                # Do not echo endpoints, backend responses or credentials.
                reason = str(error) if isinstance(error, SmokeFailure) else "malformed or unavailable monitoring data"
                parser.exit(1, f"Monitoring smoke test failed: {reason}. Refer to README.md.\n")
            time.sleep(1)
        else:
            print("PASS: Service version, both scrape hops and HTTP counter/histogram are queryable through Grafana.")
            return


if __name__ == "__main__":
    main()
