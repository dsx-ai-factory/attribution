# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import atexit
import os
import sys
import threading
from typing import Optional

from loguru import logger
from opentelemetry.sdk._logs import LoggerProvider, LoggingHandler
from opentelemetry.sdk._logs.export import BatchLogRecordProcessor, LogRecordExporter
from opentelemetry.sdk.resources import Resource

_SERVICE_NAME = "attribution-service"
_SHUTDOWN_TIMEOUT_SECONDS = 5.0
_provider: Optional[LoggerProvider] = None  # global, per-process singleton


def setup_logging() -> Optional[LoggerProvider]:
    """Configure all loguru sinks from scratch: stdout always, OTLP when configured.

    Clears every sink and re-adds them all here.

    Returns
        The OTLP provider (so the caller can flush/shutdown it) or None for stdout-only.
    """
    level, rejected = _resolve_log_level()
    logger.remove()
    logger.add(
        sys.stdout,
        level=level,
        format="{time:HH:mm:ss} | {level} | {module}:{function}:{line} | {message}",
    )

    provider = _get_or_create_provider()
    if provider is not None:
        logger.add(LoggingHandler(logger_provider=provider), level=level, format="{message}")

    if rejected is not None:
        logger.warning(f"LOG_LEVEL={rejected!r} is not a valid log level; using {level}.")
    return provider


def shutdown_logging(provider: LoggerProvider) -> None:
    """Flush and shut down the OTLP provider, waiting at most _SHUTDOWN_TIMEOUT_SECONDS.

    The SDK's batch processor can ignore the flush timeout, and its shutdown waits for an
    export in progress, so a collector that never answers would hold up the service's
    shutdown. Both run in a daemon thread; records not exported when the wait ends are lost.
    """

    def flush_and_shutdown() -> None:
        try:
            provider.force_flush()
        finally:
            provider.shutdown()

    closer = threading.Thread(target=flush_and_shutdown, name="OtlpLogShutdown", daemon=True)
    closer.start()
    closer.join(_SHUTDOWN_TIMEOUT_SECONDS)
    if closer.is_alive():
        # The SDK exit handler would wait again, without this bound, for the export left running.
        atexit.unregister(provider.shutdown)
        logger.warning(
            f"OTLP log export did not finish within {_SHUTDOWN_TIMEOUT_SECONDS:g}s of shutdown; "
            "log records not yet exported are lost."
        )


def _resolve_log_level() -> tuple[str, Optional[str]]:
    """Resolve the LOG_LEVEL env var to a loguru level name.

    Returns
        The level name (INFO when loguru rejects the value), and the rejected value or None.
    """
    level = os.environ.get("LOG_LEVEL", "INFO").strip().upper()
    try:
        return logger.level(level).name, None
    except ValueError:
        return "INFO", level


def _build_exporter(endpoint: str, token: Optional[str]) -> LogRecordExporter:
    """Build an OTLP gRPC LogRecordExporter.

    token is optional: when present, it adds a Bearer header.
    """
    from opentelemetry.exporter.otlp.proto.grpc._log_exporter import OTLPLogExporter

    headers = (("authorization", f"Bearer {token}"),) if token is not None else None
    return OTLPLogExporter(endpoint=endpoint, headers=headers)


def _get_or_create_provider() -> Optional[LoggerProvider]:
    """Return the process-wide OTLP LoggerProvider or None if unconfigured.

    Gated on OTEL_EXPORTER_OTLP_ENDPOINT (None when unset -> stdout-only).
    OTEL_EXPORTER_OTLP_TOKEN is optional: when present, it adds a Bearer header.
    """
    global _provider
    if _provider is not None:
        return _provider

    endpoint = os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT")
    if endpoint is None:
        return None

    protocol = os.getenv("OTEL_EXPORTER_OTLP_PROTOCOL")
    if protocol is not None and protocol.strip().lower() != "grpc":
        logger.warning(
            f"OTEL_EXPORTER_OTLP_PROTOCOL={protocol!r} is set but this service exports OTLP over gRPC only; ignoring it."
        )

    exporter = _build_exporter(endpoint, os.getenv("OTEL_EXPORTER_OTLP_TOKEN"))
    provider = LoggerProvider(resource=Resource.create({"service.name": _SERVICE_NAME}))
    provider.add_log_record_processor(BatchLogRecordProcessor(exporter))
    _provider = provider
    return provider
