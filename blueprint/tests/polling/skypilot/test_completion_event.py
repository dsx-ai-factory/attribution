# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Check SkyPilot completion events against the Kafka execution context adapter."""

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone

import pytest

from attribution_blueprint.connectors.execution_contexts.skypilot.client import SkyPilotError
from attribution_blueprint.kubernetes.placement import PlacedPod
from attribution_blueprint.polling.skypilot import AttemptPlacement, DiscoveredAttempt, build_completion_event
from attribution_blueprint.polling.skypilot.attempts import Attempt, reconstruct
from tests.connectors.execution_contexts.kafka.test_connector import FakeMessage, _make_eca

START = datetime(2026, 1, 1, tzinfo=UTC)
END = START + timedelta(seconds=60, microseconds=123456)
RUN = DiscoveredAttempt("test", 42, "research", "west", Attempt(0, START, END, "FAILED_SETUP", "SETUP_ERROR"), "train")
HEAD = PlacedPod(pod_name="head", pod_uid="a", node_name="cpu", source="prometheus", gpus=0)
WORKER = PlacedPod(pod_name="worker", pod_uid="b", node_name="gpu", source="prometheus", gpus=2)
OTHER = PlacedPod(pod_name="other", pod_uid="c", node_name="gpu", source="prometheus", gpus=4)
PLACEMENT = AttemptPlacement(RUN.execution_id, "cluster", "work", (WORKER, HEAD, OTHER))
EVENT_TYPE = "com.nvidia.skypilot.job.completed.v2"


def test_completion_contains_attempt_metadata_and_one_allocation_per_node() -> None:
    event = json.loads(build_completion_event(RUN, PLACEMENT))
    assert event == {
        "specversion": "1.0",
        "id": "test-42-t0-e20260101T000100123456Z",
        "type": EVENT_TYPE,
        "source": "/attribution/skypilot-broker",
        "subject": "jobs/42",
        "time": "2026-01-01T00:01:00.123456Z",
        "datacontenttype": "application/json",
        "data": {
            "id": RUN.execution_id,
            "job_id": "42",
            "attempt_id": "t0-e20260101T000100123456Z",
            "task_id": "0",
            "scheduler": "skypilot",
            "name": "train",
            "state": "FAILED",
            "skypilot_state": "FAILED_SETUP",
            "reason": "SETUP_ERROR",
            "start_time": "2026-01-01T00:00:00Z",
            "end_time": "2026-01-01T00:01:00.123456Z",
            "namespace": "work",
            "allocations": [
                {"node": "cpu", "cluster": "cluster", "gpus": 0, "replicas": [{"name": "head"}]},
                {"node": "gpu", "cluster": "cluster", "gpus": 6, "replicas": [{"name": "other"}, {"name": "worker"}]},
            ],
        },
    }


def test_replay_preserves_bytes_across_pod_order_and_utc_offsets() -> None:
    zone = timezone(timedelta(hours=-8))
    run = replace(RUN, attempt=replace(RUN.attempt, start=START.astimezone(zone), end=END.astimezone(zone)))
    replay = build_completion_event(run, replace(PLACEMENT, pods=(OTHER, WORKER, HEAD)))
    assert replay == build_completion_event(RUN, PLACEMENT)


def test_kafka_adapter_preserves_setup_failure_and_placement() -> None:
    message = FakeMessage(build_completion_event(RUN, PLACEMENT), 0)
    adapter, _ = _make_eca([message], event_types=[EVENT_TYPE], scheduler="skypilot", workload_type="skypilot")
    (context,) = adapter.discover()
    assert context["event_source"] == "/attribution/skypilot-broker"
    assert context["id"] == context["event_id"] == RUN.execution_id
    assert (context["job_id"], context["task_id"], context["attempt_id"]) == ("42", "0", RUN.attempt.attempt_id)
    assert (context["state"], context["skypilot_state"], context["reason"]) == ("FAILED", "FAILED_SETUP", "SETUP_ERROR")
    assert (context["start_time"], context["end_time"]) == (START, END)
    assert context["pod_nodes"] == {"head": "cpu", "other": "gpu", "worker": "gpu"}
    assert context["gpu_count"] == 6


