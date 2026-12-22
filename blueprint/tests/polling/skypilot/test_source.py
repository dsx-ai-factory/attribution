# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Check polling broker discovery against synthetic job histories."""

from datetime import UTC, datetime, timedelta
from unittest.mock import Mock, call
from zoneinfo import ZoneInfo

import pytest

from attribution_blueprint.connectors.execution_contexts.skypilot import SkyPilotClient
from attribution_blueprint.connectors.execution_contexts.skypilot.client import (
    LivePlacement,
    QueueTask,
    Request,
    SkyPilotError,
    SkyPilotQueueError,
)
from attribution_blueprint.polling import Poller
from attribution_blueprint.polling.skypilot import SkyPilotSourceAdapter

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


def adapter(request: Request) -> SkyPilotSourceAdapter:
    client = SkyPilotClient(workspace="research", region="test", request=request)
    return SkyPilotSourceAdapter(source="example", client=client)


def test_recovery_and_failure_produce_distinct_attempts_in_the_same_scope():
    source = adapter(Mock(side_effect=[WORKSPACES, ([TASK], 1), EVENTS]))
    first, second = source.discover_by_ids(["42"])
    assert first.attempt.state == "RECOVERING"
    assert (first.source, first.workspace, first.region) == ("example", "research", "test")
    assert first.execution_id != second.execution_id
    assert second.attempt.code == "USER_JOB_FAILURE"
    assert second.execution_id == "example-42-t0-e19700101T001641000000Z"
    assert not source.discovery_incomplete


def test_window_is_half_open_and_filters_by_attempt_end():
    request = Mock(side_effect=[WORKSPACES, ([TASK], 1), EVENTS])
    (result,) = adapter(request).discover_by_time_range(START, END)
    assert result.attempt.end == START
    assert result.attempt.state == "RECOVERING"


def test_multiple_tasks_use_one_timeline_and_distinct_identities():
    request = Mock(
        side_effect=[
            WORKSPACES,
            ([TASK, dict(TASK, task_id=2)], 1),
            [EVENTS[0], EVENTS[1], dict(EVENTS[0], task_id=2), dict(EVENTS[1], task_id=2)],
        ]
    )
    a, b = adapter(request).discover_by_ids(["42", "42"])
    assert {a.attempt.task_id, b.attempt.task_id} == {0, 2}
    assert a.attempt.attempt_id != b.attempt.attempt_id
    assert request.call_args_list[2:] == [call("/jobs/events", {"job_id": 42, "limit": None})]


def test_discovery_failure_marks_results_incomplete():
    source = adapter(Mock(side_effect=RuntimeError("unavailable")))
    with pytest.raises(RuntimeError):
        source.discover_by_time_range(START, END)
    assert source.discovery_incomplete


@pytest.mark.parametrize("state", ["CANCELLED", "FAILED_CONTROLLER"])
def test_ambiguous_job_does_not_abort_discovery_of_other_jobs(state: str) -> None:
    rows = [TASK, dict(TASK, job_id=43), dict(TASK, job_id=44)]
    ambiguous = [dict(task_id=None, timestamp=1000, new_status=state), EVENTS[1]]
    source = adapter(Mock(side_effect=[WORKSPACES, (rows, 3), EVENTS[2:], ambiguous, EVENTS[2:]]))

    runs = source.discover_by_time_range(START, END)
    assert [run.job_id for run in runs] == [42, 44]
    assert source.discovery_incomplete


def test_id_discovery_skips_ambiguous_job_and_returns_healthy_job() -> None:
    rows = [TASK, dict(TASK, job_id=43)]
    ambiguous = [dict(EVENTS[0], timestamp=1000), EVENTS[1], *EVENTS[2:]]
    source = adapter(Mock(side_effect=[WORKSPACES, (rows, 2), ambiguous, EVENTS[:2]]))
    (run,) = source.discover_by_ids(["42", "43"])
    assert run.job_id == 43
    assert source.discovery_incomplete


