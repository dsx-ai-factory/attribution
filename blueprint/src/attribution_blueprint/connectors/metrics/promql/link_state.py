# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Detect link-state counter changes at their original scrape times."""

from collections.abc import Iterable, Iterator
from itertools import pairwise
from math import isfinite
from typing import NamedTuple

from attribution_blueprint.connectors.metrics.promql.raw_samples import ProcessedSample, RawSampleTemplate, RawSeries

# Match the service's at_end_of_job() predicate for link-state metrics.
_END_OF_JOB_SECONDS = 780
_STEP_LOOKBACK_SECONDS = 600
CARRIER_DOWN_METRIC = "node_network_carrier_down_changes_total"
INFINIBAND_LINK_DOWN_METRIC = "node_infiniband_link_downed_total"


def link_state_template(selector: str) -> RawSampleTemplate:
    """Fetch enough history to check the earliest eligible scrape and its predecessor."""
    # Cover the exclusive lower bound when the query end rounds up to a whole second.
    return RawSampleTemplate(f"{selector}[{_END_OF_JOB_SECONDS + _STEP_LOOKBACK_SECONDS + 1}s]", link_state_changes)


class _Point(NamedTuple):
    time_s: float
    value: float


def _points(series: RawSeries, end_s: float) -> list[_Point]:
    """Parse actual scrape samples; ignore stale markers and unusable values."""
    points = {}
    for timestamp, raw_value in series.get("values", []) or []:
        try:
            time_s = float(timestamp)
            value = float(raw_value)
        except (TypeError, ValueError, OverflowError):
            continue
        if isfinite(time_s) and time_s <= end_s and isfinite(value):
            points[time_s] = value
    return [_Point(time_s, value) for time_s, value in sorted(points.items())]


def link_state_changes(
    series: Iterable[RawSeries],
    *,
    start_s: float,
    end_s: float,
    node_label: str,
    cluster_label: str,
) -> Iterator[ProcessedSample]:
    """Yield labels, scrape timestamp in Unix seconds, and counter change for each match."""
    del cluster_label
    earliest_s = end_s - _END_OF_JOB_SECONDS
    for item in series:
        labels = item.get("metric", {}) or {}
        if not labels.get(node_label):
            continue
        for before, after in pairwise(_points(item, end_s)):
            if before.time_s < start_s or after.time_s < earliest_s:
                continue
            # Skip flat samples and counter resets (for example, after a reboot or driver reload).
            if after.value <= before.value or after.time_s - before.time_s > _STEP_LOOKBACK_SECONDS:
                continue
            yield ProcessedSample(labels, after.time_s, after.value - before.value)
