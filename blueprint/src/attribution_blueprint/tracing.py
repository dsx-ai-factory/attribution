# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Optional traces: one span per pass, a child span per execution, and a child span per stage of each.

Traces are off unless ``ATTRIBUTION_TRACES_OTLP_ENDPOINT`` names an OTLP/HTTP
receiver. Unlike metric labels, span attributes may carry the job and attempt
IDs, so an operator can follow one job through its stages. Every method is
contained: a tracing failure never reaches attribution.
"""

from __future__ import annotations

import functools
from collections.abc import Callable, Iterable, Mapping
from typing import Any

from loguru import logger
from opentelemetry import trace
from opentelemetry.trace import Span, Status, StatusCode

from attribution_blueprint.operations import Stage
from attribution_blueprint.reporting import PassScope, ReportingSettings, delivery_status, error_code, pass_outcome
from attribution_blueprint.result import ConnectorReport, IngestionReport

TRACES_ENDPOINT_VARIABLE = "ATTRIBUTION_TRACES_OTLP_ENDPOINT"
_tracer = trace.get_tracer("attribution_blueprint")
_FAILED = {"output_failed", "no_result", "error"}


def _add_error_event(span: Span, error: BaseException) -> None:
    """Record an error on ``span`` by its class and reason code only: its message and traceback can hold secrets."""
    span.add_event("exception", {"exception.type": type(error).__name__, "attribution.reason": error_code(error).value})


def _contained(method: Callable[..., None]) -> Callable[..., None]:
    @functools.wraps(method)
    def contained(self: Any, *args: Any, **kwargs: Any) -> None:
        try:
            method(self, *args, **kwargs)
        except Exception as error:
            logger.debug(f"tracing failed: {type(error).__name__}")

    return contained


class PassTracing:
    """Trace one pass. Its span ends with the pass's outcome."""

    def __init__(self, scope: PassScope, settings: ReportingSettings | None) -> None:
        attributes = {"attribution.config": scope.config or ""}
        if settings is not None:
            attributes["attribution.installation"] = settings.installation_id
            if settings.path is not None:
                attributes["attribution.path"] = settings.path
        self._scope = scope
        self.span: Span = _tracer.start_span("attribution.pass", attributes=attributes)
        self._discover = _tracer.start_span("attribution.stage discover", context=trace.set_span_in_context(self.span))
        self.counts: dict[str, int] = {"attempted": 0, "succeeded": 0, "failed": 0, "conflicted": 0}
        self._ended = False

    @_contained
    def started(self) -> None:
        pass

    @_contained
    def discovered(self, count: int, contexts: Iterable[Mapping[str, Any]] = ()) -> None:
        self._discover.set_attribute("attribution.discovered", count)
        self._discover.end()

    def attempt(self, ctx: Mapping[str, Any]) -> AttemptTracing:
        self.counts["attempted"] += 1
        return AttemptTracing(self, ctx)

    @_contained
    def output_closed(self, sink: object, error: BaseException) -> None:
        self.span.add_event("output close failed", {"error.type": type(error).__name__})

    @_contained
    def finish(self) -> None:
        status, code, _stage = pass_outcome(self.counts, not_configured=self._scope.not_configured)
        self._end(status, None if code is None else code.value)

    @_contained
    def finish_incomplete_discovery(self) -> None:
        self._end("failed", "discovery_incomplete")

    @_contained
    def finish_raised(self, error: BaseException) -> None:
        _add_error_event(self.span, error)
        self._end("failed", error_code(error).value)

    @_contained
    def skipped(self) -> None:
        self._end("skipped", "earlier_config_failed")

    def context_finished(self, outcome: str) -> None:
        key = {"ok": "succeeded", "conflicted": "conflicted"}.get(outcome, "failed")
        self.counts[key] += 1

    def _end(self, status: str, reason: str | None) -> None:
        if self._ended:
            return
        self._ended = True
        if self._discover.is_recording():
            self._discover.end()
        self.span.set_attribute("attribution.status", status)
        if reason is not None:
            self.span.set_attribute("attribution.reason", reason)
        if status in ("failed", "partial"):
            self.span.set_status(Status(StatusCode.ERROR, reason or status))
        self.span.end()


class AttemptTracing:
    """Trace one execution under its pass, with a child span for each stage."""

    def __init__(self, pass_tracing: PassTracing, ctx: Mapping[str, Any]) -> None:
        self._pass = pass_tracing
        attributes = {
            f"attribution.{key}": str(ctx[name])
            for key, name in (
                ("context_id", "id"),
                ("job_id", "job_id"),
                ("attempt_id", "attempt_id"),
                ("cluster", "cluster"),
            )
            if ctx.get(name) not in (None, "")
        }
        self._span = _tracer.start_span(
            "attribution.execution", context=trace.set_span_in_context(pass_tracing.span), attributes=attributes
        )
        self._stage_span = self._child(Stage.COLLECT)
        self._ended = False

    @_contained
    def stage(self, stage: Stage) -> None:
        self._stage_span.end()
        self._stage_span = self._child(stage)

    @_contained
    def evidence(
        self,
        framework: str,
        report: ConnectorReport,
        ingestion: IngestionReport,
        error: BaseException | None = None,
        *,
        collected_at: float,
    ) -> None:
        self._span.add_event(
            "evidence",
            {
                "attribution.source": str(report.get("source", "")),
                "attribution.framework": framework,
                "attribution.collection": str(report.get("status", "")),
                "attribution.observations": int(ingestion.get("attempted", 0)),
            },
        )

    @_contained
    def delivered(self, sink: object, error: BaseException | None = None, *, seconds: float) -> None:
        attributes = {
            "attribution.output": type(sink).__name__,
            "attribution.result": "ok" if error is None else delivery_status(error),
        }
        self._span.add_event("delivery", attributes)

    @_contained
    def attributed(self, accepted: bool) -> None:
        self._end("ok" if accepted else "output_failed")

    @_contained
    def verdict_failed(self) -> None:
        self._end("no_result")

    @_contained
    def conflicted(self) -> None:
        self._end("conflicted")

    def cleanup_failed(self, error: BaseException) -> None:
        """Do nothing: the session is deleted after the attempt's span ends, and the failure is reported elsewhere."""

    @_contained
    def raised(self, error: BaseException) -> None:
        _add_error_event(self._span, error)
        self._end("error")

    def _child(self, stage: Stage) -> Span:
        return _tracer.start_span(f"attribution.stage {stage.value}", context=trace.set_span_in_context(self._span))

    def _end(self, outcome: str) -> None:
        if self._ended:
            return
        self._ended = True
        self._stage_span.end()
        self._span.set_attribute("attribution.outcome", outcome)
        if outcome in _FAILED:
            self._span.set_status(Status(StatusCode.ERROR, outcome))
        self._span.end()
        self._pass.context_finished(outcome)


def start_pass_tracing(scope: PassScope, settings: ReportingSettings | None) -> PassTracing | None:
    """Return the tracing of one pass, or None while no tracer provider is configured."""
    if isinstance(trace.get_tracer_provider(), trace.ProxyTracerProvider):
        return None
    try:
        return PassTracing(scope, settings)
    except Exception as error:
        logger.debug(f"tracing failed: {type(error).__name__}")
        return None
