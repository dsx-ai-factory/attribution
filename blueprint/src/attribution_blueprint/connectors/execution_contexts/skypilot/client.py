# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Read managed task rows and retained job events from SkyPilot."""

from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import cast

from attribution_blueprint.exceptions import BlueprintComponentError

_PAGE_SIZE = 500
_REQUEST_TIMEOUT = (10, 90)  # Connect and read timeouts in seconds.
_PARENT_LINK_API_VERSION = 61
_UNFINISHED_END_TIMES = (None, 0, -1)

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


def _queue_rows(request: Request, filters: Mapping[str, object]) -> Iterator[tuple[int, Row, datetime, datetime]]:
    """Validate each page against the controller's job or tree count.

    Parent links predate tree pagination. A separate jobs controller can
    also differ from the API server. Keep each interpretation possible
    until the page shape rules it out.
    """
    seen_jobs: set[int] = set()
    seen_roots: set[int] = set()
    by_job = by_tree = True
    page = 1
    total = None
    while True:
        started = datetime.now(UTC)
        rows, count, *_ = cast(_QueuePage, request("/jobs/queue/v2", dict(filters, page=page, limit=_PAGE_SIZE)))
        finished = datetime.now(UTC)
        if total is not None and count != total:
            raise SkyPilotQueueError("SkyPilot queue changed during pagination")
        total = count
        expected = min(_PAGE_SIZE, total - (page - 1) * _PAGE_SIZE)
        members = [(numeric_id(row["job_id"]), row) for row in rows]
        jobs = {job for job, _ in members}
        roots = {job if row.get("root_job_id") is None else numeric_id(row["root_job_id"]) for job, row in members}
        by_job = by_job and len(jobs) == expected
        by_tree = by_tree and len(roots) == expected and seen_roots.isdisjoint(roots)
        if not seen_jobs.isdisjoint(jobs) or not (by_job or by_tree):
            raise SkyPilotQueueError("Inconsistent SkyPilot queue page")
        seen_jobs.update(jobs)
        seen_roots.update(roots)
        for job, row in members:
            yield job, row, started, finished
        if page * _PAGE_SIZE >= total:
            return
        page += 1


@dataclass(frozen=True)
class LivePlacement:
    """Current Kubernetes metadata and the time bounds of its queue page read."""

    started: datetime
    finished: datetime
    cluster_name: str | None
    services: tuple[tuple[str, str], ...]


def _live_placement(row: Row, started: datetime, finished: datetime) -> LivePlacement | None:
    """Keep a complete service map or leave membership to historical evidence."""
    if str(row.get("status")).removeprefix("ManagedJobStatus.") != "RUNNING":
        return None
    cluster = row.get("cluster_name_on_cloud")
    name = cluster if isinstance(cluster, str) and cluster.strip() else None
    services = row.get("internal_services")
    if services is None or services == {}:
        return LivePlacement(started, finished, name, ()) if name else None
    if not isinstance(services, Mapping) or not all(
        isinstance(pod, str) and pod.strip() and isinstance(host, str) and host.strip()
        for pod, host in services.items()
    ):
        return None
    return LivePlacement(started, finished, name, tuple(sorted(services.items())))


@dataclass(frozen=True)
class QueueTask:
    """One task in the scoped SkyPilot queue, with an optional finish time."""

    job_id: int
    task_id: int
    end_at: datetime | None
    task_name: str | None = None
    placement: LivePlacement | None = None


class SkyPilotClient:
    """Read scoped queue rows and fetch the retained events for a job."""

    def __init__(self, *, workspace: str, region: str, request: Request | None = None) -> None:
        """Configure the scope without making API calls."""
        if not workspace.strip() or not region.strip():
            raise SkyPilotError("SkyPilot workspace and region are required")
        self.workspace = workspace
        self.region = region
        self._request = _request if request is None else request

    def get_job_events(self, job_id: int) -> Sequence[Row]:
        """Read all retained events, including job-wide markers, for a selected job."""
        return cast(Sequence[Row], self._request("/jobs/events", {"job_id": numeric_id(job_id), "limit": None}))

    def list_jobs(
        self, *, job_ids: Sequence[str] | None = None, submitted_before: float | None = None
    ) -> Iterator[QueueTask]:
        """Yield matching queue tasks without loading their event histories.

        submitted_before is the SkyPilot API's upper bound in epoch seconds.
        """
        if isinstance(job_ids, (str, bytes)) or (job_ids is None and submitted_before is None):
            raise SkyPilotError("Expected job IDs or a submission bound")
        selected = {numeric_id(job) for job in job_ids} if job_ids is not None else None
        if selected is not None and not selected:
            return
        workspaces = cast(_Workspaces, self._request("/workspaces", None))
        matches = {key for key, info in workspaces.items() if (info or {}).get("name", key) == self.workspace}
        if len(matches) != 1:
            raise SkyPilotError("SkyPilot workspace name did not resolve uniquely")
        filters: dict[str, object] = dict(
            refresh=False,
            all_users=True,
            skip_finished=False,
            fields=[
                "job_id",
                "root_job_id",
                "task_id",
                "cloud",
                "region",
                "workspace",
                "end_at",
                "status",
                "internal_services",
                "cluster_name_on_cloud",
                "task_name",
            ],
            sort_by="job_id",
            sort_order="asc",
            infra_match=f"k8s/{self.region}",
            workspace_match=self.workspace,
        )
        if selected is not None:
            filters["job_ids"] = sorted(selected)
        if submitted_before is not None:
            filters["submitted_before"] = submitted_before
        for job, row, started, finished in _queue_rows(self._request, filters):
            if selected is not None and job not in selected:
                continue
            # Older servers silently ignore infra_match. Regions can match across clouds.
            if (
                str(row.get("cloud")).lower() != "kubernetes"
                or row["region"] != self.region
                or row["workspace"] not in matches
            ):
                continue
            ended = row.get("end_at")
            name = row.get("task_name")
            yield QueueTask(
                job,
                numeric_id(row["task_id"]),
                None if ended in _UNFINISHED_END_TIMES else utc_time(ended),
                name if isinstance(name, str) and name.strip() else None,
                _live_placement(row, started, finished) if ended in _UNFINISHED_END_TIMES else None,
            )
