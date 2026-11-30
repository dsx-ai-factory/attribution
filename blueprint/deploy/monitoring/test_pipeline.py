# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Run opt-in Docker regressions with a synthetic endpoint and the pinned monitoring images."""

import os
import subprocess
import time
import urllib.request
import uuid
from pathlib import Path
from unittest.mock import patch

import integration
import pytest
import smoke


@pytest.mark.skipif(os.environ.get("MONITORING_PIPELINE_TEST") != "1", reason="opt-in local Docker regression")
def test_recovered_http_error_and_same_address_upgrade_preserve_correct_monitoring():
    """Verify recovered 500s, metric conversion, version rotation and historical retention."""
    project = f"attribution-monitoring-test-regression-{uuid.uuid4().hex[:8]}"
    with patch(
        "sys.argv",
        [
            "integration.py",
            "--demo",
            "--project",
            project,
            "--service-port",
            "18003",
            "--grafana-port",
            "13003",
            "--prometheus-port",
            "19093",
        ],
    ):
        args = integration.parse_arguments()
    compose = integration.compose_command(args)
    url = "http://127.0.0.1:13003"
    fixture = "http://127.0.0.1:18003"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def control(path):
        with opener.open(urllib.request.Request(fixture + path, data=b"", method="POST"), timeout=3):
            pass

    def recovered_error():
        smoke.check(url, target=args.target)
        rows = smoke.query(
            url,
            smoke.service_query(
                'http_requests_total{job="attribution-service",handler="/metrics",method="GET",status="5xx"}',
                args.target,
            ),
        )
        assert len(rows) == 1 and rows[0].value == 1

    def upgraded():
        smoke.check(url, target=args.target)
        rows = smoke.query(url, smoke.service_query(smoke.VERSION_QUERY, args.target))
        assert len(rows) == 1 and rows[0].labels["version"] == "fixture-after"

    fixture_id = None
    try:
        compose("build", "attribution-service")
        # Explicit run selects only this fixture. Normal Compose startup and the
        # monitoring-only customer path remain unchanged.
        fixture_id = compose(
            "run",
            "-d",
            "--rm",
            "--no-deps",
            "--service-ports",
            "--use-aliases",
            "--volume",
            f"{Path(__file__).with_name('metrics_fixture.py')}:/metrics_fixture.py:ro",
            "--entrypoint",
            "/app/.venv/bin/python",
            "attribution-service",
            "/metrics_fixture.py",
        ).strip()
        compose("up", "-d", "collector", "prometheus", "grafana")
        integration.wait_for(lambda: smoke.check(url, target=args.target))
        control("/fail-next")
        integration.wait_for(recovered_error)
        # Cross-metric equality belongs here: all statuses, a controlled source,
        # one evaluation time, and exact expected labels after OTel conversion.
        at = time.time()
        total = smoke.query(
            url,
            "sum("
            + smoke.service_query(
                'http_requests_total{job="attribution-service",handler="/metrics",method="GET"}', args.target
            )
            + ")",
            at=at,
        )
        count = smoke.query(url, smoke.service_query(smoke.HTTP_COUNT_QUERY, args.target), at=at)
        bucket = smoke.query(url, smoke.service_query(smoke.HTTP_BUCKET_QUERY, args.target), at=at)
        assert len(total) == len(count) == len(bucket) == 1
        assert total[0].value == count[0].value == bucket[0].value
        version = smoke.service_query(smoke.VERSION_QUERY, args.target)
        history = smoke.query(url, version, at=at)
        stamp = smoke.stored_timestamp(url, version, at=at)
        assert len(history) == 1 and history[0].labels["version"] == "fixture-before"
        control("/upgrade")
        integration.wait_for(upgraded)
        assert smoke.query(url, version, at=at) == history
        assert smoke.stored_timestamp(url, version, at=at) == stamp
    finally:
        try:
            # Compose down does not stop a one-off `compose run` container.
            if fixture_id is not None:
                subprocess.run(["docker", "stop", fixture_id], check=True, capture_output=True, timeout=30)
        finally:
            compose("down")  # Keep monitoring history; never remove volumes.