@pytest.mark.parametrize(
    "when, expected",
    [pytest.param(998, False, id="before"), pytest.param(999, True, id="start"), pytest.param(1001, False, id="end")],
)
def test_ambiguous_end_only_holds_its_own_window(when: int, expected: bool) -> None:
    events = [dict(EVENTS[2], timestamp=when), dict(EVENTS[1], timestamp=when)]
    source = adapter(Mock(side_effect=[WORKSPACES, ([TASK], 1), events]))
    assert source.discover_by_time_range(START, END) == []
    assert source.discovery_incomplete is expected


def test_old_ambiguity_preserves_later_attempt_for_same_job() -> None:
    events = [*EVENTS[:2], dict(EVENTS[2], timestamp=998), dict(EVENTS[1], timestamp=998)]
    source = adapter(Mock(side_effect=[WORKSPACES, ([TASK], 1), events]))
    (run,) = source.discover_by_time_range(START, datetime.fromtimestamp(1002, UTC))
    assert run.attempt.state == "FAILED"
    assert not source.discovery_incomplete


def test_ambiguous_interval_does_not_hide_malformed_event() -> None:
    events = [dict(EVENTS[0], code=123), dict(EVENTS[2], timestamp=1000), EVENTS[1]]
    source = adapter(Mock(side_effect=[WORKSPACES, ([TASK], 1), events]))
    with pytest.raises(SkyPilotError, match="status code"):
        source.discover_by_ids(["42"])
    assert source.discovery_incomplete


def test_history_request_error_still_aborts_discovery() -> None:
    source = adapter(Mock(side_effect=[WORKSPACES, ([TASK], 1), SkyPilotError("unavailable")]))
    with pytest.raises(SkyPilotError, match="unavailable"):
        source.discover_by_time_range(START, END)
    assert source.discovery_incomplete


def test_missing_history_is_incomplete_and_next_success_resets_flag():
    source = adapter(Mock(side_effect=[WORKSPACES, ([TASK], 1), [], WORKSPACES, ([TASK], 1), EVENTS]))
    assert source.discover_by_ids(["42"]) == []
    assert source.discovery_incomplete
    assert len(source.discover_by_ids(["42"])) == 2
    assert not source.discovery_incomplete


def test_empty_or_invalid_job_ids_never_scan_the_queue():
    request = Mock()
    source = adapter(request)
    assert source.discover_by_ids([]) == []
    with pytest.raises(SkyPilotError):
        source.discover_by_ids(["bad"])
    request.assert_not_called()


def test_leading_recovery_flags_possible_history_loss_and_keeps_later_run():
    source = adapter(Mock(side_effect=[WORKSPACES, ([TASK], 1), EVENTS[:3]]))
    (run,) = source.discover_by_ids(["42"])
    assert run.attempt.state == "FAILED"
    assert source.discovery_incomplete


@pytest.mark.parametrize(
    "gap, expected",
    [
        pytest.param(998, False, id="before-window"),
        pytest.param(999, True, id="at-start"),
        pytest.param(1000, True, id="inside-window"),
        pytest.param(1001, False, id="at-end"),
    ],
)
def test_poll_only_reports_leading_gaps_in_its_window(gap: int, expected: bool) -> None:
    """Apply the same half-open window to gaps and completed attempts."""
    events = [dict(EVENTS[2], timestamp=gap)]
    source = adapter(Mock(side_effect=[WORKSPACES, ([TASK], 1), events]))
    assert source.discover_by_time_range(START, END) == []
    assert source.discovery_incomplete is expected


def test_old_gap_does_not_block_a_later_complete_attempt() -> None:
    """A recovery before the window can precede a fully retained run."""
    source = adapter(Mock(side_effect=[WORKSPACES, ([TASK], 1), EVENTS[:3]]))
    (run,) = source.discover_by_time_range(datetime.fromtimestamp(1000, UTC), datetime.fromtimestamp(1002, UTC))
    assert run.attempt.state == "FAILED"
    assert not source.discovery_incomplete


