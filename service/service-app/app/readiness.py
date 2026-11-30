# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Liveness and readiness of the service, for probes and monitoring.

``/healthz`` only shows that the process answers HTTP. ``/readyz`` checks what
attribution needs: the rules are loaded, startup validated the event storage
configuration, and the task that removes expired attributors still runs. The
same checks are exported as metrics, read at each scrape.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass

import attribution_lib
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from prometheus_client import Gauge

from app.attributor_manager import AttributorManager

READY = Gauge("ready", "1 while every readiness check passes, otherwise 0", namespace="nvidia_attribution_service")
CHECK = Gauge(
    "readiness_check",
    "1 while one readiness check passes, otherwise 0",
    ["check"],
    namespace="nvidia_attribution_service",
)
ATTRIBUTORS = Gauge("attributors", "Attributors the service holds", namespace="nvidia_attribution_service")
PENDING_CLEANUPS = Gauge(
    "pending_cleanups",
    "Attributors whose resources are waiting to be released after a failed cleanup",
    namespace="nvidia_attribution_service",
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
            "checks": {name: problem or "ok" for name, problem in self.checks.items()},
        }


class ReadinessProbe:
    """Run the readiness checks of one application."""

    def __init__(self, app: FastAPI, manager: AttributorManager) -> None:
        """Keep the application, whose state startup fills in, and its attributor manager.

        Args:
            app: The service application.
            manager: The attributor manager of the application.
        """
        self._app = app
        self._manager = manager
        self._checks: dict[str, Callable[[], str | None]] = {
            "rules": self._rules,
            "startup": self._startup,
            "cleanup": self._cleanup,
        }

    def run(self) -> Readiness:
        """Run every check; a check that raises reports its exception type as its problem."""
        results: dict[str, str | None] = {}
        for name, check in self._checks.items():
            try:
                results[name] = check()
            except Exception as error:  # a probe never fails the request
                results[name] = f"check failed: {type(error).__name__}"
        return Readiness(results)

    def register_metrics(self) -> None:
        """Read the checks and attributor counts at each scrape."""
        READY.set_function(lambda: float(self.run().ready))
        for name in self._checks:
            CHECK.labels(check=name).set_function(lambda name=name: float(self.run().checks[name] is None))
        ATTRIBUTORS.set_function(lambda: float(len(self._current_manager().attributors)))
        PENDING_CLEANUPS.set_function(lambda: float(len(self._current_manager()._pending_cleanup)))

    def _current_manager(self) -> AttributorManager:
        """The manager the application uses now: an embedding process may replace ``app.state.aim`` after startup."""
        return getattr(self._app.state, "aim", None) or self._manager

    def _rules(self) -> str | None:
        engine = getattr(attribution_lib, "_rules_engine", None)
        if engine is None or not getattr(engine, "symptom_declarations", None):
            return "no attribution rules are loaded"
        return None

    def _startup(self) -> str | None:
        if getattr(self._app.state, "started", False) is not True:
            return "startup has not validated the event storage configuration yet"
        return None

    def _cleanup(self) -> str | None:
        task: asyncio.Task | None = getattr(self._app.state, "cleanup_task", None)
        if task is None:
            return "the expired-attributor cleanup task has not started"
        if task.done():
            return "the expired-attributor cleanup task stopped; expired attributors are no longer removed"
        return None


def add_probe_routes(app: FastAPI, probe: ReadinessProbe, version: str) -> None:
    """Serve ``/livez`` and ``/readyz`` outside the versioned API, so the OpenAPI document does not change."""

    @app.get("/livez", include_in_schema=False)
    def livez() -> JSONResponse:
        return JSONResponse({"status": "live"})

    @app.get("/readyz", include_in_schema=False)
    def readyz() -> JSONResponse:
        readiness = probe.run()
        return JSONResponse(readiness.body(version), status_code=200 if readiness.ready else 503)
