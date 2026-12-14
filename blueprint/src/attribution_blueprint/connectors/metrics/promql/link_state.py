# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Detect link-state counter changes at their original scrape times."""

from bisect import bisect_right
from collections import defaultdict
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from functools import partial
from itertools import pairwise
from math import isfinite
from typing import NamedTuple

from attribution_blueprint.connectors.metrics.promql.raw_samples import ProcessedSample, RawSampleTemplate, RawSeries

# Match the service's at_end_of_job() predicate for link-state metrics.
_END_OF_JOB_SECONDS = 780
_STEP_LOOKBACK_SECONDS = 600
_PRESENCE_SECONDS = 1200
CARRIER_DOWN_METRIC = "node_network_carrier_down_changes_total"
INFINIBAND_LINK_DOWN_METRIC = "node_infiniband_link_downed_total"

_REQUIRE_SCRAPE_COVERAGE = {
    INFINIBAND_LINK_DOWN_METRIC: False,
    # A VF handed to a pod or VM can miss host scrapes and change carrier without a physical fault.
    CARRIER_DOWN_METRIC: True,
}


def link_state_template(selector: str, *, metric: str) -> RawSampleTemplate:
    """Fetch enough history to check the earliest eligible scrape and its predecessor."""
    history = _PRESENCE_SECONDS if _REQUIRE_SCRAPE_COVERAGE[metric] else _STEP_LOOKBACK_SECONDS
    # Cover the exclusive lower bound when the query end rounds up to a whole second.
    query = f"{selector}[{_END_OF_JOB_SECONDS + history + 1}s]"
    return RawSampleTemplate(query, partial(link_state_changes, metric=metric))


class _Point(NamedTuple):
    time_s: float
    value: float


class _Target(NamedTuple):
    cluster: str
    node: str
    job: str
    instance: str


@dataclass(frozen=True)
class _Counter:
    labels: dict[str, str]
    points: list[_Point]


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


def _sample_count(times: Sequence[float], end_s: float) -> int:
    return bisect_right(times, end_s) - bisect_right(times, end_s - _PRESENCE_SECONDS)


def _has_scrape_coverage(
    device_times: Sequence[float], target_device_times: Iterable[Sequence[float]], *, change_s: float
) -> bool:
    """Check that the device matches the highest sample count on its target before the change."""
    max_count = max(_sample_count(times, change_s) for times in target_device_times)
    return _sample_count(device_times, change_s) == max_count


def _changes(counter: _Counter, *, start_s: float, earliest_s: float) -> Iterator[_Point]:
    for before, after in pairwise(counter.points):
        if before.time_s < start_s or after.time_s < earliest_s:
            continue
        if before.value == after.value or after.time_s - before.time_s > _STEP_LOOKBACK_SECONDS:
            continue
        yield _Point(after.time_s, abs(after.value - before.value))


def link_state_changes(
    series: Iterable[RawSeries],
    *,
    start_s: float,
    end_s: float,
    node_label: str,
    cluster_label: str,
    metric: str,
) -> Iterator[ProcessedSample]:
    """Yield labels, scrape timestamp in Unix seconds, and counter change for each match."""
    require_scrape_coverage = _REQUIRE_SCRAPE_COVERAGE[metric]
    earliest_s = end_s - _END_OF_JOB_SECONDS
    targets: dict[_Target, list[_Counter]] = defaultdict(list)
    for item in series:
        labels = item.get("metric", {}) or {}
        node = labels.get(node_label)
        device = labels.get("device")
        if not node or not device or not (points := _points(item, end_s)):
            continue
        target = _Target(labels.get(cluster_label, ""), node, labels.get("job", ""), labels.get("instance", ""))
        targets[target].append(_Counter(labels, points))

    for counters in targets.values():
        # Keep each label set separate: gaps or overlaps do not prove two streams are the same counter.
        scrape_times = (
            [[point.time_s for point in counter.points] for counter in counters] if require_scrape_coverage else []
        )
        for index, counter in enumerate(counters):
            for time_s, delta in _changes(counter, start_s=start_s, earliest_s=earliest_s):
                if require_scrape_coverage and not _has_scrape_coverage(
                    scrape_times[index], scrape_times, change_s=time_s
                ):
                    continue
                yield ProcessedSample(counter.labels, time_s, delta)
