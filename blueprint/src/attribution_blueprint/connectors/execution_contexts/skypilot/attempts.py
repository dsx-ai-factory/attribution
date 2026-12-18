# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Reconstruct task execution intervals from retained SkyPilot status changes."""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum

from .client import numeric_id, utc_time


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


def reconstruct(events: Iterable[Mapping]) -> History:
    """Pair RUNNING with the first recovery or terminal state for each task.

    RUNNING is the managed lifecycle marker and can include setup.
    The API returns newest first. Reverse before sorting to preserve transition
    order for equal timestamps. Job-level markers cannot identify a task.
    """
    history = History()
    seen: set[int] = set()
    rows = [row for row in events if row["task_id"] is not None]
    for row in sorted(reversed(rows), key=lambda event: utc_time(event["timestamp"])):
        task = numeric_id(row["task_id"])
        when = utc_time(row["timestamp"])
        status = row["new_status"]
        state = status.value if isinstance(status, Enum) else str(status).removeprefix("ManagedJobStatus.")
        # A leading end can indicate a RUNNING event lost to retention.
        # Later recovery markers can also occur during provisioning.
        ends_run = state in {"RECOVERING", "SUCCEEDED", "CANCELLED", "FAILED"} or state.startswith("FAILED_")
        if ends_run and task not in seen:
            history.missing_prefix = True
        seen.add(task)
        if state == "RUNNING":
            history.open_runs.setdefault(task, when)
            continue
        if not ends_run:
            continue
        start = history.open_runs.pop(task, None)
        if start is None:
            history.unmatched_ends += 1
            continue
        if when <= start:
            raise ValueError("Ambiguous SkyPilot execution interval")
        history.attempts.append(Attempt(task, start, when, state, row.get("code")))
    return history
