# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Reconstruct task execution intervals from retained SkyPilot status changes."""

from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum

from .client import Row, SkyPilotError, numeric_id, utc_time


@dataclass(frozen=True)
class Attempt:
    """One closed execution interval for a managed task."""

    task_id: int
    start: datetime
    end: datetime
    state: str
    code: str | None

    @property
    def attempt_id(self) -> str:
        """Keep the same key when earlier attempts age out of retained history."""
        return f"t{self.task_id}-s{self.start:%Y%m%dT%H%M%S%fZ}"


@dataclass
class History:
    """Separate observed attempts from open runs and unmatched status changes."""

    attempts: list[Attempt] = field(default_factory=list)
    open_runs: dict[int, datetime] = field(default_factory=dict)
    unmatched_ends: int = 0
    missing_prefix: bool = False

    def close_run(self, task: int, when: datetime, state: str, code: str | None) -> None:
        """Pair an end marker with an open execution of the same task."""
        start = self.open_runs.pop(task, None)
        if start is None:
            self.unmatched_ends += 1
            return
        if when <= start:
            raise SkyPilotError("Ambiguous SkyPilot execution interval")
        self.attempts.append(Attempt(task, start, when, state, code))


def reconstruct(events: Iterable[Row]) -> History:
    """Pair RUNNING with the first recovery or terminal state for each task.

    Managed RUNNING can include setup. SkyPilot may finalize all outstanding
    tasks with a single job-level cancellation or controller failure.
    """
    history = History()
    seen: set[int] = set()
    # The API returns newest first. Reverse to break timestamp ties in transition order.
    for row in sorted(reversed(list(events)), key=lambda event: utc_time(event["timestamp"])):
        when = utc_time(row["timestamp"])
        status = row["new_status"]
        state = status.value if isinstance(status, Enum) else str(status).removeprefix("ManagedJobStatus.")
        code = row.get("code")
        if code is not None and not isinstance(code, str):
            raise SkyPilotError("Expected a SkyPilot status code string")
        if row["task_id"] is None:
            if state in {"CANCELLED", "FAILED_CONTROLLER"}:
                for task in list(history.open_runs):
                    history.close_run(task, when, state, code)
            continue

        task = numeric_id(row["task_id"])
        if state == "RUNNING":
            history.open_runs.setdefault(task, when)
        elif state in {"RECOVERING", "SUCCEEDED", "CANCELLED", "FAILED"} or state.startswith("FAILED_"):
            # A leading end can indicate a RUNNING event lost to retention.
            # Later recovery markers can also occur during provisioning.
            if task not in seen:
                history.missing_prefix = True
            history.close_run(task, when, state, code)
        seen.add(task)
    return history
