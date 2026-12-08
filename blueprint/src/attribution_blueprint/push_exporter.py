# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Push metrics over OTLP/HTTP and report the pushes that fail.

Only the metrics push imports this module, because it needs the ``metrics`` extra.
"""

from dataclasses import replace
from typing import NamedTuple

from loguru import logger
from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
from opentelemetry.metrics import Meter
from opentelemetry.sdk.metrics.export import AggregationTemporality, Metric, MetricExportResult, MetricsData

_FAILURES = "attribution.metrics.push.failures"


class _UnsentFailures(NamedTuple):
    """The delta failure count that a failed batch carried, and the start time of its point."""

    count: int
    start_time_unix_nano: int


_NOTHING_UNSENT = _UnsentFailures(count=0, start_time_unix_nano=0)


class PushExporter(OTLPMetricExporter):
    """An OTLP/HTTP metrics exporter that counts each failed push and keeps the result of the latest one.

    Other readers, such as the scrape endpoint, read the same counter, so it gets 1 per failed push. With deltas, a
    failed batch also loses the failure count it carried; the exporter adds that count to the next batch instead.
    """

    def __init__(
        self, meter: Meter, *, endpoint: str, preferred_temporality: dict[type, AggregationTemporality] | None
    ) -> None:
        """Create the exporter and its failure counter.

        Args:
            meter: The meter that gets the ``attribution.metrics.push.failures`` counter.
            endpoint: The receiver's metrics URL.
            preferred_temporality: The temporality of each instrument type, or None for the exporter's default.
        """
        super().__init__(endpoint=endpoint, preferred_temporality=preferred_temporality)
        self._failures = meter.create_counter(_FAILURES, unit="{push}", description="OTLP metrics pushes that failed.")
        self._last_result: MetricExportResult | None = MetricExportResult.SUCCESS  # None while a push runs
        self._unsent_failures = _NOTHING_UNSENT  # the delta failure count of the latest batch, when that batch failed

    def export(
        self, metrics_data: MetricsData, timeout_millis: float | None = 10_000, **kwargs: object
    ) -> MetricExportResult:
        """Push one batch with the failure count that the batch before lost, and count it as failed unless it succeeds.

        Args:
            metrics_data: The batch to push.
            timeout_millis: Passed to ``OTLPMetricExporter.export``.
            **kwargs: Passed to ``OTLPMetricExporter.export``.

        Returns:
            The result of ``OTLPMetricExporter.export``.
        """
        metrics_data = _with_failures_added(metrics_data, self._unsent_failures)
        self._last_result = None
        result = MetricExportResult.FAILURE
        try:
            result = super().export(metrics_data, timeout_millis=timeout_millis, **kwargs)
        finally:  # an older exporter, such as version 1.30, raises on a connection error instead of returning FAILURE
            if result is MetricExportResult.SUCCESS:
                self._unsent_failures = _NOTHING_UNSENT
            else:
                self._failures.add(1)
                self._unsent_failures = _delta_failures(metrics_data)
            self._last_result = result
        return result

    def warn_unless_last_push_succeeded(self) -> None:
        """Log a warning when the latest push failed or has not finished: no later push can count it.

        Call this at exit, after the meter provider has shut down. A push still running in the reader's thread, which
        the shutdown stopped waiting for, counts as not finished.
        """
        last = self._last_result
        if last is None:
            logger.warning("the last metrics push did not finish before exit, so the receiver may lack its values")
        elif last is not MetricExportResult.SUCCESS:
            logger.warning("the last metrics push failed, so the receiver may lack its values")


def _is_delta_failures(metric: Metric) -> bool:
    """Return whether ``metric`` is the failure count pushed as a delta; a cumulative count is pushed again in full."""
    return metric.name == _FAILURES and metric.data.aggregation_temporality is AggregationTemporality.DELTA


def _delta_failures(metrics_data: MetricsData) -> _UnsentFailures:
    """Return the failed pushes that a batch carries as deltas, and the start time of their point."""
    points = [
        point
        for resource_metrics in metrics_data.resource_metrics
        for scope_metrics in resource_metrics.scope_metrics
        for metric in scope_metrics.metrics
        if _is_delta_failures(metric)
        for point in metric.data.data_points
    ]
    return _UnsentFailures(
        count=sum(point.value for point in points),
        start_time_unix_nano=min((point.start_time_unix_nano for point in points), default=0),
    )


def _with_failures_added(metrics_data: MetricsData, unsent: _UnsentFailures) -> MetricsData:
    """Return the batch with the ``unsent`` failures added to its delta failure count, from the start time they carry.

    A nonzero ``unsent.count`` comes from a failed push, which also added 1 to the counter, so the batch has that point.
    """
    if unsent.count == 0:
        return metrics_data
    resource_metrics = [
        replace(
            resource,
            scope_metrics=[
                replace(scope, metrics=[_metric_with_failures_added(metric, unsent) for metric in scope.metrics])
                for scope in resource.scope_metrics
            ],
        )
        for resource in metrics_data.resource_metrics
    ]
    return replace(metrics_data, resource_metrics=resource_metrics)


def _metric_with_failures_added(metric: Metric, unsent: _UnsentFailures) -> Metric:
    """Return ``metric`` with the ``unsent`` failures added when it is the delta failure count, which has one point."""
    if not _is_delta_failures(metric):
        return metric
    points = [
        replace(point, value=point.value + unsent.count, start_time_unix_nano=unsent.start_time_unix_nano)
        for point in metric.data.data_points
    ]
    return replace(metric, data=replace(metric.data, data_points=points))
