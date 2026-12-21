# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Exercise discovery with synthetic, decoded API responses."""

from datetime import UTC, datetime
from unittest.mock import Mock, call
from zoneinfo import ZoneInfo

import pytest

from attribution_blueprint.connectors.execution_contexts.skypilot import SkyPilotClient
from attribution_blueprint.connectors.execution_contexts.skypilot.client import (
    JobHistory,
    SkyPilotError,
    SkyPilotQueueError,
    numeric_id,
    utc_time,
)

WORKSPACES = {"ws-a": {"name": "research"}, "ws-b": {"name": "research-other"}}
TASK = {"job_id": 42, "task_id": 0, "workspace": "ws-a", "region": "test", "cloud": "Kubernetes", "end_at": None}
EVENTS = [
    {"timestamp": 1001, "new_status": "FAILED", "task_id": 0, "code": "USER_JOB_FAILURE"},
    {"timestamp": 1000, "new_status": "RUNNING", "task_id": 0},
    {"timestamp": 999, "new_status": "RECOVERING", "task_id": 0},
    {"timestamp": 1, "new_status": "RUNNING", "task_id": 0},
]
START = datetime.fromtimestamp(999, UTC)
END = datetime.fromtimestamp(1001, UTC)


def client(request: Mock) -> SkyPilotClient:
    """Build a scoped client using decoded responses."""
    return SkyPilotClient(workspace="research", region="test", request=request)


def test_id_discovery_checks_workspace_region_and_job_then_fetches_one_full_history() -> None:
    """Apply all selectors before retrieving a history."""
    rows = [TASK, dict(TASK, task_id=1, region="other"), dict(TASK, job_id=43, workspace="ws-b"), dict(TASK, job_id=44)]
    request = Mock(side_effect=[WORKSPACES, (rows, 3, {}, 0), EVENTS + [dict(EVENTS[0], task_id=1)]])
    (history,) = client(request).histories(ids=["42", "42", "43"])
    assert request.call_args_list[0] == call("/workspaces", None)
    path, body = request.call_args_list[1].args
    assert path == "/jobs/queue/v2"
    assert body["job_ids"] == [42, 43]
    assert body["refresh"] is False
    assert body["skip_finished"] is False
    assert body["infra_match"] == "k8s/test"
    assert request.call_args_list[2:] == [call("/jobs/events", {"job_id": 42, "limit": None})]
    assert history.job_id == 42
    assert history.task_ids == {0}
    assert history.events == tuple(EVENTS)
    assert not history.missing_tasks


def test_window_includes_earlier_submissions_and_pages_candidates() -> None:
    """Include long runs and tolerate bounded queue timestamp drift."""
    request = Mock(
        side_effect=[
            WORKSPACES,
            ([dict(TASK, job_id=41, end_at=10)], 2),
            ([dict(TASK, end_at=980)], 2),
            EVENTS,
        ]
    )
    (history,) = client(request).histories(window=(START, END))
    assert history.job_id == 42
    assert history.events == tuple(EVENTS)
    assert request.call_args_list[1].args[1]["submitted_before"] == END.timestamp()
    assert "submitted_after" not in request.call_args_list[1].args[1]
    assert request.call_args_list[2].args[1]["page"] == 2
    assert request.call_args_list[-1] == call("/jobs/events", {"job_id": 42, "limit": None})


@pytest.mark.parametrize("last_page", [([], 2), ([TASK], 2), ([], 1)], ids=["empty", "duplicate", "changed-total"])
def test_unstable_pagination_cannot_look_like_success(last_page: tuple[list[dict[str, object]], int]) -> None:
    """Reject gaps, overlaps and inconsistent totals."""
    source = client(Mock(side_effect=[WORKSPACES, ([TASK], 2), last_page]))
    with pytest.raises(SkyPilotQueueError):
        list(source.histories(window=(START, END)))


def test_workspace_name_must_resolve_exactly_once() -> None:
    """Reject substring matches in workspace lookup."""
    source = client(Mock(return_value={"ws-b": {"name": "research-other"}}))
    with pytest.raises(SkyPilotError, match="workspace"):
        list(source.histories(ids=["42"]))


def test_multiple_tasks_share_one_history_and_report_missing_events() -> None:
    """Report missing task histories without issuing duplicate lookups."""
    request = Mock(side_effect=[WORKSPACES, ([TASK, dict(TASK, task_id=2)], 1), EVENTS])
    (history,) = client(request).histories(ids=["42"])
    assert history.task_ids == {0, 2}
    assert history.missing_tasks == {2}
    assert request.call_count == 3


def test_empty_ids_never_scan_the_queue() -> None:
    """Avoid an unbounded scan for an empty selection."""
    request = Mock()
    assert list(client(request).histories(ids=[])) == []
    request.assert_not_called()


@pytest.mark.parametrize(
    "kwargs",
    [
        pytest.param({}, id="no-selector"),
        pytest.param({"window": ()}, id="empty-window"),
        pytest.param({"window": (END, START)}, id="reversed"),
        pytest.param({"window": (START, START)}, id="equal"),
        pytest.param({"window": (None, END)}, id="null-start"),
        pytest.param({"window": (START, END.replace(tzinfo=None))}, id="naive-end"),
        pytest.param({"ids": ["bad"]}, id="malformed-id"),
        pytest.param({"ids": "42"}, id="bare-string"),
        pytest.param({"ids": ["42"], "window": (START, END)}, id="both-selectors"),
    ],
)
def test_invalid_selectors_never_scan_the_queue(kwargs: dict[str, object]) -> None:
    """Reject invalid selectors before contacting the server."""
    request = Mock()
    with pytest.raises(SkyPilotError):
        list(client(request).histories(**kwargs))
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
        list(source.histories(ids=["42"]))
    sky.get.assert_called_once_with("request-id")
    get, post = server.common.make_authenticated_request.call_args_list
    assert get.args == ("GET", "/workspaces")
    assert post.args == ("POST", "/jobs/queue/v2")
    assert not post.kwargs["allow_redirects"]
    assert ("root_job_id" in post.kwargs["json"]["fields"]) is request_root
    assert "cloud" in post.kwargs["json"]["fields"]


