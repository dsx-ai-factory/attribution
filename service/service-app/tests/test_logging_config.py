# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import subprocess
import sys
import threading
from unittest.mock import MagicMock

import pytest
from loguru import logger
from opentelemetry.sdk._logs.export import InMemoryLogRecordExporter  # NOT InMemoryLogExporter (deprecated)

import app.logging_config as logcfg

otlp_endpoint_key = "OTEL_EXPORTER_OTLP_ENDPOINT"
otlp_token_key = "OTEL_EXPORTER_OTLP_TOKEN"
otlp_protocol_key = "OTEL_EXPORTER_OTLP_PROTOCOL"
otlp_endpoint_value = "http://localhost:4317"
otlp_token_value = "dummy"
# Outlasts the shutdown wait, and is bounded so that a regression fails instead of hanging.
blocked_export_seconds = 10


class BlockingExporter:
    """Log exporter that blocks like a collector that never answers, until the test releases it."""

    def __init__(self) -> None:
        self.released = threading.Event()

    def export(self, batch) -> None:
        """Block until released or blocked_export_seconds pass."""
        self.released.wait(blocked_export_seconds)

    def shutdown(self) -> None:
        """Hold nothing to close."""


@pytest.fixture(autouse=True)
def loguru_isolation():
    before = set(logger._core.handlers)
    logcfg._provider = None  # clear the module singleton so each test gets a fresh setup
    yield
    for hid in set(logger._core.handlers) - before:
        logger.remove(hid)
    logcfg._provider = None


def test_loguru_message_reaches_exporter_with_service_name(monkeypatch):
    monkeypatch.setenv(otlp_endpoint_key, otlp_endpoint_value)
    monkeypatch.setenv(otlp_token_key, otlp_token_value)
    mem = InMemoryLogRecordExporter()
    monkeypatch.setattr(logcfg, "_build_exporter", lambda endpoint, token: mem)
    provider = logcfg.setup_logging()
    assert provider is not None

    msg = "otlp smoke test"
    logger.info(msg)
    provider.force_flush()
    recs = mem.get_finished_logs()

    assert any(str(r.log_record.body) == msg for r in recs)


def test_noop_when_endpoint_unset(monkeypatch):
    monkeypatch.delenv(otlp_endpoint_key, raising=False)

    assert logcfg._get_or_create_provider() is None


def test_exports_without_token_when_only_endpoint_set(monkeypatch):
    monkeypatch.setenv(otlp_endpoint_key, otlp_endpoint_value)
    monkeypatch.delenv(otlp_token_key, raising=False)
    seen = {}

    def fake_build(endpoint, token):
        seen["endpoint"], seen["token"] = endpoint, token
        return InMemoryLogRecordExporter()

    monkeypatch.setattr(logcfg, "_build_exporter", fake_build)

    assert logcfg._get_or_create_provider() is not None
    assert seen["token"] is None


def _collect_warnings(monkeypatch):
    monkeypatch.setenv(otlp_endpoint_key, otlp_endpoint_value)
    monkeypatch.setenv(otlp_token_key, otlp_token_value)
    monkeypatch.setattr(logcfg, "_build_exporter", lambda endpoint, token: InMemoryLogRecordExporter())
    warnings = []
    logger.add(warnings.append, level="WARNING", format="{message}")
    logcfg._get_or_create_provider()  # factory emits the protocol warning; no sink teardown to clobber our capture
    return warnings


def test_warns_when_protocol_not_grpc(monkeypatch):
    monkeypatch.setenv(otlp_protocol_key, "http/protobuf")
    assert any("gRPC only" in str(w) for w in _collect_warnings(monkeypatch))


def test_no_warn_when_protocol_unset(monkeypatch):
    monkeypatch.delenv(otlp_protocol_key, raising=False)
    assert not _collect_warnings(monkeypatch)


@pytest.mark.parametrize("protocol", ["grpc", "GRPC"])
def test_no_warn_when_protocol_grpc(monkeypatch, protocol):
    monkeypatch.setenv(otlp_protocol_key, protocol)
    assert not _collect_warnings(monkeypatch)


def test_invalid_log_level_warns_on_configured_sink(monkeypatch, capsys):
    monkeypatch.setenv("LOG_LEVEL", "nonsense")
    monkeypatch.delenv(otlp_endpoint_key, raising=False)

    logcfg.setup_logging()

    out = capsys.readouterr().out
    assert "WARNING" in out and "LOG_LEVEL='NONSENSE'" in out and "using INFO" in out


def _queue_record_and_capture_warnings(monkeypatch, exporter):
    """Set up OTLP logging through ``exporter``, queue one record, and return the provider and later warnings."""
    monkeypatch.setenv("LOG_LEVEL", "INFO")
    monkeypatch.setenv(otlp_endpoint_key, otlp_endpoint_value)
    monkeypatch.delenv("OTEL_SDK_DISABLED", raising=False)
    monkeypatch.setattr(logcfg, "_build_exporter", lambda endpoint, token: exporter)
    provider = logcfg.setup_logging()
    logger.info("queued before shutdown")
    logger.complete()  # with LOGURU_ENQUEUE set, wait until the record reaches the provider
    warnings = []
    logger.add(lambda message: warnings.append(message.record["message"]), level="WARNING", enqueue=False)
    return provider, warnings


def test_shutdown_logging_warns_when_export_does_not_finish_in_time(monkeypatch):
    monkeypatch.setattr(logcfg, "_SHUTDOWN_TIMEOUT_SECONDS", 0.1)
    exporter = BlockingExporter()
    provider, warnings = _queue_record_and_capture_warnings(monkeypatch, exporter)

    try:
        logcfg.shutdown_logging(provider)
    finally:
        exporter.released.set()

    assert warnings == [
        "OTLP log export did not finish within 0.1s of shutdown; log records not yet exported are lost."
    ]


def test_shutdown_logging_exports_queued_records_without_a_warning_when_export_finishes_in_time(monkeypatch):
    mem = InMemoryLogRecordExporter()
    provider, warnings = _queue_record_and_capture_warnings(monkeypatch, mem)

    logcfg.shutdown_logging(provider)

    assert len(mem.get_finished_logs()) == 1
    assert warnings == []


def test_process_exits_without_waiting_for_an_export_that_does_not_finish(monkeypatch):
    monkeypatch.setenv("LOG_LEVEL", "INFO")
    monkeypatch.setenv(otlp_endpoint_key, otlp_endpoint_value)
    monkeypatch.delenv("OTEL_SDK_DISABLED", raising=False)
    code = """
import threading

from loguru import logger

import app.logging_config as logcfg


class BlockingExporter:
    def export(self, batch):
        threading.Event().wait()

    def shutdown(self):
        pass


logcfg._build_exporter = lambda endpoint, token: BlockingExporter()
logcfg._SHUTDOWN_TIMEOUT_SECONDS = 0.1
provider = logcfg.setup_logging()
logger.info("queued before shutdown")
logger.complete()
logcfg.shutdown_logging(provider)
"""

    # The SDK's own exit handler would wait 30 seconds or more for the blocked export.
    subprocess.run([sys.executable, "-c", code], check=True, timeout=20)


def test_shutdown_logging_still_shuts_down_and_hands_a_flush_error_to_the_thread_exception_hook(monkeypatch):
    provider = MagicMock()
    provider.force_flush.side_effect = RuntimeError("flush failed")
    hooked = []
    monkeypatch.setattr(threading, "excepthook", hooked.append)

    logcfg.shutdown_logging(provider)

    provider.shutdown.assert_called_once_with()
    assert [str(args.exc_value) for args in hooked] == ["flush failed"]
