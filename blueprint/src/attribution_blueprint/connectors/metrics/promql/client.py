# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from collections.abc import Callable
from functools import partial
from typing import Any

from loguru import logger
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from attribution_blueprint.connectors.auth import Auth
from attribution_blueprint.exceptions import BlueprintComponentError
from attribution_blueprint.telemetry import MeteredSession, record_series

# Prometheus and Mimir use RE2 for label-match regexes. Python's re.escape()
# also escapes hyphens (`\-`), which RE2 rejects.
_RE2_METAS = frozenset(r".\+*?()[]{}|^$")


def re2_escape(value: str) -> str:
    return "".join("\\" + char if char in _RE2_METAS else char for char in value)


def promql_string(value: str) -> str:
    """Quote a string for use as a PromQL label-matcher value."""
    escaped = value.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')
    return f'"{escaped}"'


class PromQLStatusError(BlueprintComponentError):
    """The API answered a query without a usable success response.

    ``reason`` says how, without the query name: a status other than ``success``, or a success without a result list.
    """

    def __init__(self, name: str, *, reason: str, detail: str = "") -> None:
        super().__init__(f"promql query {name!r} {reason}")
        self.name = name
        self.reason = reason
        # The server's own error text, for the log; it stays out of the reason and the message.
        self.detail = detail

    def __reduce__(self) -> tuple[Callable[..., PromQLStatusError], tuple[str]]:
        """Pickle with every constructor argument, passing the keyword-only ones by name."""
        return (partial(type(self), reason=self.reason, detail=self.detail), (self.name,))


class PrometheusClient:
    """Small synchronous client for Prometheus-compatible query APIs."""

    def __init__(
        self,
        *,
        endpoint: str,
        auth: Auth | None = None,
        timeout_seconds: float = 60.0,
    ):
        self.endpoint = endpoint.rstrip("/")
        self.timeout_seconds = timeout_seconds
        self.session = MeteredSession("promql", ("/api/v1/query", "/api/v1/query_range"))
        retry = Retry(
            total=5,
            connect=5,
            read=5,
            status=5,
            backoff_factor=0.5,
            status_forcelist=(429, 502, 503, 504),
            allowed_methods=frozenset({"GET", "POST"}),
        )
        adapter = HTTPAdapter(max_retries=retry)
        self.session.mount("https://", adapter)
        self.session.mount("http://", adapter)
        if auth is not None:
            kwargs = auth.request_kwargs()
            if "headers" in kwargs:
                self.session.headers.update(kwargs["headers"])
            if "cert" in kwargs:
                self.session.cert = kwargs["cert"]
            if "verify" in kwargs:
                self.session.verify = kwargs["verify"]

    def query(self, *, name: str, query: str, timestamp: int, raise_on_status: bool = False) -> list[dict[str, Any]]:
        """Evaluate an instant query, optionally raising on an unusable response."""
        return self._post_result(
            name=name,
            path="/api/v1/query",
            data={"query": query, "time": timestamp},
            raise_on_status=raise_on_status,
        )

    def query_range(
        self,
        *,
        name: str,
        query: str,
        start: int,
        end: int,
        step: int,
        raise_on_status: bool = False,
    ) -> list[dict[str, Any]]:
        """Run a range query; with ``raise_on_status``, a response without usable success raises PromQLStatusError."""
        return self._post_result(
            name=name,
            path="/api/v1/query_range",
            data={"query": query, "start": start, "end": end, "step": step},
            raise_on_status=raise_on_status,
        )

    def _post_result(
        self, *, name: str, path: str, data: dict[str, Any], raise_on_status: bool = False
    ) -> list[dict[str, Any]]:
        response = self.session.post(
            f"{self.endpoint}{path}",
            data=data,
            timeout=self.timeout_seconds,
        )
        response.raise_for_status()
        payload = response.json() or {}
        # A body that is not a PromQL envelope (a JSON object) has no success status either.
        if not isinstance(payload, dict):
            payload = {"status": None, "error": "response is not a JSON object"}
        if payload.get("status") != "success":
            detail = str(payload.get("error") or payload.get("errorType") or "<no detail>")
            if raise_on_status:
                # The reason keeps the errorType; the caller logs the server's error text from detail.
                error_type = payload.get("errorType")
                kind = f" (errorType={error_type!r})" if isinstance(error_type, str) and error_type else ""
                raise PromQLStatusError(name, reason=f"returned status={payload.get('status')!r}{kind}", detail=detail)
            logger.warning(f"promql query {name!r} returned status={payload.get('status')!r}: {detail}")
            return []
        response_data = payload.get("data")
        result = response_data.get("result") if isinstance(response_data, dict) else None
        if not isinstance(result, list):
            # A success without a result list is malformed: the query's evidence is missing, not empty.
            if raise_on_status:
                raise PromQLStatusError(name, reason="returned success without a result list")
            if result is not None or not isinstance(response_data, dict):
                logger.warning(f"promql query {name!r} returned a non-list result")
            return []
        # Scalar and string results are a single [timestamp, value] pair, not series.
        if response_data.get("resultType") in ("vector", "matrix"):
            record_series("promql", path, len(result))
        return result