def test_poll_with_missing_task_history_stays_incomplete() -> None:
    """A task with no events has no timestamp to exclude from the window."""
    rows = [TASK, dict(TASK, task_id=1)]
    source = adapter(Mock(side_effect=[WORKSPACES, (rows, 1), EVENTS]))
    (run,) = source.discover_by_time_range(START, END)
    assert run.attempt.task_id == 0
    assert source.discovery_incomplete


@pytest.mark.parametrize("terminal_task", [0, None], ids=["task", "job"])
def test_delayed_cancellation_keeps_window_open_until_retry(terminal_task: int | None) -> None:
    """The queue can report an end before the cancellation is visible in history."""
    queue = ([dict(TASK, end_at=1000)], 1)
    running = dict(task_id=0, timestamp=990, new_status="RUNNING")
    cancelled = dict(task_id=terminal_task, timestamp=1000, new_status="CANCELLED")
    request = Mock(side_effect=[WORKSPACES, queue, [running], WORKSPACES, queue, [cancelled, running]])
    source = adapter(request)

    assert source.discover_by_time_range(START, END) == []
    assert source.discovery_incomplete

    (run,) = source.discover_by_time_range(START, datetime.fromtimestamp(1010, UTC))
    assert run.attempt.state == "CANCELLED"
    assert run.attempt.end == datetime.fromtimestamp(1000, UTC)
    assert not source.discovery_incomplete


@pytest.mark.parametrize(
    "end_at, expected",
    [
        pytest.param(None, False, id="still-running"),
        pytest.param(998, False, id="before-window"),
        pytest.param(999, True, id="at-start"),
        pytest.param(1001, False, id="at-end"),
    ],
)
def test_open_run_only_holds_the_window_containing_its_queue_end(end_at: int | None, expected: bool) -> None:
    rows = [dict(TASK, end_at=end_at)]
    source = adapter(Mock(side_effect=[WORKSPACES, (rows, 1), [EVENTS[3]]]))
    assert source.discover_by_time_range(START, END) == []
    assert source.discovery_incomplete is expected


def test_finished_task_does_not_mark_running_sibling_incomplete() -> None:
    rows = [dict(TASK, end_at=1000), dict(TASK, task_id=1)]
    events = [dict(EVENTS[0], timestamp=1000), dict(EVENTS[3], task_id=1), EVENTS[3]]
    source = adapter(Mock(side_effect=[WORKSPACES, (rows, 1), events]))
    (run,) = source.discover_by_time_range(START, END)
    assert run.attempt.task_id == 0
    assert not source.discovery_incomplete


def test_conflicting_queue_end_times_stop_discovery() -> None:
    rows = [TASK, dict(TASK, end_at=1000)]
    source = adapter(Mock(side_effect=[WORKSPACES, (rows, 1), [EVENTS[3]]]))
    with pytest.raises(SkyPilotError, match="Conflicting"):
        source.discover_by_time_range(START, END)
    assert source.discovery_incomplete


def test_execution_id_survives_expiration_of_first_running_marker() -> None:
    """A repeated RUNNING marker changes the visible start but preserves the closing event."""
    full = [EVENTS[0], EVENTS[1], dict(EVENTS[1], timestamp=998)]
    source = adapter(Mock(side_effect=[WORKSPACES, ([TASK], 1), full, WORKSPACES, ([TASK], 1), full[:2]]))
    (original,) = source.discover_by_ids(["42"])
    (replay,) = source.discover_by_time_range(START, datetime.fromtimestamp(1002, UTC))
    assert original.attempt.start < replay.attempt.start
    assert original.execution_id == replay.execution_id


