# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Exercise discovery with synthetic, decoded API responses."""

from datetime import UTC, datetime
from unittest.mock import Mock, call

import pytest

from attribution_blueprint.connectors.execution_contexts.skypilot import SkyPilotClient
from attribution_blueprint.connectors.execution_contexts.skypilot.client import (
    QueueTask,
    SkyPilotError,
    SkyPilotQueueError,
    numeric_id,
    utc_time,
)

WORKSPACES = {"ws-a": {"name": "research"}, "ws-b": {"name": "research-other"}}
TASK = {"job_id": 42, "task_id": 0, "workspace": "ws-a", "region": "test", "cloud": "Kubernetes", "end_at": None}
CHILD = dict(TASK, job_id=43, root_job_id=42)


def client(request: Mock) -> SkyPilotClient:
    """Build a scoped client using decoded responses."""
    return SkyPilotClient(workspace="research", region="test", request=request)


def test_list_jobs_scopes_queue_rows_without_fetching_events() -> None:
    """Recheck server filters and retain all matching tasks for each job."""
    rows = [
        TASK,
        dict(TASK, task_id=1, region="other"),
        dict(TASK, task_id=2, end_at=123),
        dict(TASK, job_id=43, workspace="ws-b"),
        dict(TASK, job_id=44),
    ]
    request = Mock(side_effect=[WORKSPACES, (rows, 3, {}, 0)])
    result = list(client(request).list_jobs(job_ids=["42", "42", "43"]))
    assert result == [QueueTask(42, 0, None), QueueTask(42, 2, datetime.fromtimestamp(123, UTC))]
    lookup, queue = request.call_args_list
    assert lookup == call("/workspaces", None)
    path, body = queue.args
    assert path == "/jobs/queue/v2"
    assert body["job_ids"] == [42, 43]
    assert body["refresh"] is False
    assert body["skip_finished"] is False
    assert body["infra_match"] == "k8s/test"
    assert body["workspace_match"] == "research"


def test_get_job_events_returns_all_retained_rows_without_filtering() -> None:
    """Leave task selection and attempt boundaries to the caller."""
    rows = [{"task_id": None, "new_status": "CANCELLED"}, {"task_id": 0, "new_status": "RUNNING"}]
    request = Mock(return_value=rows)
    assert client(request).get_job_events(42) == rows
    request.assert_called_once_with("/jobs/events", {"job_id": 42, "limit": None})


@pytest.mark.parametrize("total", [1, 2], ids=["tree-count", "job-count"])
def test_parent_links_are_independent_of_pagination_unit(total: int) -> None:
    """The same two jobs can fill one or two slots depending on the controller."""
    request = Mock(side_effect=[WORKSPACES, ([TASK, CHILD], total)])
    assert [row.job_id for row in client(request).list_jobs(job_ids=["42", "43"])] == [42, 43]
    assert "root_job_id" in request.call_args_list[1].args[1]["fields"]


@pytest.mark.parametrize(
    "first, second, expected",
    [
        ([TASK], [CHILD], [42, 43]),
        ([TASK, CHILD], [dict(TASK, job_id=44)], [42, 43, 44]),
    ],
    ids=["job-count-splits-family", "tree-count-needs-next-page"],
)
def test_paginate_by_controller_units(monkeypatch, first, second, expected) -> None:
    """A child may occupy another page or share a page slot with its parent."""
    monkeypatch.setattr("attribution_blueprint.connectors.execution_contexts.skypilot.client._PAGE_SIZE", 1)
    request = Mock(side_effect=[WORKSPACES, (first, 2), (second, 2)])
    assert [row.job_id for row in client(request).list_jobs(submitted_before=1001)] == expected
    assert [c.args[1]["page"] for c in request.call_args_list[1:]] == [1, 2]


@pytest.mark.parametrize(
    "last_page",
    [([], 2), ([TASK], 2), ([], 1), ([dict(CHILD, job_id=44)], 2)],
    ids=["empty", "duplicate-job", "changed-total", "repeated-tree"],
)
def test_unstable_tree_pagination_cannot_look_like_success(monkeypatch, last_page) -> None:
    """Reject gaps, overlaps and inconsistent totals once tree paging is established."""
    monkeypatch.setattr("attribution_blueprint.connectors.execution_contexts.skypilot.client._PAGE_SIZE", 1)
    source = client(Mock(side_effect=[WORKSPACES, ([TASK, CHILD], 2), last_page]))
    with pytest.raises(SkyPilotQueueError):
        list(source.list_jobs(submitted_before=1001))