def test_kafka_adapter_keeps_recoveries_and_concurrent_tasks_distinct_on_replay() -> None:
    history = reconstruct(
        [
            {"task_id": 1, "timestamp": 130, "new_status": "CANCELLED"},
            {"task_id": 0, "timestamp": 130, "new_status": "SUCCEEDED"},
            {"task_id": 0, "timestamp": 120, "new_status": "RUNNING"},
            {"task_id": 0, "timestamp": 110, "new_status": "RECOVERING"},
            {"task_id": 1, "timestamp": 100, "new_status": "RUNNING"},
            {"task_id": 0, "timestamp": 100, "new_status": "RUNNING"},
        ]
    )
    messages = []
    for attempt, pod in zip(history.attempts, (WORKER, HEAD, OTHER), strict=True):
        run = replace(RUN, attempt=attempt)
        payload = build_completion_event(run, replace(PLACEMENT, execution_id=run.execution_id, pods=(pod,)))
        messages.append(FakeMessage(payload, len(messages)))
    messages.append(FakeMessage(messages[0].value(), len(messages)))
    adapter, _ = _make_eca(messages, event_types=[EVENT_TYPE], scheduler="skypilot", workload_type="skypilot")
    contexts = adapter.discover()
    assert [(c["state"], c["pod_nodes"], c["gpu_count"]) for c in contexts] == [
        ("REQUEUED", {"worker": "gpu"}, 2),
        ("COMPLETED", {"head": "cpu"}, 0),
        ("CANCELLED", {"other": "gpu"}, 4),
    ]
    assert len({c["attempt_id"] for c in contexts}) == 3
    assert len({c["event_id"] for c in contexts}) == 3
    assert all(c["id"] == c["event_id"] and c["namespace"] == "work" for c in contexts)


@pytest.mark.parametrize("state", ["FAILED", "FAILED_CONTROLLER", "FAILED_PRECHECKS"])
def test_failure_without_optional_metadata_preserves_the_sky_state(state: str) -> None:
    run = replace(RUN, attempt=replace(RUN.attempt, state=state, code=None), task_name=None)
    data = json.loads(build_completion_event(run, PLACEMENT))["data"]
    assert (data["state"], data["skypilot_state"]) == ("FAILED", state)
    assert "reason" not in data and "name" not in data


@pytest.mark.parametrize(
    "placement",
    [
        None,
        replace(PLACEMENT, pods=()),
        replace(PLACEMENT, pods=(HEAD, dict(WORKER, gpus=None))),
        replace(PLACEMENT, pods=(dict(WORKER, gpus=-1),)),
        replace(PLACEMENT, pods=(dict(WORKER, gpus=True),)),
        replace(PLACEMENT, pods=(dict(WORKER, node_name=" "),)),
        replace(PLACEMENT, pods=(WORKER, dict(OTHER, pod_name="worker"))),
        replace(PLACEMENT, pods=(WORKER, dict(OTHER, pod_uid="b"))),
    ],
    ids=[
        "unresolved",
        "empty",
        "unknown-gpus",
        "negative-gpus",
        "boolean-gpus",
        "blank-node",
        "reused-name",
        "reused-uid",
    ],
)
def test_incomplete_or_ambiguous_placement_leaves_attempt_pending(placement: AttemptPlacement | None) -> None:
    assert build_completion_event(RUN, placement) is None


def test_placement_from_another_attempt_is_rejected() -> None:
    with pytest.raises(SkyPilotError, match="attempt"):
        build_completion_event(RUN, replace(PLACEMENT, execution_id="other"))


@pytest.mark.parametrize(
    "placement", [replace(PLACEMENT, cluster=""), replace(PLACEMENT, namespace=" ")], ids=["cluster", "namespace"]
)
def test_incomplete_telemetry_scope_is_rejected(placement: AttemptPlacement) -> None:
    with pytest.raises(SkyPilotError, match="cluster and namespace"):
        build_completion_event(RUN, placement)


@pytest.mark.parametrize("state", ["RUNNING", "PENDING"])
def test_open_attempt_is_rejected(state: str) -> None:
    with pytest.raises(SkyPilotError, match="state"):
        build_completion_event(replace(RUN, attempt=replace(RUN.attempt, state=state)), PLACEMENT)


@pytest.mark.parametrize(
    "start", [END, END + timedelta(seconds=1), START.replace(tzinfo=None)], ids=["empty", "inverted", "naive"]
)
def test_invalid_interval_is_rejected(start: datetime) -> None:
    with pytest.raises(SkyPilotError, match="time"):
        build_completion_event(replace(RUN, attempt=replace(RUN.attempt, start=start)), PLACEMENT)
