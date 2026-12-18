# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Discover managed tasks and read their retained SkyPilot events."""

from collections import defaultdict
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import cast

from attribution_blueprint.exceptions import BlueprintComponentError

_PAGE_SIZE = 500
_REQUEST_TIMEOUT = (10, 90)  # Connect and read timeouts in seconds.
_PARENT_LINK_API_VERSION = 61
_UNFINISHED_END_TIMES = (None, 0, -1)
# Queue end_at and the recorded terminal transition use different clocks.
_QUEUE_OVERLAP = timedelta(minutes=5)

Row = Mapping[str, object]
Request = Callable[[str, dict[str, object] | None], object]
_QueuePage = tuple[Sequence[Row], int, *tuple[object, ...]]
_Workspaces = Mapping[str, Row | None]


class SkyPilotError(BlueprintComponentError):
    """Report invalid SkyPilot discovery inputs or responses."""


class SkyPilotQueueError(SkyPilotError):
    """Report a queue that cannot be paged consistently."""


def utc_time(value: object) -> datetime:
    """Normalize SkyPilot epoch seconds or an explicitly zoned timestamp."""
    try:
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return datetime.fromtimestamp(value, UTC)
        if isinstance(value, str):
            value = datetime.fromisoformat(value)
        if isinstance(value, datetime) and value.utcoffset() is not None:
            return value.astimezone(UTC)
    except (ValueError, OverflowError, OSError) as exc:
        raise SkyPilotError("Invalid SkyPilot timestamp") from exc
    raise SkyPilotError("Expected epoch seconds or a timezone-aware SkyPilot timestamp")


def utc_window(window: tuple[datetime, datetime]) -> tuple[datetime, datetime]:
    """Compare instants and apply queue overlap in UTC across local clock changes."""
    if len(window) != 2 or not all(isinstance(t, datetime) for t in window):
        raise SkyPilotError("Expected two SkyPilot discovery timestamps")
    start, end = map(utc_time, window)
    if start >= end:
        raise SkyPilotError("SkyPilot discovery requires start before end")
    return start, end


def numeric_id(value: object) -> int:
    """Reject missing or ambiguous identifiers instead of assuming task zero."""
    if type(value) is int and value >= 0:
        return value
    if isinstance(value, str) and value.isascii() and value.isdigit():
        return int(value)
    raise SkyPilotError("Expected a nonnegative SkyPilot identifier")


def _request(path: str, body: dict[str, object] | None) -> object:
    # The workspace lookup establishes the server API version before paging.
    import sky
    from sky.server import common, versions

    if path == "/jobs/queue/v2" and body is not None:
        version = versions.get_remote_api_version()
        if version is not None and version < _PARENT_LINK_API_VERSION:
            # Servers predating job trees can reject unknown queue columns.
            fields = cast(list[str], body["fields"])
            body = {**body, "fields": [key for key in fields if key != "root_job_id"]}

    response = common.make_authenticated_request(
        "GET" if body is None else "POST", path, json=body, timeout=_REQUEST_TIMEOUT, allow_redirects=False
    )
    if not 200 <= response.status_code < 300:
        raise SkyPilotError(f"SkyPilot {path} returned HTTP {response.status_code}")
    return sky.get(common.get_request_id(response))


def _tree_id(row: Row) -> int:
    root = row.get("root_job_id")
    return numeric_id(row["job_id"] if root is None else root)


def _queue_rows(request: Request, filters: Mapping[str, object]) -> Iterator[Row]:
    """Count distinct trees for pagination and yield every matching member's task rows."""
    seen: set[int] = set()
    page = 1
    total = None
    while True:
        rows, count, *_ = cast(_QueuePage, request("/jobs/queue/v2", dict(filters, page=page, limit=_PAGE_SIZE)))
        if total is not None and count != total:
            raise SkyPilotQueueError("SkyPilot queue changed during pagination")
        total = count
        trees = {_tree_id(row) for row in rows}
        if seen.intersection(trees) or len(seen) + len(trees) > total:
            raise SkyPilotQueueError("Inconsistent SkyPilot queue page")
        seen.update(trees)
        yield from rows
        if len(seen) == total:
            return
        if not trees:
            raise SkyPilotQueueError("Incomplete SkyPilot queue")
        page += 1


