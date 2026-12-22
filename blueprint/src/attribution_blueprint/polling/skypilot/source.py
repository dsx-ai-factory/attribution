# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Discover ended attempts in one SkyPilot workspace and Kubernetes context."""

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta

from loguru import logger

from attribution_blueprint.connectors.execution_contexts.skypilot import SkyPilotClient
from attribution_blueprint.connectors.execution_contexts.skypilot.client import QueueTask, SkyPilotError, utc_time

from .attempts import Attempt, reconstruct

# The queue end time can precede the recorded terminal event.
_QUEUE_OVERLAP = timedelta(minutes=5)


@dataclass(frozen=True)
class DiscoveredAttempt:
    """A closed task attempt and its SkyPilot scope, before placement is resolved."""

    source: str
    job_id: int
    workspace: str
    region: str
    attempt: Attempt

    @property
    def execution_id(self) -> str:
        """Keep a stable identity across repeated polls of the same control plane."""
        return f"{self.source}-{self.job_id}-{self.attempt.attempt_id}"


class SkyPilotSourceAdapter:
    """Discover ended attempts for the polling broker using a scoped SkyPilot client.

    Use a unique source per control plane. Check discovery_incomplete before
    advancing a checkpoint. A job's current node may belong to a later attempt.
    """

    def __init__(self, *, source: str, client: SkyPilotClient) -> None:
        """Use an existing client without contacting the control plane."""
        if not source.strip():
            raise SkyPilotError("SkyPilot source is required")
        self.source = source
        self.client = client
        self.discovery_incomplete = False

    def discover_by_ids(self, ids: list[str]) -> list[DiscoveredAttempt]:
        """Return retained completed attempts for the selected managed jobs."""
        return self._discover(self.client.list_jobs(job_ids=ids))

    def discover_by_time_range(self, start: datetime, end: datetime) -> list[DiscoveredAttempt]:
        """Select endings in [start, end), including earlier submissions.

        Page the scoped queue and skip tasks marked finished more than five
        minutes before start. This assumes bounded queue/event timestamp skew.
        """
        if not isinstance(start, datetime) or not isinstance(end, datetime):
            raise SkyPilotError("Expected two SkyPilot discovery timestamps")
        start, end = utc_time(start), utc_time(end)
        if start >= end:
            raise SkyPilotError("SkyPilot discovery requires start before end")
        # A lower submission bound would drop long-running jobs and retries.
        return self._discover(self.client.list_jobs(submitted_before=end.timestamp()), window=(start, end))

    def _discover(
        self, rows: Iterable[QueueTask], *, window: tuple[datetime, datetime] | None = None
    ) -> list[DiscoveredAttempt]:
        """Read one history per job and filter by the reconstructed attempt end."""

        def in_window(when: datetime) -> bool:
            return window is None or window[0] <= when < window[1]

        self.discovery_incomplete = True
        cutoff = window[0] - _QUEUE_OVERLAP if window else None
        tasks: defaultdict[int, dict[int, QueueTask]] = defaultdict(dict)
        for row in rows:
            if cutoff is not None and row.end_at is not None and row.end_at < cutoff:
                continue
            job_tasks = tasks[row.job_id]
            if job_tasks.setdefault(row.task_id, row) != row:
                raise SkyPilotError("Conflicting SkyPilot queue rows for one task")

        results: list[DiscoveredAttempt] = []
        incomplete = False
        for job, job_tasks in tasks.items():
            history = reconstruct(self.client.get_job_events(job), task_ids=job_tasks.keys())
            # Missing tasks have no timestamp to rule them out of this poll.
            if history.missing_tasks or any(in_window(when) for when in history.leading_ends):
                incomplete = True
            if any(in_window(when) for when in history.ambiguous_ends):
                logger.warning("Skipping SkyPilot job {} with an ambiguous execution interval", job)
                incomplete = True
                continue
            # The queue can report an end before the corresponding event is visible.
            queue_ends = (job_tasks[task_id].end_at for task_id in history.open_runs)
            incomplete = incomplete or any(end_at is not None and in_window(end_at) for end_at in queue_ends)
            for attempt in history.attempts:
                if in_window(attempt.end):
                    results.append(
                        DiscoveredAttempt(self.source, job, self.client.workspace, self.client.region, attempt)
                    )
        self.discovery_incomplete = incomplete
        return results
