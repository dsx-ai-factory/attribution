# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Check task boundaries independently of SkyPilot API transport."""

from datetime import UTC, datetime
from enum import Enum

import pytest

from attribution_blueprint.connectors.execution_contexts.skypilot.client import SkyPilotError
from attribution_blueprint.polling.skypilot.attempts import Attempt, reconstruct


def event(when, status, task=0, code=None):
    return {"timestamp": when, "new_status": status, "task_id": task, "code": code}


def test_repeated_recoveries_only_close_an_open_run():
    history = reconstruct(
        [
            event(9, "SUCCEEDED"),
            event(8, "RUNNING"),
            event(7, "RECOVERING"),
            event(6, "RECOVERING"),
            event(5, "RECOVERING"),
            event(4, "RUNNING"),
            event(3, "RUNNING"),
            event(2, "RECOVERING"),
            event(1, "PENDING"),
        ]
    )
    assert history.attempts == [
        Attempt(
            0,
            datetime.fromtimestamp(3, UTC),
            datetime.fromtimestamp(5, UTC),
            "RECOVERING",
            None,
            datetime.fromtimestamp(2, UTC),
        ),
        Attempt(
            0,
            datetime.fromtimestamp(8, UTC),
            datetime.fromtimestamp(9, UTC),
            "SUCCEEDED",
            None,
            datetime.fromtimestamp(5, UTC),
        ),
    ]
    assert history.unmatched_ends == 3
    assert history.open_runs == {}


def test_interleaved_tasks_and_job_level_marker_do_not_close_other_tasks():
    history = reconstruct(
        [
            event(4, "CANCELLED", 1),
            event(1, "RUNNING", 1),
            event(2, "CANCELLING", 1),
            event(3, "FAILED", None),
            event(1, "RUNNING"),
            event(2, "FAILED_SETUP", 2),
        ]
    )
    assert history.open_runs == {0: datetime.fromtimestamp(1, UTC)}
    assert history.attempts == [
        Attempt(1, datetime.fromtimestamp(1, UTC), datetime.fromtimestamp(4, UTC), "CANCELLED", None)
    ]


@pytest.mark.parametrize("state", ["FAILED", "FAILED_SETUP", "FAILED_CONTROLLER", "CANCELLED", "SUCCEEDED"])
def test_terminal_state_only_ends_a_started_task(state):
    assert reconstruct([event(2, state)]).attempts == []
    (run,) = reconstruct([event(2, state), event(1, "RUNNING")]).attempts
    assert run.state == state


def test_attempt_identity_survives_expiration_of_earlier_run():
    recent = [event(4, "FAILED"), event(3, "RUNNING")]
    full = reconstruct(recent + [event(2, "RECOVERING"), event(1, "RUNNING")])
    first, second = full.attempts
    assert first.attempt_id != second.attempt_id
    assert second.attempt_id == reconstruct(recent).attempts[0].attempt_id


def test_recovery_marker_survives_a_missing_start_and_stays_scoped_to_its_task():
    first, second = reconstruct(
        [event(5, "CANCELLED", None), event(4, "RUNNING", 1), event(3, "RUNNING"), event(2, "RECOVERING")]
    ).attempts
    assert first.recovery_at == datetime.fromtimestamp(2, UTC)
    assert second.recovery_at is None


def test_enum_and_offset_timestamp_preserve_code_and_utc_microseconds():
    class Status(Enum):
        RUNNING = "RUNNING"

    (run,) = reconstruct(
        [
            event("2025-01-01T01:02:00.654321+01:00", "ManagedJobStatus.FAILED", code="USER_JOB_FAILURE"),
            event("2025-01-01T01:00:00.123456+01:00", Status.RUNNING),
        ]
    ).attempts
    assert run.start == datetime.fromisoformat("2025-01-01T00:00:00.123456Z")
    assert run.attempt_id == "t0-e20250101T000200654321Z"
    assert run.code == "USER_JOB_FAILURE"


@pytest.mark.parametrize(
    "row",
    [
        event("2025-01-01T00:00:00", "RUNNING"),
        event(None, "RUNNING"),
        event(1, "RUNNING", -1),
        event(1, "RUNNING", False),
    ],
    ids=["naive", "missing-time", "negative-task", "boolean-task"],
)
def test_invalid_events_raise(row):
    with pytest.raises(SkyPilotError):
        reconstruct([row])


@pytest.mark.parametrize("state", ["CANCELLED", "FAILED_CONTROLLER"])
def test_job_end_only_closes_still_running_tasks(state: str) -> None:
    """A job-wide terminal preserves completed tasks and never starts a pending task."""
    history = reconstruct(
        [
            event(6, state, None),
            event(5, "CANCELLING", None),
            event(4, "SUCCEEDED", 0),
            event(3, "PENDING", 3),
            event(2, "RUNNING", 2),
            event(1, "RUNNING", 1),
            event(1, "RUNNING", 0),
        ]
    )
    assert [(a.task_id, a.state) for a in history.attempts] == [(0, "SUCCEEDED"), (1, state), (2, state)]
    assert history.open_runs == {}
    assert not history.leading_ends


def test_cancelling_and_unscoped_recovery_do_not_close_a_run() -> None:
    """Only final job-wide events can end a task without a task ID."""
    history = reconstruct([event(3, "CANCELLING", None), event(2, "RECOVERING", None), event(1, "RUNNING")])
    assert history.attempts == []
    assert history.open_runs == {0: datetime.fromtimestamp(1, UTC)}


def test_job_terminal_without_a_run_does_not_invent_an_attempt() -> None:
    """A provisioning failure needs separate evidence before it becomes eligible."""
    history = reconstruct([event(2, "FAILED_CONTROLLER", None), event(1, "PENDING")])
    assert history.attempts == []
    assert history.open_runs == {}


def test_invalid_status_code_is_rejected() -> None:
    """Reject a malformed reason before it can be published."""
    with pytest.raises(SkyPilotError, match="status code"):
        reconstruct([event(2, "FAILED", code=42), event(1, "RUNNING")])


def test_ambiguous_interval_cannot_be_published() -> None:
    """A single instant does not establish an execution interval."""
    history = reconstruct([event(1, "CANCELLED", None), event(1, "RUNNING")])
    assert history.attempts == []
    assert history.open_runs == {}
    assert history.ambiguous_ends == [datetime.fromtimestamp(1, UTC)]


@pytest.mark.parametrize("state", ["CANCELLED", "FAILED_CONTROLLER"])
def test_job_terminal_does_not_mask_missing_task_history(state: str) -> None:
    """Only scoped task events establish coverage. Job markers close active tasks."""
    history = reconstruct(
        [event(4, state, None), event(3, "RUNNING", 2), event(2, "RUNNING", 0)],
        task_ids={0, 1},
    )
    assert [(a.task_id, a.state) for a in history.attempts] == [(0, state)]
    assert history.missing_tasks == {1}


def test_equal_timestamp_transitions_keep_server_order() -> None:
    """An immediate restart at the previous recovery time creates a distinct attempt."""
    history = reconstruct([event(3, "SUCCEEDED"), event(2, "RUNNING"), event(2, "RECOVERING"), event(1, "RUNNING")])
    assert [a.state for a in history.attempts] == ["RECOVERING", "SUCCEEDED"]
    assert history.attempts[0].end == history.attempts[1].start