def test_one_tree_fetches_both_job_histories() -> None:
    """A parent and its child share a page slot but have separate histories."""
    child = dict(TASK, job_id=43, root_job_id=42)
    request = Mock(side_effect=[WORKSPACES, ([TASK, child], 1), EVENTS, EVENTS])
    histories = list(client(request).histories(ids=("42", "43")))
    assert [h.job_id for h in histories] == [42, 43]
    assert "root_job_id" in request.call_args_list[1].args[1]["fields"]
    assert request.call_args_list[2:] == [call("/jobs/events", {"job_id": job, "limit": None}) for job in (42, 43)]


def test_child_does_not_hide_next_page(monkeypatch: pytest.MonkeyPatch) -> None:
    """Read the next tree when the number of job IDs already equals the total."""
    monkeypatch.setattr("attribution_blueprint.connectors.execution_contexts.skypilot.client._PAGE_SIZE", 1)
    first = [TASK, dict(TASK, job_id=43, root_job_id=42)]
    second = [dict(TASK, job_id=44, root_job_id=None)]
    request = Mock(side_effect=[WORKSPACES, (first, 2), (second, 2), EVENTS, EVENTS, EVENTS])
    assert [h.job_id for h in client(request).histories(window=(START, END))] == [42, 43, 44]


def test_split_tree_is_an_inconsistent_page() -> None:
    """Different children of the same tree cannot consume two page slots."""
    request = Mock(side_effect=[WORKSPACES, ([TASK], 2), ([dict(TASK, job_id=43, root_job_id=42)], 2)])
    with pytest.raises(SkyPilotQueueError, match="Inconsistent"):
        list(client(request).histories(window=(START, END)))


@pytest.mark.parametrize("state", ["CANCELLED", "FAILED_CONTROLLER"])
def test_job_terminal_does_not_count_as_task_coverage(state: str) -> None:
    """Keep the job event without attributing it to a missing or excluded task."""
    terminal = dict(EVENTS[0], task_id=None, new_status=state)
    rows = [TASK, dict(TASK, task_id=1)]
    events = [terminal, dict(EVENTS[1], task_id=2), EVENTS[1]]
    request = Mock(side_effect=[WORKSPACES, (rows, 1), events])
    (history,) = client(request).histories(ids=["42"])
    assert history.events == (terminal, EVENTS[1])
    assert history.missing_tasks == {1}


@pytest.mark.parametrize("cloud", ["AWS", "GCP", None])
def test_ignored_infra_filter_cannot_leak_another_cloud(cloud: str | None) -> None:
    """A matching region alone cannot identify a Kubernetes task."""
    rows = [dict(TASK, cloud=cloud), dict(TASK, job_id=43, cloud="kubernetes")]
    request = Mock(side_effect=[WORKSPACES, (rows, 2), EVENTS, EVENTS])
    assert [h.job_id for h in client(request).histories(ids=["42", "43"])] == [43]
    assert "cloud" in request.call_args_list[1].args[1]["fields"]
    assert request.call_count == 3


def test_repeated_hour_compares_absolute_times() -> None:
    """A window may end at an earlier wall-clock reading after a fall back."""
    zone = ZoneInfo("America/New_York")
    start = datetime(2026, 11, 1, 1, 45, tzinfo=zone)
    end = datetime(2026, 11, 1, 1, 15, tzinfo=zone, fold=1)
    request = Mock(side_effect=[WORKSPACES, ([TASK], 1), EVENTS])
    (history,) = client(request).histories(window=(start, end))
    assert history.job_id == 42
    assert request.call_args_list[1].args[1]["submitted_before"] == end.timestamp()
    with pytest.raises(SkyPilotError):
        list(client(request).histories(window=(end, start)))


def test_queue_overlap_uses_elapsed_minutes_in_repeated_hour() -> None:
    """Subtract the overlap in UTC even during the second 1 a.m. hour."""
    start = datetime(2026, 11, 1, 1, 15, tzinfo=ZoneInfo("America/New_York"), fold=1)
    rows = [dict(TASK, end_at=start.timestamp() - 301), dict(TASK, job_id=43, end_at=start.timestamp() - 300)]
    request = Mock(side_effect=[WORKSPACES, (rows, 2), EVENTS, EVENTS])
    end = datetime(2026, 11, 1, 7, tzinfo=UTC)
    assert [h.job_id for h in client(request).histories(window=(start, end))] == [43]


@pytest.mark.parametrize("job, task", [(-1, 0), (42, -1), (True, 0), (0, False)])
def test_invalid_history_identifiers(job: int, task: int) -> None:
    """Check identifier invariants on direct construction too."""
    with pytest.raises(SkyPilotError):
        JobHistory(job, frozenset({task}), ())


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
    source = client(Mock(side_effect=[WORKSPACES, ([row], 1), EVENTS]))
    (history,) = source.histories(window=(START, END))
    assert history.job_id == 0
    assert history.task_ids == {0}
    assert utc_time(0) == datetime(1970, 1, 1, tzinfo=UTC)
