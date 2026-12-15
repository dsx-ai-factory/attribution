# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Fixtures shared by the Blueprint test modules."""

from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager

import pytest
from loguru import logger
from opentelemetry import metrics
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader


@pytest.fixture(scope="session", autouse=True)
def _shell_settings_overridden() -> Iterator[None]:
    """Set no_proxy=* and remove OTEL_SDK_DISABLED for the session.

    no_proxy=* stops proxy variables and system proxy settings from sending
    requests for the loopback servers that tests start to a proxy, and
    OTEL_SDK_DISABLED=true makes each SDK meter provider hand out meters that
    record nothing.
    """
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("no_proxy", "*")
        patch.delenv("OTEL_SDK_DISABLED", raising=False)
        yield


@pytest.fixture
def captured_logs() -> Callable[[str], AbstractContextManager[list[str]]]:
    """Return a function that takes a level and returns a log-collecting context manager.

    The context manager yields a list of the text of each log message at that
    level or above. loguru reads `logger.add` defaults from LOGURU_* variables
    on import, so the sink sets each option that changes what it collects.
    """

    @contextmanager
    def capture(level: str) -> Iterator[list[str]]:
        messages: list[str] = []
        sink = logger.add(
            messages.append,
            level=level,
            format="{message}",
            filter=None,
            colorize=False,
            serialize=False,
            backtrace=False,
            diagnose=False,
            enqueue=False,
            catch=False,
        )
        try:
            yield messages
        finally:
            logger.remove(sink)

    return capture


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
def metric_points(reader):
    """Return ``points(name, **labels)``: the data points of metric ``name`` whose attributes include ``labels``.

    The points are read from the session reader, which keeps the measurements of every test.
    """

    def points(name: str, **labels: str) -> list:
        data = reader.get_metrics_data()
        if data is None:
            return []
        return [
            point
            for resource in data.resource_metrics
            for scope in resource.scope_metrics
            for metric in scope.metrics
            if metric.name == name
            for point in metric.data.data_points
            if labels.items() <= point.attributes.items()
        ]

    return points
