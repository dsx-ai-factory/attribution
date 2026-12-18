# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Discover ended attempts in one SkyPilot workspace and Kubernetes context."""

from collections import defaultdict
from collections.abc import Iterable
from datetime import datetime, timedelta
from typing import NotRequired

from attribution_blueprint.types import ExecutionContext

from .attempts import Attempt, reconstruct
from .client import QueueTask, Request, SkyPilotClient, SkyPilotError, utc_time

# The queue end time can precede the recorded terminal event.
_QUEUE_OVERLAP = timedelta(minutes=5)


class SkyPilotContext(ExecutionContext):
    """An attempt awaiting historical placement resolution before publication."""

    task_id: str
    workspace: str
    region: str
    scheduler_reason: NotRequired[str]


class SkyPilotExecutionContextAdapter:
    """Read managed job histories through the configured SkyPilot SDK session.

    Use a unique source per control plane. Scope by exact workspace display
    name and Kubernetes context. Nodes stay empty until resolved per attempt.
    """

    def __init__(
        self,
        *,
        source: str,
        workspace: str,
        region: str,
        request: Request | None = None,
    ) -> None:
        """Configure a scope without contacting the control plane."""
        if not source.strip():
            raise SkyPilotError("SkyPilot source is required")
        self.source = source
        self.client = SkyPilotClient(workspace=workspace, region=region, request=request)
        self.discovery_incomplete = False

    def discover(self) -> list[ExecutionContext]:
        """Require an explicit job selector or time range."""
        self.discovery_incomplete = False
        return []

    def discover_by_ids(self, ids: list[str]) -> list[ExecutionContext]:
        """Return retained completed attempts for the selected managed jobs."""
        return self._discover(self.client.list_jobs(job_ids=ids))

    def discover_by_time_range(
        self, start: datetime, end: datetime, nodelist: list[str] | None = None
    ) -> list[ExecutionContext]:
        """Select endings in [start, end), including earlier submissions.

        Page the scoped queue and skip tasks marked finished more than five
        minutes before start. This assumes bounded queue/event timestamp skew.
        """
        if nodelist:
            raise SkyPilotError("SkyPilot node filtering requires historical placement")
        if not isinstance(start, datetime) or not isinstance(end, datetime):
            raise SkyPilotError("Expected two SkyPilot discovery timestamps")
        start, end = utc_time(start), utc_time(end)
        if start >= end:
            raise SkyPilotError("SkyPilot discovery requires start before end")
        # A lower submission bound would drop long-running jobs and retries.
        return self._discover(self.client.list_jobs(submitted_before=end.timestamp()), window=(start, end))

    def _discover(
        self, rows: Iterable[QueueTask], *, window: tuple[datetime, datetime] | None = None
    ) -> list[ExecutionContext]:
        """Read one history per job and filter by the reconstructed attempt end."""
        self.discovery_incomplete = True
        cutoff = window[0] - _QUEUE_OVERLAP if window else None
        tasks: defaultdict[int, set[int]] = defaultdict(set)
        for row in rows:
            if cutoff is not None and row.end_at is not None and row.end_at < cutoff:
                continue
            tasks[row.job_id].add(row.task_id)

        contexts: list[ExecutionContext] = []
        incomplete = False
        for job, task_ids in tasks.items():
            history = reconstruct(self.client.get_job_events(job), task_ids=task_ids)
            incomplete |= history.incomplete
            for attempt in history.attempts:
                if window is None or window[0] <= attempt.end < window[1]:
                    contexts.append(self._context(job, attempt))
        self.discovery_incomplete = incomplete
        return contexts

    def _context(self, job: int, attempt: Attempt) -> SkyPilotContext:
        context = SkyPilotContext(
            id=f"{self.source}-{job}-{attempt.attempt_id}",
            scheduler="skypilot",
            job_id=str(job),
            task_id=str(attempt.task_id),
            attempt_id=attempt.attempt_id,
            workspace=self.client.workspace,
            region=self.client.region,
            state=attempt.state,
            start_time=attempt.start,
            end_time=attempt.end,
            # A recovered task's current queue row may describe a later run.
            nodes=[],
        )
        if attempt.code:
            context["scheduler_reason"] = attempt.code
        return context
