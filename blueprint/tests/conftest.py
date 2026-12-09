# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Fixtures shared by the Blueprint test modules."""

import pytest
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
