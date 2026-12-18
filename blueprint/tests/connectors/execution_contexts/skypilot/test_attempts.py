# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Check task boundaries independently of SkyPilot API transport."""

from datetime import UTC, datetime
from enum import Enum

import pytest

from attribution_blueprint.connectors.execution_contexts.skypilot.attempts import Attempt, reconstruct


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
        Attempt(0, datetime.fromtimestamp(3, UTC), datetime.fromtimestamp(5, UTC), "RECOVERING", None),
        Attempt(0, datetime.fromtimestamp(8, UTC), datetime.fromtimestamp(9, UTC), "SUCCEEDED", None),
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


def test_start_identity_survives_expiration_of_earlier_run():
    recent = [event(4, "FAILED"), event(3, "RUNNING")]
    full = reconstruct(recent + [event(2, "RECOVERING"), event(1, "RUNNING")])
    first, second = full.attempts
    assert first.attempt_id != second.attempt_id
    assert second.attempt_id == reconstruct(recent).attempts[0].attempt_id


def test_enum_and_offset_timestamp_preserve_code_and_utc_microseconds():
    class Status(Enum):
        RUNNING = "RUNNING"

    (run,) = reconstruct(
        [
            event("2025-01-01T00:02:00Z", "ManagedJobStatus.FAILED", code="USER_JOB_FAILURE"),
            event("2025-01-01T01:00:00.123456+01:00", Status.RUNNING),
        ]
    ).attempts
    assert run.attempt_id == "t0-s20250101T000000123456Z"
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
    with pytest.raises(ValueError):
        reconstruct([row])
