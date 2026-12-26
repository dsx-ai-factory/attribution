# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Bind a polling store to one SkyPilot control plane, workspace and region."""

import json
from pathlib import Path

from attribution_blueprint.polling.store import PollingStateError, SQLitePollingStore

from .source import DiscoveredAttempt, PodObservation, SkyPilotSourceAdapter


class SkyPilotPollingStore(SQLitePollingStore[DiscoveredAttempt, PodObservation]):
    """Keep snapshots from separate tasks and control planes isolated."""

    def __init__(self, path: Path, *, source: SkyPilotSourceAdapter) -> None:
        """Bind the SQLite store to the source's SkyPilot control plane, workspace and region."""
        self._identity = (source.source, source.client.workspace, source.client.region)
        super().__init__(
            path,
            scope=json.dumps(("skypilot", *self._identity)),
            attempt_type=DiscoveredAttempt,
            observation_type=PodObservation,
            execution_id=self._attempt_id,
            observation_key=self._task_key,
        )

    def _check_scope(self, item: DiscoveredAttempt | PodObservation) -> None:
        if (item.source, item.workspace, item.region) != self._identity:
            raise PollingStateError("SkyPilot record belongs to another polling scope")

    def _attempt_id(self, run: DiscoveredAttempt) -> str:
        self._check_scope(run)
        return run.execution_id

    def _task_key(self, item: PodObservation | DiscoveredAttempt) -> str:
        self._check_scope(item)
        task_id = item.task_id if isinstance(item, PodObservation) else item.attempt.task_id
        return f"{item.job_id}:{task_id}"

    def observations_for(self, run: DiscoveredAttempt) -> tuple[PodObservation, ...]:
        """Return only snapshots fully inside this execution, including after a restart."""
        samples = self.observations(self._task_key(run))
        return tuple(sample for sample in samples if sample.belongs_to(run))