def test_queue_cannot_switch_from_job_to_tree_counts(monkeypatch) -> None:
    """Changing units mid-scan can miss jobs or count them twice."""
    monkeypatch.setattr("attribution_blueprint.connectors.execution_contexts.skypilot.client._PAGE_SIZE", 1)
    other = [dict(TASK, job_id=44), dict(TASK, job_id=45, root_job_id=44)]
    source = client(Mock(side_effect=[WORKSPACES, ([TASK], 3), ([CHILD], 3), (other, 3)]))
    with pytest.raises(SkyPilotQueueError):
        list(source.list_jobs(submitted_before=1001))


def test_workspace_name_must_resolve_exactly_once() -> None:
    """Reject substring matches in workspace lookup."""
    source = client(Mock(return_value={"ws-b": {"name": "research-other"}}))
    with pytest.raises(SkyPilotError, match="workspace"):
        list(source.list_jobs(job_ids=["42"]))


def test_no_selector_cannot_trigger_unbounded_scan() -> None:
    """An empty ID list is a no-op and missing filters are invalid."""
    request = Mock()
    source = client(request)
    assert list(source.list_jobs(job_ids=[])) == []
    with pytest.raises(SkyPilotError):
        list(source.list_jobs())
    with pytest.raises(SkyPilotError):
        list(source.list_jobs(job_ids="42"))
    request.assert_not_called()


@pytest.mark.parametrize("version, request_root", [(57, False), (61, True), (None, True)])
def test_sdk_resolves_authenticated_requests_and_rejects_http_errors(
    monkeypatch: pytest.MonkeyPatch, version: int | None, request_root: bool
) -> None:
    """Request only supported columns and reject HTTP errors before decoding."""
    import sys
    from types import ModuleType

    sky = ModuleType("sky")
    server = ModuleType("sky.server")
    server.versions = Mock()
    server.versions.get_remote_api_version.return_value = version
    server.common = Mock()
    server.common.make_authenticated_request.side_effect = [Mock(status_code=200), Mock(status_code=403)]
    server.common.get_request_id.return_value = "request-id"
    sky.get = Mock(return_value=WORKSPACES)
    monkeypatch.setitem(sys.modules, "sky", sky)
    monkeypatch.setitem(sys.modules, "sky.server", server)
    source = SkyPilotClient(workspace="research", region="test")
    with pytest.raises(SkyPilotError, match="HTTP 403"):
        list(source.list_jobs(job_ids=["42"]))
    sky.get.assert_called_once_with("request-id")
    get, post = server.common.make_authenticated_request.call_args_list
    assert get.args == ("GET", "/workspaces")
    assert post.args == ("POST", "/jobs/queue/v2")
    assert not post.kwargs["allow_redirects"]
    assert ("root_job_id" in post.kwargs["json"]["fields"]) is request_root
    assert "cloud" in post.kwargs["json"]["fields"]


@pytest.mark.parametrize("cloud", ["AWS", "GCP", None])
def test_ignored_infra_filter_cannot_leak_another_cloud(cloud: str | None) -> None:
    """A matching region alone cannot identify a Kubernetes task."""
    rows = [dict(TASK, cloud=cloud), dict(TASK, job_id=43, cloud="kubernetes")]
    request = Mock(side_effect=[WORKSPACES, (rows, 2)])
    assert [r.job_id for r in client(request).list_jobs(job_ids=["42", "43"])] == [43]


@pytest.mark.parametrize("job, task", [(-1, 0), (42, -1), (True, 0), (0, False)])
def test_invalid_queue_identifiers(job: int, task: int) -> None:
    """Reject malformed identifiers before requesting events."""
    source = client(Mock(side_effect=[WORKSPACES, ([dict(TASK, job_id=job, task_id=task)], 1)]))
    with pytest.raises(SkyPilotError):
        list(source.list_jobs(submitted_before=1001))


@pytest.mark.parametrize("value", [None, False, -1, "１２", "bad", 1.5])
def test_reject_invalid_identifiers(value: object) -> None:
    """Reject ambiguous identifiers before querying the API."""
    with pytest.raises(SkyPilotError):
        numeric_id(value)


@pytest.mark.parametrize("value", [None, True, "bad", "2026-01-01", float("inf"), float("nan")])
def test_reject_invalid_timestamps(value: object) -> None:
    """Report unsupported timestamps through a component error."""
    with pytest.raises(SkyPilotError):
        utc_time(value)


@pytest.mark.parametrize("end_at", [None, 0, -1])
def test_unfinished_tasks_and_zero_identifiers(end_at: int | None) -> None:
    """Do not drop task zero or confuse a zero end marker with a finished task."""
    row = dict(TASK, job_id="0", task_id="0", end_at=end_at)
    source = client(Mock(side_effect=[WORKSPACES, ([row], 1)]))
    assert list(source.list_jobs(submitted_before=1001)) == [QueueTask(0, 0, None)]
    assert utc_time(0) == datetime(1970, 1, 1, tzinfo=UTC)