@pytest.mark.parametrize("state", ["CANCELLED", "FAILED_CONTROLLER"])
def test_job_terminal_reaches_active_task(state: str) -> None:
    """Retain job termination through both discovery and reconstruction."""
    terminal = dict(EVENTS[0], new_status=state, task_id=None, code=None)
    source = adapter(Mock(side_effect=[WORKSPACES, ([TASK], 1), [terminal, EVENTS[1]]]))
    (run,) = source.discover_by_ids(["42"])
    assert run.attempt.state == state
    assert run.attempt.task_id == 0
    assert run.attempt.end == END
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
    assert result.attempt.end.timestamp() == end.timestamp() - 1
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
    assert result.job_id == 43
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
    assert by_time.attempt.task_id == 0
    assert not source.discovery_incomplete


@pytest.mark.parametrize("total", [1, 2], ids=["tree-count", "job-count"])
def test_one_history_per_job_including_attached_jobs(total: int) -> None:
    """A shared root must never combine the parent and child attempts."""
    rows = [TASK, dict(TASK, job_id=43, root_job_id=42)]
    request = Mock(side_effect=[WORKSPACES, (rows, total), EVENTS[:2], EVENTS[:2]])
    parent, child = adapter(request).discover_by_ids(["42", "43"])
    assert [parent.job_id, child.job_id] == [42, 43]
    assert parent.execution_id != child.execution_id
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


def test_execution_identity_is_scoped_to_the_control_plane() -> None:
    """Identical job and task IDs on different control planes must stay distinct."""
    request = Mock(side_effect=[WORKSPACES, ([TASK], 1), EVENTS[:2]] * 2)
    client = SkyPilotClient(workspace="research", region="test", request=request)
    (first,) = SkyPilotSourceAdapter(source="one", client=client).discover_by_ids(["42"])
    (second,) = SkyPilotSourceAdapter(source="two", client=client).discover_by_ids(["42"])
    assert first.attempt == second.attempt
    assert first.execution_id != second.execution_id


def test_empty_source_cannot_produce_an_ambiguous_identity() -> None:
    """Require a control plane name before querying SkyPilot."""
    request = Mock()
    client = SkyPilotClient(workspace="research", region="test", request=request)
    with pytest.raises(SkyPilotError, match="source"):
        SkyPilotSourceAdapter(source=" ", client=client)
    request.assert_not_called()


def test_poller_preserves_live_observations_through_an_incomplete_scan_and_recovery() -> None:
    """A later scan with no service map must not erase an earlier batch."""
    first_scan = datetime.fromtimestamp(995, UTC)
    second_scan = datetime.fromtimestamp(997, UTC)
    services = (("head", "head.work.svc.cluster.local"),)
    client = Mock(spec=SkyPilotClient, workspace="research", region="test")
    client.list_jobs.side_effect = [
        [QueueTask(42, 0, None, placement=LivePlacement(first_scan, first_scan, None, services))],
        [QueueTask(42, 0, None, placement=LivePlacement(second_scan, second_scan, None, services))],
        [QueueTask(42, 0, END)],
    ]
    client.get_job_events.side_effect = [[EVENTS[3]], [], EVENTS]
    source = SkyPilotSourceAdapter(source="example", client=client)
    commit = Mock()
    start = datetime.fromtimestamp(990, UTC)
    poller = Poller(source=source, commit=commit, start=start, interval=timedelta(seconds=1))
    poller.poll_once(first_scan)
    poller.poll_once(second_scan)
    poller.poll_once(END)
    (active, first), (partial, held), (closed, final) = [entry.args for entry in commit.call_args_list]
    assert active.complete and not active.attempts
    assert not partial.complete and partial.observations
    assert first == held == first_scan
    assert final == END and closed.complete and not closed.observations
    (attempt,) = closed.attempts
    assert attempt.attempt.state == "RECOVERING"
    assert active.observations[0].belongs_to(attempt)
    assert partial.observations[0].belongs_to(attempt)
    assert client.get_job_events.call_args_list == [call(42)] * 3
