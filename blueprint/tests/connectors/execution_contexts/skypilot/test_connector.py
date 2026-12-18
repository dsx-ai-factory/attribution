# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Check execution contexts from synthetic job histories."""

from datetime import UTC, datetime
from unittest.mock import Mock, call
from zoneinfo import ZoneInfo

import pytest

from attribution_blueprint.connectors.execution_contexts.skypilot import SkyPilotExecutionContextAdapter
from attribution_blueprint.connectors.execution_contexts.skypilot.client import (
    Request,
    SkyPilotError,
    SkyPilotQueueError,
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


def adapter(request: Request) -> SkyPilotExecutionContextAdapter:
    return SkyPilotExecutionContextAdapter(source="example", workspace="research", region="test", request=request)


def test_recovery_and_failure_produce_distinct_contexts_without_assuming_placement():
    source = adapter(Mock(side_effect=[WORKSPACES, ([TASK], 1), EVENTS]))
    first, second = source.discover_by_ids(["42"])
    assert first["state"] == "RECOVERING"
    assert first["nodes"] == second["nodes"] == []
    assert second["scheduler_reason"] == "USER_JOB_FAILURE"
    assert second["id"] == "example-42-t0-s19700101T001640000000Z"
    assert not source.discovery_incomplete


def test_window_is_half_open_and_filters_by_attempt_end():
    request = Mock(side_effect=[WORKSPACES, ([TASK], 1), EVENTS])
    (result,) = adapter(request).discover_by_time_range(START, END)
    assert result["end_time"] == START
    assert result["state"] == "RECOVERING"


def test_multiple_tasks_use_one_timeline_and_distinct_identities():
    request = Mock(
        side_effect=[
            WORKSPACES,
            ([TASK, dict(TASK, task_id=2)], 1),
            [EVENTS[0], EVENTS[1], dict(EVENTS[0], task_id=2), dict(EVENTS[1], task_id=2)],
        ]
    )
    a, b = adapter(request).discover_by_ids(["42", "42"])
    assert {a["task_id"], b["task_id"]} == {"0", "2"}
    assert a["attempt_id"] != b["attempt_id"]
    assert request.call_args_list[2:] == [call("/jobs/events", {"job_id": 42, "limit": None})]


def test_discovery_failure_marks_results_incomplete():
    source = adapter(Mock(side_effect=RuntimeError("unavailable")))
    with pytest.raises(RuntimeError):
        source.discover_by_time_range(START, END)
    assert source.discovery_incomplete


def test_missing_history_is_incomplete_and_next_success_resets_flag():
    source = adapter(Mock(side_effect=[WORKSPACES, ([TASK], 1), [], WORKSPACES, ([TASK], 1), EVENTS]))
    assert source.discover_by_ids(["42"]) == []
    assert source.discovery_incomplete
    assert len(source.discover_by_ids(["42"])) == 2
    assert not source.discovery_incomplete


def test_empty_or_unsupported_selectors_never_scan_the_queue():
    request = Mock()
    source = adapter(request)
    assert source.discover() == source.discover_by_ids([]) == []
    with pytest.raises(SkyPilotError):
        source.discover_by_ids(["bad"])
    with pytest.raises(SkyPilotError):
        source.discover_by_time_range(START, END, ["node"])
    request.assert_not_called()


def test_leading_recovery_flags_possible_history_loss_and_keeps_later_run():
    source = adapter(Mock(side_effect=[WORKSPACES, ([TASK], 1), EVENTS[:3]]))
    (run,) = source.discover_by_ids(["42"])
    assert run["state"] == "FAILED"
    assert source.discovery_incomplete


@pytest.mark.parametrize("state", ["CANCELLED", "FAILED_CONTROLLER"])
def test_job_terminal_reaches_active_task(state: str) -> None:
    """Retain job termination through both discovery and reconstruction."""
    terminal = dict(EVENTS[0], new_status=state, task_id=None, code=None)
    source = adapter(Mock(side_effect=[WORKSPACES, ([TASK], 1), [terminal, EVENTS[1]]]))
    (run,) = source.discover_by_ids(["42"])
    assert run["state"] == state
    assert run["task_id"] == "0"
    assert run["end_time"] == END
    assert not source.discovery_incomplete


@pytest.mark.parametrize("start, end", [(START, START), (END, START), (START, END.replace(tzinfo=None)), (None, END)])
def test_invalid_window_never_scans_the_queue(start, end) -> None:
    """Validate the window once at the adapter boundary."""
    request = Mock()
    with pytest.raises(SkyPilotError):
        adapter(request).discover_by_time_range(start, end)
    request.assert_not_called()


def test_window_compares_absolute_times_during_fall_back() -> None:
    """The second 1:15 a.m. is later than the first 1:45 a.m."""
    zone = ZoneInfo("America/New_York")
    start = datetime(2026, 11, 1, 1, 45, tzinfo=zone)
    end = datetime(2026, 11, 1, 1, 15, tzinfo=zone, fold=1)
    events = [dict(EVENTS[0], timestamp=end.timestamp() - 1), dict(EVENTS[1], timestamp=start.timestamp())]
    request = Mock(side_effect=[WORKSPACES, ([TASK], 1), events])
    source = adapter(request)
    (result,) = source.discover_by_time_range(start, end)
    assert result["end_time"].timestamp() == end.timestamp() - 1
    query = request.call_args_list[1].args[1]
    assert query["submitted_before"] == end.timestamp()
    assert "submitted_after" not in query
    with pytest.raises(SkyPilotError):
        source.discover_by_time_range(end, start)


def test_queue_overlap_uses_elapsed_minutes_during_fall_back() -> None:
    """Filter stale tasks before fetching events, using the five-minute overlap in UTC."""
    start = datetime(2026, 11, 1, 1, 15, tzinfo=ZoneInfo("America/New_York"), fold=1)
    rows = [dict(TASK, end_at=start.timestamp() - 301), dict(TASK, job_id=43, end_at=start.timestamp() - 300)]
    events = [dict(EVENTS[0], timestamp=start.timestamp()), dict(EVENTS[1], timestamp=start.timestamp() - 500)]
    request = Mock(side_effect=[WORKSPACES, (rows, 2), events])
    (result,) = adapter(request).discover_by_time_range(start, datetime(2026, 11, 1, 7, tzinfo=UTC))
    assert result["job_id"] == "43"
    assert request.call_args_list[2:] == [call("/jobs/events", {"job_id": 43, "limit": None})]


def test_id_and_range_discovery_build_the_same_attempt() -> None:
    """A selected job can have both scoped and out-of-scope tasks on its timeline."""
    rows = [TASK, dict(TASK, task_id=1, region="other")]
    events = [EVENTS[0], dict(EVENTS[0], task_id=1), EVENTS[1], dict(EVENTS[1], task_id=1)]
    request = Mock(side_effect=[WORKSPACES, (rows, 1), events] * 2)
    source = adapter(request)
    (by_id,) = source.discover_by_ids(["42"])
    (by_time,) = source.discover_by_time_range(START, datetime.fromtimestamp(1002, UTC))
    assert by_id == by_time
    assert by_time["task_id"] == "0"
    assert not source.discovery_incomplete


@pytest.mark.parametrize("total", [1, 2], ids=["tree-count", "job-count"])
def test_one_history_per_job_including_attached_jobs(total: int) -> None:
    """A shared root must never combine the parent and child attempts."""
    rows = [TASK, dict(TASK, job_id=43, root_job_id=42)]
    request = Mock(side_effect=[WORKSPACES, (rows, total), EVENTS[:2], EVENTS[:2]])
    parent, child = adapter(request).discover_by_ids(["42", "43"])
    assert [parent["job_id"], child["job_id"]] == ["42", "43"]
    assert parent["id"] != child["id"]
    assert request.call_args_list[2:] == [call("/jobs/events", {"job_id": job, "limit": None}) for job in (42, 43)]


def test_incomplete_queue_does_not_fetch_partial_histories(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail the discovery before fetching histories if the total changes."""
    monkeypatch.setattr("attribution_blueprint.connectors.execution_contexts.skypilot.client._PAGE_SIZE", 1)
    request = Mock(side_effect=[WORKSPACES, ([TASK], 2), ([], 1)])
    source = adapter(request)
    with pytest.raises(SkyPilotQueueError):
        source.discover_by_time_range(START, END)
    assert source.discovery_incomplete
    assert [c.args[0] for c in request.call_args_list] == ["/workspaces", "/jobs/queue/v2", "/jobs/queue/v2"]
