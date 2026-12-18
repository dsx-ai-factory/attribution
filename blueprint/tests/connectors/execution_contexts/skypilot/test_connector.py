# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Check execution contexts from synthetic job histories."""

from datetime import UTC, datetime
from unittest.mock import Mock

import pytest

from attribution_blueprint.connectors.execution_contexts.skypilot import SkyPilotExecutionContextAdapter
from attribution_blueprint.connectors.execution_contexts.skypilot.client import SkyPilotError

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


def adapter(request):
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
    a, b = adapter(request).discover_by_ids(["42"])
    assert {a["task_id"], b["task_id"]} == {"0", "2"}
    assert a["attempt_id"] != b["attempt_id"]
    assert request.call_count == 3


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
        source.discover_by_time_range(END, START)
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
