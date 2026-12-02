# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Fixtures shared by the Blueprint test modules."""

import pytest
from loguru import logger
from opentelemetry import metrics
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader


@pytest.fixture(scope="session")
def reader():
    """Set the process meter provider once for every module that reads metrics.

    OpenTelemetry accepts only the first provider in a process, so modules
    that check measurements must share this reader.

    Returns:
        The reader used by this test session.
    """
    reader = InMemoryMetricReader()
    metrics.set_meter_provider(MeterProvider(metric_readers=[reader]))
    return reader


@pytest.fixture(autouse=True)
def no_metrics_export(monkeypatch):
    """Keep a developer's metrics settings from starting an export when a test runs the CLI in this process."""
    monkeypatch.delenv("ATTRIBUTION_METRICS_ADDR", raising=False)
    monkeypatch.delenv("ATTRIBUTION_METRICS_OTLP_ENDPOINT", raising=False)


@pytest.fixture
def log_messages():
    """Messages logged at INFO or above during the test.

    The sink sets its own level, format, filter, colors, serialization, queueing and traceback options.
    """
    messages: list[str] = []
    sink = logger.add(
        lambda message: messages.append(message.record["message"]),
        level="INFO",
        format="{message}",
        filter=None,
        colorize=False,
        serialize=False,
        backtrace=False,
        diagnose=False,
        enqueue=False,
        catch=True,
    )
    yield messages
    logger.remove(sink)
