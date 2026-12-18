# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Discover managed tasks and read their retained SkyPilot events."""

from collections import defaultdict
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from attribution_blueprint.types import assert_aware

_PAGE_SIZE = 500
# Queue end_at and the recorded terminal transition use different clocks.
_QUEUE_OVERLAP = timedelta(minutes=5)


def utc_time(value: object) -> datetime:
    """Normalize SkyPilot epoch seconds or an explicitly zoned timestamp."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return datetime.fromtimestamp(value, UTC)
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    if not isinstance(value, datetime):
        raise ValueError("Invalid SkyPilot timestamp")
    return assert_aware(value, "SkyPilot timestamp").astimezone(UTC)


def numeric_id(value: object) -> int:
    """Reject missing or ambiguous identifiers instead of assuming task zero."""
    if not str(value).isascii() or not str(value).isdigit():
        raise ValueError("Expected a nonnegative SkyPilot identifier")
    return int(str(value))


def _request(path: str, body: dict | None) -> object:
    # Keep the SDK optional for other schedulers. It handles authentication
    # and resolves the request ID returned by the asynchronous SkyPilot API.
    import sky
    from sky.server import common

    response = common.make_authenticated_request(
        "GET" if body is None else "POST", path, json=body, timeout=(10, 90), allow_redirects=False
    )
    if not 200 <= response.status_code < 300:
        raise RuntimeError(f"SkyPilot {path} returned HTTP {response.status_code}")
    return sky.get(common.get_request_id(response))


def _queue_rows(request: Callable, filters: dict) -> Iterator[Mapping]:
    """Page by distinct job count. Each job may have several task rows."""
    seen: set[int] = set()
    page = 1
    total = None
    while True:
        rows, count, *_ = request("/jobs/queue/v2", dict(filters, page=page, limit=_PAGE_SIZE))
        if total is not None and count != total:
            raise RuntimeError("SkyPilot queue changed during pagination")
        total = count
        jobs = {numeric_id(row["job_id"]) for row in rows}
        if seen.intersection(jobs) or len(seen) + len(jobs) > total:
            raise RuntimeError("Inconsistent SkyPilot queue page")
        seen.update(jobs)
        yield from rows
        if len(seen) == total:
            return
        if not jobs:
            raise RuntimeError("Incomplete SkyPilot queue")
        page += 1


@dataclass(frozen=True)
class JobHistory:
    """Retained events for the in-scope tasks of one managed job."""

    job_id: int
    task_ids: frozenset[int]
    events: tuple[Mapping, ...]

    @property
    def missing_tasks(self) -> frozenset[int]:
        """Identify tasks for which the server returned no events."""
        return self.task_ids.difference(numeric_id(row["task_id"]) for row in self.events)


class SkyPilotClient:
    """Read one workspace and Kubernetes context using the configured SkyPilot SDK.

    For example, use client.histories(ids=["42"]) to read a specific job.
    """

    def __init__(self, *, workspace: str, region: str, request: Callable = _request) -> None:
        """Configure the scope without making API calls."""
        if not workspace.strip() or not region.strip():
            raise ValueError("SkyPilot workspace and region are required")
        self.workspace = workspace
        self.region = region
        self._request = request

    def histories(
        self, *, ids: list[str] | None = None, window: tuple[datetime, datetime] | None = None
    ) -> Iterator[JobHistory]:
        """Select jobs by ID or candidate time window and return their full histories.

        Window discovery includes earlier submissions and allows five minutes
        of skew in queue end times. Callers filter the actual event timestamps.
        """
        if (ids is None) == (window is None):
            raise ValueError("Specify either SkyPilot job IDs or a time window")
        if ids is not None and not ids:
            return
        if window is not None:
            start, end = window
            if assert_aware(start, "start") >= assert_aware(end, "end"):
                raise ValueError("SkyPilot discovery requires start before end")
        selected = {numeric_id(job) for job in ids} if ids is not None else None
        for job, tasks in self._tasks(selected, window).items():
            events = self._request("/jobs/events", {"job_id": job, "limit": None})
            scoped = tuple(row for row in events if row["task_id"] is not None and numeric_id(row["task_id"]) in tasks)
            yield JobHistory(job, frozenset(tasks), scoped)

    def _tasks(self, ids: set[int] | None, window: tuple[datetime, datetime] | None) -> dict[int, set[int]]:
        workspaces = self._request("/workspaces", None)
        matches = {key for key, info in workspaces.items() if (info or {}).get("name", key) == self.workspace}
        if len(matches) != 1:
            raise ValueError("SkyPilot workspace name did not resolve uniquely")
        filters = dict(
            refresh=False,
            all_users=True,
            skip_finished=False,
            fields=["job_id", "task_id", "region", "workspace", "end_at"],
            sort_by="job_id",
            sort_order="asc",
            infra_match=f"k8s/{self.region}",
            workspace_match=self.workspace,
        )
        if ids is not None:
            filters["job_ids"] = sorted(ids)
        if window is not None:
            # A lower submission bound would drop long-running jobs and retries.
            filters["submitted_before"] = window[1].timestamp()
        tasks = defaultdict(set)
        for row in _queue_rows(self._request, filters):
            job = numeric_id(row["job_id"])
            if ids is not None and job not in ids:
                continue
            if row["workspace"] not in matches or row["region"] != self.region:
                continue
            ended = row.get("end_at")
            if window and ended not in (None, 0, -1) and utc_time(ended) < window[0] - _QUEUE_OVERLAP:
                continue
            tasks[job].add(numeric_id(row["task_id"]))
        return dict(tasks)
