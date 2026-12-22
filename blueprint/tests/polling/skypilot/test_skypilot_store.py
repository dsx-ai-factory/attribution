# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Recover SkyPilot placement evidence after a poller restart."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock

import pytest

from attribution_blueprint.connectors.execution_contexts.skypilot.client import LivePlacement, QueueTask, SkyPilotClient
from attribution_blueprint.polling import DiscoveryBatch, Poller
from attribution_blueprint.polling.skypilot import SkyPilotSourceAdapter
from attribution_blueprint.polling.skypilot.store import SkyPilotPollingStore
from attribution_blueprint.polling.store import PollingStateError

START = datetime(2026, 1, 1, tzinfo=UTC)
STEP = timedelta(seconds=30)


def live_task(when: datetime) -> QueueTask:
    placement = LivePlacement(when, when, "cluster", (("head", "head.work.svc.cluster.local"),))
    return QueueTask(42, 0, None, placement=placement)


def test_restart_recovers_late_cancellation_without_requeuing_acknowledged_job(tmp_path: Path) -> None:
    """A partial scan can deliver healthy jobs while the checkpoint waits for a missing event."""
    path = tmp_path / "broker.db"
    client = Mock(spec=SkyPilotClient, workspace="research", region="west")
    source = SkyPilotSourceAdapter(source="test", client=client)
    end = START + STEP
    client.list_jobs.return_value = [QueueTask(42, 0, end), QueueTask(43, 0, end)]
    running = dict(task_id=0, timestamp=START, new_status="RUNNING")
    succeeded = dict(task_id=0, timestamp=end, new_status="SUCCEEDED")
    cancelled = dict(task_id=None, timestamp=end, new_status="CANCELLED")
    client.get_job_events.side_effect = [[running], [succeeded, running], [cancelled, running], [succeeded, running]]

    store = SkyPilotPollingStore(path, source=source)
    Poller(source=source, start=START, interval=STEP, commit=store.commit).poll_once(START + 2 * STEP)
    (healthy,) = store.pending()
    assert healthy.run.job_id == 43
    store.prepare(healthy.execution_id, b"event")
    store.acknowledge(healthy.execution_id, b"event")

    resumed = SkyPilotPollingStore(path, source=source)
    assert resumed.discovery_incomplete() and resumed.checkpoint() == START
    poller = Poller(source=source, start=START, interval=STEP, checkpoint=resumed.checkpoint(), commit=resumed.commit)
    poller.poll_once(START + 3 * STEP)
    (late,) = resumed.pending()
    assert (late.run.job_id, late.run.attempt.state) == (42, "CANCELLED")
    assert not resumed.discovery_incomplete()
    assert resumed.checkpoint() == START + 3 * STEP


def test_recovered_task_preserves_distinct_placements_and_replay_identity(tmp_path: Path) -> None:
    path = tmp_path / "broker.db"
    client = Mock(spec=SkyPilotClient, workspace="research", region="west")
    source = SkyPilotSourceAdapter(source="test", client=client)
    first = live_task(START + STEP)
    second = live_task(START + 3 * STEP)
    client.list_jobs.side_effect = [[first], [second], [QueueTask(42, 0, START + 4 * STEP)]]
    events = [
        dict(task_id=0, timestamp=START + 4 * STEP, new_status="SUCCEEDED"),
        dict(task_id=0, timestamp=START + 2 * STEP, new_status="RUNNING"),
        dict(task_id=0, timestamp=START + 2 * STEP, new_status="RECOVERING"),
        dict(task_id=0, timestamp=START, new_status="RUNNING"),
    ]
    client.get_job_events.side_effect = [events[3:], events[1:], events]
    for tick in (1, 3, 5):
        state = SkyPilotPollingStore(path, source=source)
        poller = Poller(source=source, start=START, interval=STEP, checkpoint=state.checkpoint(), commit=state.commit)
        poller.poll_once(START + tick * STEP)

    state = SkyPilotPollingStore(path, source=source)
    before, after = state.pending()
    assert before.execution_id != after.execution_id
    assert before.run.attempt.state == "RECOVERING"
    assert after.run.attempt.state == "SUCCEEDED"
    (early,) = state.observations_for(before.run)
    (late,) = state.observations_for(after.run)
    assert early.placement == first.placement
    assert late.placement == second.placement
    assert not state.observations_for(replace(before.run, job_id=43))
    assert not state.observations_for(replace(before.run, attempt=replace(before.run.attempt, task_id=1)))

    # A later read can lose the earliest RUNNING marker to retention.
    shorter = replace(before.run, attempt=replace(before.run.attempt, start=START + STEP))
    state.commit(DiscoveryBatch((shorter,), (early,), complete=True), START + 5 * STEP)
    assert state.pending() == [before, after]
    assert state.observations_for(before.run) == (early,)

    foreign = SkyPilotPollingStore(path, source=SkyPilotSourceAdapter(source="other", client=client))
    with pytest.raises(PollingStateError, match="scope"):
        foreign.commit(DiscoveryBatch((before.run,), (), complete=True), START + STEP)
    assert foreign.checkpoint() is None
    assert not foreign.pending()