@dataclass(frozen=True)
class JobHistory:
    """Retain job-wide events and events for the selected tasks of a managed job."""

    job_id: int
    task_ids: frozenset[int]
    events: tuple[Row, ...]

    def __post_init__(self) -> None:
        """Require normalized identifiers even for directly constructed histories."""
        if any(type(i) is not int or i < 0 for i in (self.job_id, *self.task_ids)):
            raise SkyPilotError("Expected nonnegative integer job and task IDs")

    @property
    def missing_tasks(self) -> frozenset[int]:
        """Identify tasks with no task-specific evidence, even when the job ended."""
        return self.task_ids.difference(numeric_id(row["task_id"]) for row in self.events if row["task_id"] is not None)


class SkyPilotClient:
    """Read one workspace and Kubernetes context using the configured SkyPilot SDK.

    For example, use client.histories(ids=["42"]) to read a specific job.
    """

    def __init__(self, *, workspace: str, region: str, request: Request = _request) -> None:
        """Configure the scope without making API calls."""
        if not workspace.strip() or not region.strip():
            raise SkyPilotError("SkyPilot workspace and region are required")
        self.workspace = workspace
        self.region = region
        self._request = request

    def histories(
        self, *, ids: Sequence[str] | None = None, window: tuple[datetime, datetime] | None = None
    ) -> Iterator[JobHistory]:
        """Select jobs by ID or candidate time window and return their full histories.

        Window discovery includes earlier submissions and allows five minutes
        of skew in queue end times. Callers filter the actual event timestamps.
        """
        if (ids is None) == (window is None) or isinstance(ids, (str, bytes)):
            raise SkyPilotError("Specify either a sequence of SkyPilot job IDs or a time window")
        if ids is not None and not ids:
            return
        if window is not None:
            window = utc_window(window)
        selected = {numeric_id(job) for job in ids} if ids is not None else None
        for job, tasks in self._tasks(selected, window).items():
            events = cast(Sequence[Row], self._request("/jobs/events", {"job_id": job, "limit": None}))
            # Cancellation and controller failure can be recorded only at job level.
            scoped = tuple(row for row in events if row["task_id"] is None or numeric_id(row["task_id"]) in tasks)
            yield JobHistory(job, frozenset(tasks), scoped)

    def _tasks(self, ids: set[int] | None, window: tuple[datetime, datetime] | None) -> dict[int, set[int]]:
        workspaces = cast(_Workspaces, self._request("/workspaces", None))
        matches = {key for key, info in workspaces.items() if (info or {}).get("name", key) == self.workspace}
        if len(matches) != 1:
            raise SkyPilotError("SkyPilot workspace name did not resolve uniquely")
        filters: dict[str, object] = dict(
            refresh=False,
            all_users=True,
            skip_finished=False,
            fields=["job_id", "root_job_id", "task_id", "cloud", "region", "workspace", "end_at"],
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
        tasks: defaultdict[int, set[int]] = defaultdict(set)
        for row in _queue_rows(self._request, filters):
            job = numeric_id(row["job_id"])
            if ids is not None and job not in ids:
                continue
            # Older servers silently ignore infra_match. Regions can match across clouds.
            if (
                str(row.get("cloud")).lower() != "kubernetes"
                or row["region"] != self.region
                or row["workspace"] not in matches
            ):
                continue
            ended = row.get("end_at")
            if window and ended not in _UNFINISHED_END_TIMES and utc_time(ended) < window[0] - _QUEUE_OVERLAP:
                continue
            tasks[job].add(numeric_id(row["task_id"]))
        return dict(tasks)
