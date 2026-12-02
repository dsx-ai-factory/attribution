# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Liveness and readiness of the service, for probes and monitoring.

``/v2/healthz`` only shows that the process answers HTTP. ``/readyz`` checks what
attribution needs: the rules are loaded, startup validated the event storage
configuration, and the task that removes expired attributors still runs. The
same checks are exported as metrics, run once at each scrape.

Readiness does not drain the Service. When it stops, its server closes its
listener before the application shuts down, and Kubernetes removes a terminating
pod from its endpoints at the same time, so a load balancer can still send it a
request. docs/service-operators.md describes what a ``preStop`` delay can and
cannot do.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass

import attribution_lib
from attribution_lib import UninitializedRuleEngineError
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from loguru import logger
from prometheus_client import REGISTRY, Gauge
from prometheus_client.core import GaugeMetricFamily

ATTRIBUTORS = Gauge(
    "attributors", "Active attributors, which the API can reach", namespace="nvidia_attribution_service"
)


@dataclass(frozen=True)
class Readiness:
    """The result of every readiness check: each check's problem, or None when it passes."""

    checks: dict[str, str | None]

    @property
    def ready(self) -> bool:
        """Return whether every check passes."""
        return all(problem is None for problem in self.checks.values())

    def body(self, version: str) -> dict:
        """Return the response body: the status, the build version and each check's state."""
        return {
            "status": "ready" if self.ready else "not-ready",
            "version": version,
            "checks": {name: "ok" if problem is None else problem for name, problem in self.checks.items()},
        }


class ReadinessMetrics:
    """Export the readiness checks as the ``ready`` and ``readiness_check`` gauges, from one run per scrape."""

    def __init__(self) -> None:
        """Start without a probe: the registry collects once when it registers this collector."""
        self.probe: ReadinessProbe | None = None

    def collect(self) -> list[GaugeMetricFamily]:
        """Run the probe's checks once and return both gauges, without samples until a probe is set."""
        ready = GaugeMetricFamily(
            "nvidia_attribution_service_ready", "1 while every readiness check passes, otherwise 0"
        )
        check = GaugeMetricFamily(
            "nvidia_attribution_service_readiness_check",
            "1 while one readiness check passes, otherwise 0",
            labels=["check"],
        )
        if self.probe is not None:
            readiness = self.probe.run()
            ready.add_metric([], float(readiness.ready))
            for name, problem in readiness.checks.items():
                check.add_metric([name], float(problem is None))
        return [ready, check]


READINESS_METRICS = ReadinessMetrics()
REGISTRY.register(READINESS_METRICS)


class ReadinessProbe:
    """Run the readiness checks of one application."""

    def __init__(self, app: FastAPI) -> None:
        """Keep the application, whose state startup fills in.

        Args:
            app: The service application.
        """
        self._app = app
        self._checks: dict[str, Callable[[], str | None]] = {
            "rules": self._rules,
            "startup": self._startup,
            "cleanup": self._cleanup,
        }

    def run(self) -> Readiness:
        """Run every check; a check that raises is logged with its traceback and reports its exception type."""
        results: dict[str, str | None] = {}
        for name, check in self._checks.items():
            try:
                results[name] = check()
            except Exception as error:  # boundary: a probe never fails the request
                logger.exception(f"readiness check {name!r} raised")
                results[name] = f"check failed: {type(error).__name__}"
        return Readiness(results)

    def register_metrics(self) -> None:
        """Read the checks and the attributor count at each scrape.

        The gauges belong to the process, so the application that registers last owns them. A deployed Service
        runs one application per process.
        """
        READINESS_METRICS.probe = self
        ATTRIBUTORS.set_function(lambda: float(len(self._app.state.aim.attributors)))

    def _rules(self) -> str | None:
        try:
            engine = attribution_lib.get_rules_engine()
        except UninitializedRuleEngineError:
            return "no attribution rules are loaded"
        if not engine.symptom_declarations:
            return "no attribution rules are loaded"
        return None

    def _startup(self) -> str | None:
        if not self._app.state.started:
            return "startup has not validated the event storage configuration yet"
        return None

    def _cleanup(self) -> str | None:
        task: asyncio.Task | None = self._app.state.cleanup_task
        if task is None:
            return "the expired-attributor cleanup task has not started"
        if task.done():
            return "the expired-attributor cleanup task stopped; expired attributors are no longer removed"
        return None


def add_probe_routes(app: FastAPI, probe: ReadinessProbe, version: str) -> None:
    """Serve ``/livez`` and ``/readyz`` outside the versioned API, so the OpenAPI document does not change."""

    # Async, so a probe runs on the event loop instead of waiting for a worker thread that attribution may hold.
    @app.get("/livez", include_in_schema=False)
    async def livez() -> JSONResponse:
        return JSONResponse({"status": "live"})

    @app.get("/readyz", include_in_schema=False)
    async def readyz() -> JSONResponse:
        readiness = probe.run()
        return JSONResponse(readiness.body(version), status_code=200 if readiness.ready else 503)
