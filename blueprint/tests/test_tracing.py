# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Check the optional pass, execution and stage spans."""

import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from opentelemetry import trace
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode

from attribution_blueprint import telemetry, tracing
from attribution_blueprint.connectors.outputs.kafka.connector import KafkaDeliveryUncertainError
from attribution_blueprint.reporting import PassScope, ReportingSettings
from tests.test_reporting import SYNTHETIC_TOKEN, WINDOW, _attribution, _collector, _ctx, _ListOutput, _pipeline


@pytest.fixture(scope="module")
def spans():
    """Install one tracer provider for this module: OpenTelemetry accepts only the first in a process."""
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    trace.set_tracer_provider(provider)
    return exporter


def _run(spans, contexts, **parts):
    spans.clear()
    pass_tracing = tracing.start_pass_tracing(PassScope(config="t"), ReportingSettings("site-t", path="test"))
    assert pass_tracing is not None
    _pipeline(contexts, reporter=pass_tracing, **parts).analyze(since=WINDOW[0], until=WINDOW[1])
    pass_tracing.finish()
    return {s.name: s for s in spans.get_finished_spans()}, spans.get_finished_spans()


def test_a_pass_is_one_span_with_an_execution_span_per_job_and_a_span_per_stage(spans):
    named, finished = _run(spans, [_ctx("1"), _ctx("2")])
    root = named["attribution.pass"]
    assert root.attributes["attribution.status"] == "succeeded"
    assert root.attributes["attribution.installation"] == "site-t"
    executions = [s for s in finished if s.name == "attribution.execution"]
    assert sorted(s.attributes["attribution.job_id"] for s in executions) == ["1", "2"]
    assert all(s.parent.span_id == root.context.span_id for s in executions)
    stages = {s.name for s in finished if s.name.startswith("attribution.stage")}
    assert stages == {f"attribution.stage {stage}" for stage in ("discover", "collect", "attribute", "output")}
    assert all(s.end_time is not None for s in finished)


def test_a_failed_execution_and_pass_carry_an_error_status(spans):
    attribution = _attribution()
    attribution.get_attribution.return_value = None
    named, finished = _run(spans, [_ctx("1")], attribution=attribution)
    (execution,) = [s for s in finished if s.name == "attribution.execution"]
    assert (execution.attributes["attribution.outcome"], execution.status.status_code) == (
        "no_result",
        StatusCode.ERROR,
    )
    assert named["attribution.pass"].attributes["attribution.reason"] == "contexts_failed"


def test_a_pass_that_raises_records_the_exception(spans):
    spans.clear()
    pass_tracing = tracing.start_pass_tracing(PassScope(config="t"), None)
    pass_tracing.finish_raised(RuntimeError("boom"))
    pass_tracing.finish()  # A second ending is ignored.
    (root,) = [s for s in spans.get_finished_spans() if s.name == "attribution.pass"]
    assert root.attributes["attribution.reason"] == "exception"
    assert root.events[0].name == "exception"


def test_an_error_event_carries_its_class_and_code_but_never_its_message(spans):
    attribution = _attribution()
    attribution.create_attributor.side_effect = RuntimeError(f"token={SYNTHETIC_TOKEN}")
    spans.clear()
    pass_tracing = tracing.start_pass_tracing(PassScope(config="t"), None)
    _pipeline([_ctx("1")], attribution=attribution, reporter=pass_tracing).analyze(since=WINDOW[0], until=WINDOW[1])
    pass_tracing.finish_raised(ConnectionError(f"token={SYNTHETIC_TOKEN}"))
    events = [event for span in spans.get_finished_spans() for event in span.events if event.name == "exception"]
    assert [dict(event.attributes) for event in events] == [
        {"exception.type": "RuntimeError", "attribution.reason": "exception"},
        {"exception.type": "ConnectionError", "attribution.reason": "connection_failed"},
    ]


def test_an_unconfirmed_delivery_is_uncertain_in_the_trace(spans):
    outputs = [_ListOutput(), _ListOutput(error=KafkaDeliveryUncertainError("unconfirmed"))]
    _named, finished = _run(spans, [_ctx("1")], outputs=outputs)
    (execution,) = [s for s in finished if s.name == "attribution.execution"]
    results = [event.attributes["attribution.result"] for event in execution.events if event.name == "delivery"]
    assert results == ["ok", "uncertain"]


def test_an_interrupt_ends_the_execution_span_it_stopped(spans):
    spans.clear()
    pass_tracing = tracing.start_pass_tracing(PassScope(config="t"), None)
    pipeline = _pipeline([_ctx("1")], collectors=[_collector(raises=KeyboardInterrupt())], reporter=pass_tracing)
    with pytest.raises(KeyboardInterrupt):
        pipeline.analyze(since=WINDOW[0], until=WINDOW[1])
    pass_tracing.finish_raised(KeyboardInterrupt())
    names = [s.name for s in spans.get_finished_spans()]
    assert {"attribution.execution", "attribution.stage collect", "attribution.pass"} <= set(names)


def test_tracing_is_off_without_a_provider(monkeypatch):
    monkeypatch.setattr(trace, "get_tracer_provider", lambda: trace.ProxyTracerProvider())
    assert tracing.start_pass_tracing(PassScope(), None) is None


def test_a_malformed_traces_url_is_rejected():
    with pytest.raises(ValueError, match=telemetry.TRACES_ENDPOINT_VARIABLE):
        telemetry.enable_traces_from_env({telemetry.TRACES_ENDPOINT_VARIABLE: "collector:4318"})
    telemetry.enable_traces_from_env({}).shutdown()


def test_the_cli_sends_the_pass_span_before_it_exits(tmp_path):
    received = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802 - the handler interface names it
            request = ExportTraceServiceRequest()
            request.ParseFromString(self.rfile.read(int(self.headers["Content-Length"])))
            received.append(request)
            self.send_response(200)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    config = tmp_path / "traced.toml"
    config.write_text("")
    script = f"import sys; from attribution_blueprint import cli; sys.exit(cli.main(['--config', {str(config)!r}]))"
    env = {**os.environ, telemetry.TRACES_ENDPOINT_VARIABLE: f"http://127.0.0.1:{server.server_address[1]}"}
    result = subprocess.run([sys.executable, "-c", script], env=env, cwd=tmp_path, capture_output=True, timeout=60)
    server.shutdown()
    assert result.returncode == 0, result.stderr
    spans = [s for r in received for rs in r.resource_spans for ss in rs.scope_spans for s in ss.spans]
    (root,) = [s for s in spans if s.name == "attribution.pass"]
    attributes = {a.key: a.value.string_value for a in root.attributes}
    assert (attributes["attribution.config"], attributes["attribution.reason"]) == ("traced", "not_configured")
