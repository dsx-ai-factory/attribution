# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Reconstruct task execution intervals from retained SkyPilot status changes."""

from collections.abc import Iterable, Set
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum

from attribution_blueprint.connectors.execution_contexts.skypilot.client import Row, SkyPilotError, numeric_id, utc_time


@dataclass(frozen=True)
class Attempt:
    """One closed execution interval for a managed task."""

    task_id: int
    start: datetime
    end: datetime
    state: str
    code: str | None
    recovery_at: datetime | None = None

    @property
    def attempt_id(self) -> str:
        """Identify a closed attempt by its task and unique UTC end time.

        A controller can repeat RUNNING. Retention can move the first visible
        marker forward while the same closing event remains available.
        """
        return f"t{self.task_id}-e{self.end:%Y%m%dT%H%M%S%fZ}"


@dataclass
class History:
    """Separate observed attempts from open runs and unmatched status changes."""

    attempts: list[Attempt] = field(default_factory=list)
    open_runs: dict[int, datetime] = field(default_factory=dict)
    unmatched_ends: int = 0
    leading_ends: list[datetime] = field(default_factory=list)
    ambiguous_ends: list[datetime] = field(default_factory=list)
    missing_tasks: set[int] = field(default_factory=set)
    _recoveries: dict[int, datetime] = field(default_factory=dict)

    def close_run(self, task: int, when: datetime, state: str, code: str | None) -> None:
        """Pair an end marker with an open execution of the same task."""
        start = self.open_runs.pop(task, None)
        if start is None:
            # The previous start may have expired. Later markers can arrive
            # after the replacement pod exists, so keep the first boundary.
            if state == "RECOVERING":
                self._recoveries.setdefault(task, when)
            self.unmatched_ends += 1
            return
        if when <= start:
            # Keep validating later events, but never publish a zero-length run.
            self.ambiguous_ends.append(when)
            return
        self.attempts.append(Attempt(task, start, when, state, code, self._recoveries.get(task)))
        if state == "RECOVERING":
            self._recoveries[task] = when


def _timeline(events: Iterable[Row], task_ids: Set[int] | None) -> list[tuple[datetime, int | None, Row]]:
    """Keep job-wide markers and selected tasks, oldest first even for tied timestamps."""
    timeline = []
    for row in events:
        task = None if row["task_id"] is None else numeric_id(row["task_id"])
        if task is None or task_ids is None or task in task_ids:
            timeline.append((utc_time(row["timestamp"]), task, row))
    # SkyPilot returns newest first. Preserve the transition order for ties.
    timeline.reverse()
    timeline.sort(key=lambda item: item[0])
    return timeline


def reconstruct(events: Iterable[Row], *, task_ids: Set[int] | None = None) -> History:
    """Pair RUNNING with the first recovery or terminal state for each task.

    Managed RUNNING can include setup. SkyPilot may finalize all outstanding
    tasks with a single job-level cancellation or controller failure.
    """
    history = History()
    seen: set[int] = set()
    for when, task, row in _timeline(events, task_ids):
        status = row["new_status"]
        state = status.value if isinstance(status, Enum) else str(status).removeprefix("ManagedJobStatus.")
        code = row.get("code")
        if code is not None and not isinstance(code, str):
            raise SkyPilotError("Expected a SkyPilot status code string")
        if task is None:
            if state in {"CANCELLED", "FAILED_CONTROLLER"}:
                for active in list(history.open_runs):
                    history.close_run(active, when, state, code)
            continue

        if state == "RUNNING":
            history.open_runs.setdefault(task, when)
        elif state in {"RECOVERING", "SUCCEEDED", "CANCELLED", "FAILED"} or state.startswith("FAILED_"):
            # A leading end can indicate a RUNNING event lost to retention.
            # Later recovery markers can also occur during provisioning.
            if task not in seen:
                history.leading_ends.append(when)
            history.close_run(task, when, state, code)
        seen.add(task)
    if task_ids is not None:
        history.missing_tasks = set(task_ids) - seen
    return history
