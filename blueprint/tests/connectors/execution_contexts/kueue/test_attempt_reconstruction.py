# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import sqlite3
from copy import deepcopy
from datetime import datetime, timezone
from unittest.mock import MagicMock

import pytest

from attribution_blueprint.connectors.execution_contexts.kueue.attempts import (
    WorkloadAttempt,
    attempts_from_live_resources,
    attempts_from_workload_history,
    merge_attempts,
)
from attribution_blueprint.connectors.execution_contexts.kueue.connector import (
    KueueExecutionContextAdapter,
    _AttemptEvidence,
    _context_from_attempt_evidence,
    _jobs_for_workload,
)
from attribution_blueprint.connectors.outputs.sqlite import SQLiteOutput
from attribution_blueprint.kubernetes.daemon.client import KubernetesDaemonClient
from attribution_blueprint.kubernetes.daemon.health import HealthState
from attribution_blueprint.kubernetes.daemon.models import (
    OwnerReference,
    PlacementRecord,
    ResourceIdentity,
    ResourceSnapshot,
)
from attribution_blueprint.kubernetes.daemon.server import serve_api
from attribution_blueprint.kubernetes.daemon.sqlite_store import SQLitePlacementStore
from attribution_blueprint.orchestrator import AttributionOrchestrator

_RESTART_LABEL = "jobset.sigs.k8s.io/restart-attempt"


def _context_from_live_resources(workload: dict, pods: list[dict], now: datetime) -> dict:
    """Build one admitted context via the real evidence builder, the same
    one `discover_by_ids`/`discover_by_time_range`/`_finalize` use for live
    discovery."""
    jobs = _jobs_for_workload(workload, {})
    attempt = attempts_from_live_resources(workload, pods, jobs, now=now)[-1]
    evidence = _AttemptEvidence(
        attempt=attempt,
        workload=workload,
        pods={uid: pod for pod in pods if (uid := (pod.get("metadata") or {}).get("uid")) and uid in attempt.pod_uids},
        jobs={uid: job for job in jobs if (uid := (job.get("metadata") or {}).get("uid")) and uid in attempt.job_uids},
    )
    return _context_from_attempt_evidence(evidence)


def _context_from_history_attempt(
    attempt: WorkloadAttempt,
    placements: list[PlacementRecord],
    coverage: dict,
) -> dict:
    """Build one retained context via the real evidence builder, the same
    one `_evidence_from_histories`/`_combine_attempt_evidence` feed into for
    retained-history discovery."""
    return _context_from_attempt_evidence(
        _AttemptEvidence(
            attempt=attempt,
            placements={
                placement.pod_uid: placement for placement in placements if placement.pod_uid in attempt.pod_uids
            },
            retained_coverage=[coverage],
        )
    )


def test_attempt_id_preserves_existing_canonical_hash():
    timestamp = datetime(2026, 10, 14, tzinfo=timezone.utc)
    attempt = WorkloadAttempt(
        workload_uid="workload-uid",
        namespace="team-a",
        workload_name="training",
        owner_kind="Job",
        admission_key="admission-1",
        restart_attempt="2",
        start_time=timestamp,
        end_time=timestamp,
        terminal=None,
        open=False,
        boundary_resolved=True,
        pod_uids=frozenset(),
    )

    assert attempt.attempt_id == "kueue:v1:workload-uid:249ca67a73b47645"


def _owner(kind: str, name: str, uid: str) -> OwnerReference:
    return OwnerReference(
        api_version=("jobset.x-k8s.io/v1alpha2" if kind == "JobSet" else "batch/v1"),
        kind=kind,
        name=name,
        uid=uid,
        controller=True,
    )


def _snapshot(
    *,
    kind: str,
    name: str,
    uid: str,
    resource_version: str,
    observed_at: str,
    owners: tuple[OwnerReference, ...] = (),
    status: dict | None = None,
    restart_attempt: str | None = None,
    event_type: str = "MODIFIED",
) -> ResourceSnapshot:
    selected_metadata = {"labels": {_RESTART_LABEL: restart_attempt}} if restart_attempt is not None else None
    return ResourceSnapshot(
        cluster_id="cluster-a",
        api_version={
            "JobSet": "jobset.x-k8s.io/v1alpha2",
            "Job": "batch/v1",
            "Pod": "v1",
            "Workload": "kueue.x-k8s.io/v1beta1",
        }[kind],
        kind=kind,
        namespace="team-a",
        name=name,
        uid=uid,
        resource_version=resource_version,
        event_type=event_type,
        observed_at=observed_at,
        owner_references=owners,
        selected_metadata=selected_metadata,
        status=status,
    )


def _placement(
    pod_uid: str,
    node_name: str,
    *,
    node_failure_reason: str | None = None,
    scheduled_at: str | None = None,
    owner_references: tuple[ResourceIdentity, ...] = (),
) -> PlacementRecord:
    return PlacementRecord(
        namespace="team-a",
        pod_name=f"{pod_uid}-pod",
        pod_uid=pod_uid,
        node_name=node_name,
        observed_at="2026-10-14T10:05:00Z",
        scheduled_at=scheduled_at,
        node_failure_reason=node_failure_reason,
        owner_references=owner_references,
    )


def _condition(
    condition_type: str,
    transition: str,
    *,
    reason: str | None = None,
) -> dict:
    condition = {
        "type": condition_type,
        "status": "True",
        "lastTransitionTime": transition,
    }
    if reason:
        condition["reason"] = reason
    return condition


def _workload_history_snapshot(
    resource_version: str,
    observed_at: str,
    conditions: list[dict],
    *,
    owner_references: list[dict] | None = None,
) -> dict:
    return {
        "apiVersion": "kueue.x-k8s.io/v1beta1",
        "kind": "Workload",
        "metadata": {
            "namespace": "team-a",
            "name": "training-workload",
            "uid": "workload-uid",
            "resourceVersion": resource_version,
            "ownerReferences": owner_references or [],
        },
        "eventType": "MODIFIED",
        "observedAt": observed_at,
        "status": {"conditions": conditions},
    }


def _capture(store: SQLitePlacementStore, snapshot: ResourceSnapshot) -> None:
    store.capture_snapshot(
        snapshot,
        source_name=f"{snapshot.kind.lower()}s",
        placement=None,
        advance_checkpoint=False,
    )


def _seed_jobset_retry_history(store: SQLitePlacementStore) -> None:
    jobset_owner = _owner("JobSet", "training", "jobset-uid")
    job0_owner = _owner("Job", "training-workers-0", "job-uid-0")
    job1_owner = _owner("Job", "training-workers-1", "job-uid-1")
    snapshots = [
        _snapshot(
            kind="JobSet",
            name="training",
            uid="jobset-uid",
            resource_version="1",
            observed_at="2026-10-14T09:59:00Z",
        ),
        _snapshot(
            kind="Workload",
            name="training-workload",
            uid="workload-uid",
            resource_version="2",
            observed_at="2026-10-14T10:00:00Z",
            owners=(jobset_owner,),
            status={"conditions": [_condition("Admitted", "2026-10-14T10:00:00Z")]},
        ),
        _snapshot(
            kind="Job",
            name="training-workers-0",
            uid="job-uid-0",
            resource_version="3",
            observed_at="2026-10-14T10:00:00Z",
            owners=(jobset_owner,),
            restart_attempt="0",
            status={
                "startTime": "2026-10-14T10:00:00Z",
                "conditions": [
                    _condition(
                        "Failed",
                        "2026-10-14T10:31:00Z",
                        reason="BackoffLimitExceeded",
                    )
                ],
            },
        ),
        _snapshot(
            kind="Pod",
            name="training-workers-0-pod",
            uid="pod-uid-0",
            resource_version="4",
            observed_at="2026-10-14T10:01:00Z",
            owners=(job0_owner,),
            restart_attempt="0",
            status={"startTime": "2026-10-14T10:01:00Z"},
        ),
        _snapshot(
            kind="JobSet",
            name="training",
            uid="jobset-uid",
            resource_version="4",
            observed_at="2026-10-14T10:31:00Z",
            status={
                "restarts": 1,
                "conditions": [
                    _condition(
                        "RestartingJobSet",
                        "2026-10-14T10:31:00Z",
                        reason="DefaultFailurePolicy",
                    )
                ],
            },
        ),
        _snapshot(
            kind="Job",
            name="training-workers-1",
            uid="job-uid-1",
            resource_version="5",
            observed_at="2026-10-14T10:31:00Z",
            owners=(jobset_owner,),
            restart_attempt="1",
            status={
                "startTime": "2026-10-14T10:31:00Z",
                "conditions": [_condition("Complete", "2026-10-14T11:00:00Z")],
            },
        ),
        _snapshot(
            kind="Pod",
            name="training-workers-1-pod",
            uid="pod-uid-1",
            resource_version="6",
            observed_at="2026-10-14T10:32:00Z",
            owners=(job1_owner,),
            restart_attempt="1",
            status={"startTime": "2026-10-14T10:32:00Z"},
        ),
        _snapshot(
            kind="Workload",
            name="training-workload",
            uid="workload-uid",
            resource_version="7",
            observed_at="2026-10-14T11:00:00Z",
            owners=(jobset_owner,),
            status={
                "conditions": [
                    _condition(
                        "Finished",
                        "2026-10-14T11:00:00Z",
                        reason="Succeeded",
                    )
                ]
            },
            event_type="DELETED",
        ),
    ]
    for snapshot in snapshots:
        _capture(store, snapshot)

    workload = ResourceIdentity(
        "kueue.x-k8s.io/v1beta1",
        "Workload",
        "team-a",
        "training-workload",
        "workload-uid",
    )
    for pod_name, pod_uid, node_name, observed_at in (
        (
            "training-workers-0-pod",
            "pod-uid-0",
            "node-a",
            "2026-10-14T10:01:00Z",
        ),
        (
            "training-workers-1-pod",
            "pod-uid-1",
            "node-b",
            "2026-10-14T10:32:00Z",
        ),
    ):
        store.create(
            PlacementRecord(
                namespace="team-a",
                pod_name=pod_name,
                pod_uid=pod_uid,
                node_name=node_name,
                observed_at=observed_at,
                scheduled_at=observed_at,
                associated_resources=(workload,),
            )
        )


def test_retained_jobset_retries_flow_as_distinct_execution_contexts(
    tmp_path,
    mocker,
):
    path = tmp_path / "placements.db"
    store = SQLitePlacementStore(str(path))
    _seed_jobset_retry_history(store)
    # Reopen the same database to exercise daemon restart durability.
    store = SQLitePlacementStore(str(path))
    server = serve_api(
        HealthState(),
        store,
        0,
        "team-a",
        cluster_id="cluster-a",
    )
    try:
        client = KubernetesDaemonClient(f"http://127.0.0.1:{server.server_port}")
        adapter = KueueExecutionContextAdapter(
            namespace="team-a",
            placement_records_enabled=True,
            placement_reader=client,
        )
        live_lookup = mocker.patch.object(
            adapter._kubernetes,
            "get_one",
            return_value=None,
        )
        live_list = mocker.patch.object(
            adapter._kubernetes,
            "list",
            return_value=[],
        )
        contexts = adapter.discover_by_ids(["training-workload"])
        replayed = adapter.discover_by_ids(["training-workload"])
        assert live_lookup.call_count == 2
        ranged = adapter.discover_by_time_range(
            datetime(2026, 10, 14, 9, 59, tzinfo=timezone.utc),
            datetime(2026, 10, 14, 11, 1, tzinfo=timezone.utc),
        )
        node_a_only = adapter.discover_by_time_range(
            datetime(2026, 10, 14, 9, 59, tzinfo=timezone.utc),
            datetime(2026, 10, 14, 11, 1, tzinfo=timezone.utc),
            nodelist=["node-a"],
        )
        outside = adapter.discover_by_time_range(
            datetime(2026, 10, 15, tzinfo=timezone.utc),
            datetime(2026, 10, 16, tzinfo=timezone.utc),
        )
        assert live_list.call_count == 3
        history = client.find_histories(
            "team-a",
            "Workload",
            name="training-workload",
        )[0]
        late_history = deepcopy(history)
        late_history["snapshots"].reverse()
        late_reconstruction = attempts_from_workload_history(
            late_history,
            now=datetime(2026, 10, 14, 12, 0, tzinfo=timezone.utc),
            workload_name="training-workload",
        )
    finally:
        server.shutdown()
        server.server_close()

    assert len(contexts) == 2
    assert [context["attempt_id"] for context in ranged] == [context["attempt_id"] for context in contexts]
    assert [context["attempt_id"] for context in node_a_only] == [contexts[0]["attempt_id"]]
    assert outside == []
    assert [context["attempt_id"] for context in replayed] == [context["attempt_id"] for context in contexts]
    assert [attempt.attempt_id for attempt in late_reconstruction] == [context["attempt_id"] for context in contexts]
    assert contexts[0]["workload_uid"] == "workload-uid"
    assert contexts[0]["attempt_id"].startswith("kueue:v1:workload-uid:")
    assert contexts[0]["start_time"] == datetime(
        2026,
        10,
        14,
        10,
        0,
        tzinfo=timezone.utc,
    )
    assert contexts[0]["end_time"] == datetime(
        2026,
        10,
        14,
        10,
        31,
        tzinfo=timezone.utc,
    )
    assert contexts[0]["state"] == "FAILED"
    assert contexts[0]["nodes"] == ["node-a"]
    assert contexts[1]["start_time"] == datetime(
        2026,
        10,
        14,
        10,
        31,
        tzinfo=timezone.utc,
    )
    assert contexts[1]["end_time"] == datetime(
        2026,
        10,
        14,
        11,
        0,
        tzinfo=timezone.utc,
    )
    assert contexts[1]["state"] == "COMPLETED"
    assert contexts[1]["nodes"] == ["node-b"]
    assert all(context["history_complete"] is False for context in contexts)

    attribution = MagicMock()
    attribution.create_attributor.side_effect = lambda info: f"attr-{info.workload.id}"
    attribution.get_attribution.return_value = {"verdict": {"attribution_outcome": "Fail User"}}
    attribution.delete_attributor.return_value = None
    output = MagicMock()
    output.close.return_value = None
    pipeline = AttributionOrchestrator(
        execution_context_adapters=[adapter],
        log_connectors=[],
        metrics_connectors=[],
        attribution=attribution,
        outputs=[output],
    )
    mocker.patch.object(
        adapter,
        "discover_by_ids",
        return_value=contexts,
    )

    results = pipeline.analyze(ids=["training-workload"])

    assert len(results) == 2
    assert attribution.create_attributor.call_count == 2
    assert output.write.call_count == 2


def test_requeued_workload_preserves_preemption_while_waiting_for_readmission():
    history = {
        "namespace": "team-a",
        "snapshots": [
            _workload_history_snapshot(
                "1",
                "2026-10-14T10:00:00Z",
                [_condition("Admitted", "2026-10-14T10:00:00Z")],
            ),
            _workload_history_snapshot(
                "2",
                "2026-10-14T10:31:00Z",
                [
                    _condition(
                        "Evicted",
                        "2026-10-14T10:30:00Z",
                        reason="Preempted",
                    ),
                    _condition("Requeued", "2026-10-14T10:31:00Z"),
                ],
            ),
        ],
    }

    [attempt] = attempts_from_workload_history(
        history,
        now=datetime(2026, 10, 14, 12, 0, tzinfo=timezone.utc),
        workload_name="training-workload",
    )
    context = _context_from_history_attempt(attempt, [], {})

    assert context["state"] == "PREEMPTED"
    assert context["end_time"] == datetime(
        2026,
        10,
        14,
        10,
        30,
        tzinfo=timezone.utc,
    )


def test_scheduler_readmission_creates_a_new_attempt():
    owner_reference = {
        "apiVersion": "jobset.x-k8s.io/v1alpha2",
        "kind": "JobSet",
        "name": "training",
        "uid": "jobset-uid",
        "controller": True,
    }

    history = {
        "namespace": "team-a",
        "snapshots": [
            _workload_history_snapshot(
                "1",
                "2026-10-14T10:00:00Z",
                [_condition("Admitted", "2026-10-14T10:00:00Z")],
                owner_references=[owner_reference],
            ),
            _workload_history_snapshot(
                "2",
                "2026-10-14T10:30:00Z",
                [
                    _condition(
                        "Evicted",
                        "2026-10-14T10:30:00Z",
                        reason="Preempted",
                    ),
                    _condition("Requeued", "2026-10-14T10:31:00Z"),
                ],
                owner_references=[owner_reference],
            ),
            _workload_history_snapshot(
                "3",
                "2026-10-14T11:00:00Z",
                [_condition("Admitted", "2026-10-14T11:00:00Z")],
                owner_references=[owner_reference],
            ),
            _workload_history_snapshot(
                "4",
                "2026-10-14T12:00:00Z",
                [
                    _condition(
                        "Finished",
                        "2026-10-14T12:00:00Z",
                        reason="Succeeded",
                    )
                ],
                owner_references=[owner_reference],
            ),
        ],
    }

    attempts = attempts_from_workload_history(
        history,
        now=datetime(2026, 10, 14, 13, 0, tzinfo=timezone.utc),
        workload_name="training-workload",
    )
    contexts = [
        _context_from_history_attempt(
            attempt,
            [],
            {},
        )
        for attempt in attempts
    ]
    adapter = KueueExecutionContextAdapter(
        placement_records_enabled=True,
        placement_reader=MagicMock(),
    )
    retained_evidence = adapter._evidence_from_histories(
        [history],
        workload_name="training-workload",
    )

    assert len(contexts) == 2
    assert retained_evidence[0].placements is retained_evidence[1].placements
    assert contexts[0]["attempt_id"] != contexts[1]["attempt_id"]
    assert contexts[0]["state"] == "PREEMPTED"
    assert contexts[0]["start_time"] == datetime(
        2026,
        10,
        14,
        10,
        0,
        tzinfo=timezone.utc,
    )
    assert contexts[0]["end_time"] == datetime(
        2026,
        10,
        14,
        10,
        30,
        tzinfo=timezone.utc,
    )
    assert contexts[1]["state"] == "COMPLETED"

    assert contexts[1]["start_time"] == datetime(
        2026,
        10,
        14,
        11,
        0,
        tzinfo=timezone.utc,
    )

    coverage = {
        "sources": [
            {
                "sourceName": source_name,
                "coverageStartedAt": "2026-10-14T09:00:00Z",
                "checkpointedAt": "2026-10-14T13:00:00Z",
            }
            for source_name in (
                "kueue-workloads",
                "jobsets",
                "jobs",
                "pods",
            )
        ],
        "gaps": [],
        "disabledWatches": {},
    }
    complete_context = _context_from_history_attempt(
        attempts[0],
        [],
        coverage,
    )
    assert complete_context["history_complete"] is True

    coverage["gaps"] = [
        {
            "sourceName": "pods",
            "startedAt": "2026-10-14T10:10:00Z",
            "recoveredAt": "2026-10-14T10:20:00Z",
        }
    ]
    partial_context = _context_from_history_attempt(
        attempts[0],
        [],
        coverage,
    )
    assert partial_context["history_complete"] is False


@pytest.mark.parametrize(
    ("restart_attempt", "expected_start"),
    [
        (
            "0",
            datetime(2026, 10, 14, 10, 0, tzinfo=timezone.utc),
        ),
        (
            "2",
            datetime(2026, 10, 14, 10, 2, tzinfo=timezone.utc),
        ),
    ],
    ids=["initial-generation-zero", "missing-earlier-generations"],
)
def test_initial_jobset_generation_start_is_anchored_conservatively(
    restart_attempt,
    expected_start,
):
    history = {
        "snapshots": [
            _workload_history_snapshot(
                "1",
                "2026-10-14T10:00:00Z",
                [_condition("Admitted", "2026-10-14T10:00:00Z")],
            ),
            {
                "kind": "Pod",
                "metadata": {"uid": "pod-uid"},
                "selectedMetadata": {
                    "labels": {_RESTART_LABEL: restart_attempt},
                },
                "observedAt": "2026-10-14T10:02:00Z",
                "status": {"startTime": "2026-10-14T10:02:00Z"},
            },
        ]
    }

    [attempt] = attempts_from_workload_history(
        history,
        now=datetime(2026, 10, 14, 11, 0, tzinfo=timezone.utc),
        workload_name="training-workload",
    )

    assert attempt.restart_attempt == restart_attempt
    assert attempt.start_time == expected_start


def test_jobset_restart_generation_carries_across_readmission():
    owner_reference = {
        "apiVersion": "jobset.x-k8s.io/v1alpha2",
        "kind": "JobSet",
        "name": "training",
        "uid": "jobset-uid",
        "controller": True,
    }

    def workload_snapshot(
        resource_version: str,
        observed_at: str,
        conditions: list[dict],
    ) -> dict:
        return {
            "kind": "Workload",
            "metadata": {
                "namespace": "team-a",
                "name": "training-workload",
                "uid": "workload-uid",
                "ownerReferences": [owner_reference],
            },
            "resourceVersion": resource_version,
            "observedAt": observed_at,
            "status": {"conditions": conditions},
        }

    history = {
        "snapshots": [
            workload_snapshot(
                "1",
                "2026-10-14T10:00:00Z",
                [_condition("Admitted", "2026-10-14T10:00:00Z")],
            ),
            {
                "kind": "Job",
                "metadata": {"uid": "job-uid-0"},
                "selectedMetadata": {
                    "labels": {_RESTART_LABEL: "0"},
                },
                "observedAt": "2026-10-14T10:01:00Z",
                "status": {"startTime": "2026-10-14T10:01:00Z"},
            },
            {
                "kind": "Pod",
                "metadata": {"uid": "restart-zero-pod"},
                "selectedMetadata": {
                    "labels": {_RESTART_LABEL: "0"},
                },
                "observedAt": "2026-10-14T10:02:00Z",
                "status": {"startTime": "2026-10-14T10:02:00Z"},
            },
            {
                "kind": "Job",
                "metadata": {"uid": "job-uid-1"},
                "selectedMetadata": {
                    "labels": {_RESTART_LABEL: "1"},
                },
                "observedAt": "2026-10-14T10:30:00Z",
                "status": {"startTime": "2026-10-14T10:30:00Z"},
            },
            {
                "kind": "Pod",
                "metadata": {"uid": "old-pod"},
                "selectedMetadata": {
                    "labels": {_RESTART_LABEL: "1"},
                },
                "observedAt": "2026-10-14T10:31:00Z",
                "status": {"startTime": "2026-10-14T10:31:00Z"},
            },
            workload_snapshot(
                "2",
                "2026-10-14T11:00:00Z",
                [_condition("Admitted", "2026-10-14T11:00:00Z")],
            ),
            {
                "kind": "Pod",
                "metadata": {"uid": "new-pod"},
                "selectedMetadata": {
                    "labels": {_RESTART_LABEL: "1"},
                },
                "observedAt": "2026-10-14T11:01:00Z",
                "status": {"startTime": "2026-10-14T11:01:00Z"},
            },
        ]
    }

    attempts = attempts_from_workload_history(
        history,
        now=datetime(2026, 10, 14, 12, 0, tzinfo=timezone.utc),
        workload_name="training-workload",
    )
    by_identity = {(attempt.admission_key, attempt.restart_attempt): attempt for attempt in attempts}

    assert len({attempt.attempt_id for attempt in attempts}) == len(attempts)
    assert set(by_identity) == {
        ("2026-10-14T10:00:00Z", "0"),
        ("2026-10-14T10:00:00Z", "1"),
        ("2026-10-14T11:00:00Z", "1"),
    }
    assert by_identity[("2026-10-14T10:00:00Z", "0")].pod_uids == frozenset({"restart-zero-pod"})
    assert by_identity[("2026-10-14T10:00:00Z", "1")].pod_uids == frozenset({"old-pod"})
    assert by_identity[("2026-10-14T11:00:00Z", "1")].pod_uids == frozenset({"new-pod"})


def test_recreated_workloads_bound_pods_and_owner_terminal_by_incarnation():
    job_owner = {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "name": "trainer",
        "uid": "job-uid",
        "controller": True,
    }
    pod_owner = {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "name": "trainer",
        "uid": "job-uid",
        "controller": True,
    }
    history = {
        "snapshots": [
            {
                "kind": "Workload",
                "metadata": {
                    "namespace": "team-a",
                    "name": "training-workload",
                    "uid": "workload-old",
                    "ownerReferences": [job_owner],
                },
                "eventType": "ADDED",
                "observedAt": "2026-10-14T10:00:00Z",
                "status": {"conditions": [_condition("Admitted", "2026-10-14T10:00:00Z")]},
            },
            {
                "kind": "Pod",
                "metadata": {
                    "uid": "pod-old",
                    "ownerReferences": [pod_owner],
                },
                "eventType": "ADDED",
                "observedAt": "2026-10-14T10:01:00Z",
                "status": {"startTime": "2026-10-14T10:01:00Z"},
            },
            {
                "kind": "Workload",
                "metadata": {
                    "namespace": "team-a",
                    "name": "training-workload",
                    "uid": "workload-old",
                    "ownerReferences": [job_owner],
                },
                "eventType": "DELETED",
                "observedAt": "2026-10-14T10:15:00Z",
                "sourceTimestamp": "2026-10-14T10:00:00Z",
                "selectedMetadata": {"deletionTimestamp": "2026-10-14T10:15:00Z"},
                "status": {},
            },
            {
                "kind": "Workload",
                "metadata": {
                    "namespace": "team-a",
                    "name": "training-workload",
                    "uid": "workload-new",
                    "ownerReferences": [job_owner],
                },
                "eventType": "ADDED",
                "observedAt": "2026-10-14T10:16:00Z",
                "status": {"conditions": [_condition("Admitted", "2026-10-14T10:10:00Z")]},
            },
            {
                "kind": "Job",
                "metadata": {"uid": "job-restart-1"},
                "eventType": "ADDED",
                "observedAt": "2026-10-14T10:30:00Z",
                "selectedMetadata": {
                    "labels": {_RESTART_LABEL: "1"},
                },
                "status": {"startTime": "2026-10-14T10:30:00Z"},
            },
            {
                "kind": "Pod",
                "metadata": {
                    "uid": "pod-new",
                    "ownerReferences": [pod_owner],
                },
                "eventType": "ADDED",
                "observedAt": "2026-10-14T10:31:00Z",
                "selectedMetadata": {
                    "labels": {_RESTART_LABEL: "1"},
                },
                "status": {"startTime": "2026-10-14T10:31:00Z"},
            },
            {
                "kind": "Job",
                "metadata": {"uid": "job-uid"},
                "eventType": "MODIFIED",
                "observedAt": "2026-10-14T12:00:00Z",
                "status": {"conditions": [_condition("Complete", "2026-10-14T12:00:00Z")]},
            },
        ]
    }

    attempts = attempts_from_workload_history(
        history,
        now=datetime(2026, 10, 14, 13, 0, tzinfo=timezone.utc),
        workload_name="training-workload",
    )

    assert len(attempts) == 2
    old, new = attempts
    assert old.workload_uid == "workload-old"
    assert old.start_time <= old.end_time
    assert old.restart_attempt == "0"
    assert old.end_time == datetime(2026, 10, 14, 10, 10, tzinfo=timezone.utc)
    assert old.terminal is None
    assert old.open is False
    assert old.pod_uids == frozenset({"pod-old"})
    assert new.workload_uid == "workload-new"
    assert new.restart_attempt == "1"
    assert new.start_time == datetime(2026, 10, 14, 10, 30, tzinfo=timezone.utc)
    assert new.terminal["kind"] == "Job"
    assert new.pod_uids == frozenset({"pod-new"})


def test_deletion_request_timestamp_does_not_reuse_generic_source_timestamp():
    history = {
        "snapshots": [
            {
                "kind": "Workload",
                "metadata": {
                    "namespace": "team-a",
                    "name": "training-workload",
                    "uid": "workload-uid",
                },
                "eventType": "ADDED",
                "observedAt": "2026-10-14T12:00:00Z",
                "status": {"conditions": [_condition("Admitted", "2026-10-14T12:00:00Z")]},
            },
            {
                "kind": "Pod",
                "metadata": {"uid": "pod-uid"},
                "eventType": "ADDED",
                "observedAt": "2026-10-14T12:01:00Z",
                "status": {"startTime": "2026-10-14T12:01:00Z"},
            },
            {
                "kind": "Workload",
                "metadata": {
                    "namespace": "team-a",
                    "name": "training-workload",
                    "uid": "workload-uid",
                },
                "eventType": "DELETED",
                "observedAt": "2026-10-14T12:10:00Z",
                # Generic sourceTimestamp can point at an earlier status
                # transition; only explicit deletionTimestamp is authoritative.
                "sourceTimestamp": "2026-10-14T12:00:00Z",
                "selectedMetadata": {"deletionTimestamp": "2026-10-14T12:10:00Z"},
                "status": {},
            },
        ]
    }

    [attempt] = attempts_from_workload_history(
        history,
        now=datetime(2026, 10, 14, 13, 0, tzinfo=timezone.utc),
        workload_name="training-workload",
    )

    assert attempt.end_time == datetime(2026, 10, 14, 12, 10, tzinfo=timezone.utc)
    assert attempt.pod_uids == frozenset({"pod-uid"})


def test_replacement_without_source_boundary_preserves_uncertainty():
    now = datetime(2026, 10, 14, 12, 0, tzinfo=timezone.utc)
    history = {
        "snapshots": [
            {
                "kind": "Workload",
                "metadata": {
                    "namespace": "team-a",
                    "name": "training-workload",
                    "uid": "workload-old",
                    "ownerReferences": [
                        {
                            "kind": "Job",
                            "name": "trainer",
                            "uid": "job-uid",
                            "controller": True,
                        }
                    ],
                },
                "eventType": "ADDED",
                "observedAt": "2026-10-14T10:00:00Z",
                "status": {"conditions": [_condition("Admitted", "2026-10-14T10:00:00Z")]},
            },
            {
                "kind": "Workload",
                "metadata": {
                    "namespace": "team-a",
                    "name": "training-workload",
                    "uid": "workload-new",
                },
                "eventType": "ADDED",
                "observedAt": "2026-10-14T10:15:00Z",
                "status": {"conditions": []},
            },
            {
                "kind": "Pod",
                "metadata": {"uid": "ambiguous-pod"},
                "eventType": "ADDED",
                "observedAt": "2026-10-14T10:16:00Z",
                "status": {"startTime": "2026-10-14T10:16:00Z"},
            },
            {
                "kind": "Job",
                "metadata": {"uid": "job-uid"},
                "eventType": "MODIFIED",
                "observedAt": "2026-10-14T10:20:00Z",
                "status": {"conditions": [_condition("Complete", "2026-10-14T10:20:00Z")]},
            },
        ]
    }

    [attempt] = attempts_from_workload_history(
        history,
        now=now,
        workload_name="training-workload",
    )

    assert attempt.end_time == now
    assert attempt.open is False
    assert attempt.boundary_resolved is False
    assert attempt.terminal is None
    assert attempt.pod_uids == frozenset()


def test_deadline_exceeded_outranks_generic_workload_failure():
    history = {
        "snapshots": [
            {
                "kind": "Workload",
                "metadata": {
                    "namespace": "team-a",
                    "name": "training-workload",
                    "uid": "workload-uid",
                    "ownerReferences": [
                        {
                            "kind": "Job",
                            "name": "trainer",
                            "uid": "job-uid",
                            "controller": True,
                        }
                    ],
                },
                "observedAt": "2026-10-14T10:00:00Z",
                "status": {
                    "conditions": [
                        _condition("Admitted", "2026-10-14T10:00:00Z"),
                        _condition(
                            "Finished",
                            "2026-10-14T11:00:00Z",
                            reason="Failed",
                        ),
                    ]
                },
            },
            {
                "kind": "Job",
                "metadata": {"uid": "job-uid"},
                "observedAt": "2026-10-14T11:00:00Z",
                "status": {
                    "conditions": [
                        _condition(
                            "Failed",
                            "2026-10-14T11:00:00Z",
                            reason="DeadlineExceeded",
                        )
                    ]
                },
            },
        ]
    }

    [attempt] = attempts_from_workload_history(
        history,
        now=datetime(2026, 10, 14, 12, 0, tzinfo=timezone.utc),
        workload_name="training-workload",
    )
    context = _context_from_history_attempt(
        attempt,
        [],
        {},
    )

    assert context["state"] == "TIMEOUT"


def test_child_job_completion_does_not_finish_jobset_attempt():
    history = {
        "snapshots": [
            {
                "kind": "Workload",
                "metadata": {
                    "namespace": "team-a",
                    "name": "training-workload",
                    "uid": "workload-uid",
                    "ownerReferences": [
                        {
                            "kind": "JobSet",
                            "name": "training",
                            "uid": "jobset-uid",
                            "controller": True,
                        }
                    ],
                },
                "observedAt": "2026-10-14T10:00:00Z",
                "status": {"conditions": [_condition("Admitted", "2026-10-14T10:00:00Z")]},
            },
            {
                "kind": "Job",
                "metadata": {"uid": "child-job-uid"},
                "observedAt": "2026-10-14T10:10:00Z",
                "status": {"conditions": [_condition("Complete", "2026-10-14T10:10:00Z")]},
            },
            {
                "kind": "Workload",
                "metadata": {
                    "namespace": "team-a",
                    "name": "training-workload",
                    "uid": "workload-uid",
                },
                "observedAt": "2026-10-14T11:00:00Z",
                "status": {
                    "conditions": [
                        _condition(
                            "Finished",
                            "2026-10-14T11:00:00Z",
                            reason="Succeeded",
                        )
                    ]
                },
            },
        ]
    }

    [attempt] = attempts_from_workload_history(
        history,
        now=datetime(2026, 10, 14, 12, 0, tzinfo=timezone.utc),
        workload_name="training-workload",
    )

    assert attempt.end_time == datetime(
        2026,
        10,
        14,
        11,
        0,
        tzinfo=timezone.utc,
    )
    assert attempt.terminal["kind"] == "Workload"


def test_never_admitted_history_does_not_invent_running_attempt():
    history = {
        "snapshots": [
            {
                "kind": "Workload",
                "metadata": {
                    "namespace": "team-a",
                    "name": "pending-workload",
                    "uid": "workload-uid",
                },
                "observedAt": "2026-10-14T10:00:00Z",
                "status": {"conditions": []},
            }
        ]
    }

    assert (
        attempts_from_workload_history(
            history,
            now=datetime(2026, 10, 14, 12, 0, tzinfo=timezone.utc),
            workload_name="pending-workload",
        )
        == []
    )


def test_retained_attempt_suppresses_live_never_admitted_context(mocker):
    start = datetime(2026, 10, 14, 10, 0, tzinfo=timezone.utc)
    evicted = datetime(2026, 10, 14, 10, 30, tzinfo=timezone.utc)
    attempt = WorkloadAttempt(
        workload_uid="workload-uid",
        namespace="team-a",
        workload_name="training-workload",
        owner_kind=None,
        admission_key=start.isoformat(),
        restart_attempt="0",
        start_time=start,
        end_time=evicted,
        terminal={
            "kind": "Workload",
            "type": "Evicted",
            "reason": "Preempted",
            "time": evicted.isoformat(),
        },
        open=False,
        boundary_resolved=True,
        pod_uids=frozenset(),
    )
    workload = {
        "metadata": {
            "name": "training-workload",
            "namespace": "team-a",
            "uid": attempt.workload_uid,
            "creationTimestamp": "2026-10-14T09:55:00Z",
        },
        "status": {
            "conditions": [
                _condition("Requeued", "2026-10-14T10:31:00Z"),
            ]
        },
    }
    adapter = KueueExecutionContextAdapter()
    mocker.patch.object(adapter, "_fetch_pods_for", return_value=[])
    mocker.patch.object(adapter, "_fetch_owner_jobs", return_value={})
    mocker.patch.object(
        adapter,
        "_recover_pod_evidence_from_events",
        return_value=([], []),
    )

    contexts = adapter._finalize(
        [workload],
        [_AttemptEvidence(attempt=attempt)],
    )

    assert [context["attempt_id"] for context in contexts] == [attempt.attempt_id]
    assert contexts[0]["state"] == "PREEMPTED"


def test_live_then_retained_discovery_writes_one_execution_context(tmp_path):
    admitted = "2026-10-14T10:00:00Z"
    finished = "2026-10-14T11:00:00Z"
    workload = {
        "metadata": {
            "name": "training-workload",
            "namespace": "team-a",
            "uid": "workload-uid",
            "ownerReferences": [
                {
                    "apiVersion": "batch/v1",
                    "kind": "Job",
                    "name": "training",
                    "uid": "job-uid",
                    "controller": True,
                }
            ],
        },
        "status": {
            "conditions": [
                _condition("Admitted", admitted),
                _condition("Finished", finished, reason="Succeeded"),
            ]
        },
    }
    pod = {
        "metadata": {
            "name": "training-pod",
            "namespace": "team-a",
            "uid": "pod-uid",
            "creationTimestamp": "2026-10-14T10:01:00Z",
            "labels": {
                "batch.kubernetes.io/controller-uid": "job-uid",
            },
        },
        "spec": {"nodeName": "node-a"},
        "status": {"startTime": "2026-10-14T10:01:00Z"},
    }
    live = _context_from_live_resources(
        workload,
        [pod],
        datetime(2026, 10, 14, 12, 0, tzinfo=timezone.utc),
    )
    assert live is not None

    history = {
        "snapshots": [
            {
                "kind": "Workload",
                "metadata": workload["metadata"],
                "observedAt": admitted,
                "status": workload["status"],
            }
        ]
    }
    [attempt] = attempts_from_workload_history(
        history,
        workload_name="training-workload",
        now=datetime(2026, 10, 14, 12, 0, tzinfo=timezone.utc),
    )
    retained = _context_from_history_attempt(
        attempt,
        [],
        {},
    )
    assert live["attempt_id"] == retained["attempt_id"]

    db = tmp_path / "attributions.db"
    result = {"verdict": {"attribution_outcome": "Pass"}}
    live_output = SQLiteOutput(str(db))
    live_output.write(live, result)
    live_output.close()
    retained_output = SQLiteOutput(str(db))
    retained_output.write(retained, result)
    retained_output.close()

    with sqlite3.connect(db) as connection:
        context_count = connection.execute("SELECT COUNT(*) FROM execution_context").fetchone()[0]
        run_count = connection.execute("SELECT COUNT(*) FROM attribution_run").fetchone()[0]

    assert context_count == 1
    assert run_count == 2


def test_retained_node_loss_placement_restores_failed_node():
    start = datetime(2026, 10, 14, 10, 0, tzinfo=timezone.utc)
    end = datetime(2026, 10, 14, 11, 0, tzinfo=timezone.utc)
    attempt = WorkloadAttempt(
        workload_uid="workload-uid",
        namespace="team-a",
        workload_name="training-workload",
        owner_kind="JobSet",
        admission_key=start.isoformat(),
        restart_attempt="1",
        start_time=start,
        end_time=end,
        terminal={
            "kind": "Workload",
            "uid": "workload-uid",
            "type": "Finished",
            "reason": "Failed",
            "time": end.isoformat(),
            "restart_attempt": None,
        },
        open=False,
        boundary_resolved=True,
        pod_uids=frozenset({"failed-pod-uid"}),
    )
    placement = _placement(
        "failed-pod-uid",
        "node-failed",
        node_failure_reason="NodeLost",
    )

    context = _context_from_history_attempt(
        attempt,
        [placement],
        {},
    )

    assert context["state"] == "NODE_FAIL"
    assert context["failed_node"] == "node-failed"
    assert context["nodes"] == ["node-failed"]
    assert context["attempt_pod_uids"] == ["failed-pod-uid"]


@pytest.mark.parametrize(
    ("terminal", "expected_state"),
    [
        (
            {
                "kind": "Workload",
                "type": "Finished",
                "reason": "Succeeded",
                "time": "2026-10-14T11:00:00Z",
            },
            "COMPLETED",
        ),
        (
            {
                "kind": "Workload",
                "type": "Evicted",
                "reason": "Preempted",
                "time": "2026-10-14T11:00:00Z",
            },
            "PREEMPTED",
        ),
    ],
)
def test_retained_node_loss_preserves_terminal_precedence(
    terminal,
    expected_state,
):
    start = datetime(2026, 10, 14, 10, 0, tzinfo=timezone.utc)
    attempt = WorkloadAttempt(
        workload_uid="workload-uid",
        namespace="team-a",
        workload_name="training-workload",
        owner_kind="Job",
        admission_key=start.isoformat(),
        restart_attempt="0",
        start_time=start,
        end_time=datetime(2026, 10, 14, 11, 0, tzinfo=timezone.utc),
        terminal=terminal,
        open=False,
        boundary_resolved=True,
        pod_uids=frozenset({"pod-uid"}),
    )
    placement = _placement(
        "pod-uid",
        "node-failed",
        node_failure_reason="NodeLost",
    )

    context = _context_from_history_attempt(attempt, [placement], {})

    assert context["state"] == expected_state
    assert context["failed_node"] == "node-failed"


def test_retained_node_loss_outranks_exit_code_node():
    start = datetime(2026, 10, 14, 10, 0, tzinfo=timezone.utc)
    attempt = WorkloadAttempt(
        workload_uid="workload-uid",
        namespace="team-a",
        workload_name="training-workload",
        owner_kind="Job",
        admission_key=start.isoformat(),
        restart_attempt="0",
        start_time=start,
        end_time=datetime(2026, 10, 14, 11, 0, tzinfo=timezone.utc),
        terminal=None,
        open=True,
        boundary_resolved=True,
        pod_uids=frozenset({"lost-pod-uid", "exit-pod-uid"}),
    )
    placements = [
        _placement(
            "lost-pod-uid",
            "node-z",
            node_failure_reason="NodeLost",
        ),
        _placement(
            "exit-pod-uid",
            "node-a",
            node_failure_reason="ExitCode:1",
        ),
    ]

    context = _context_from_history_attempt(attempt, placements, {})

    assert context["state"] == "NODE_FAIL"
    assert context["failed_node"] == "node-z"


@pytest.mark.parametrize("retained", [False, True], ids=["live", "retained"])
def test_node_loss_without_a_resolvable_node_name_reports_node_fail(retained):
    """Regression: a verified member Pod can report NodeLost with no
    resolvable `spec.nodeName` (a relevant case for retained snapshots
    that selected the failure reason but not the node binding). That must
    still produce NODE_FAIL, not RUNNING — the state check cannot depend
    on a node name being available."""
    workload = {
        "metadata": {
            "name": "training-workload",
            "namespace": "team-a",
            "uid": "workload-uid",
            "ownerReferences": [
                {
                    "kind": "Job",
                    "name": "training",
                    "uid": "job-uid",
                    "controller": True,
                }
            ],
        },
        "status": {
            "conditions": [_condition("Admitted", "2026-10-14T10:00:00Z")],
        },
    }
    pod_without_node_name = {
        "metadata": {
            "name": "failed-pod",
            "namespace": "team-a",
            "uid": "pod-uid",
            "creationTimestamp": "2026-10-14T10:01:00Z",
            "labels": {"batch.kubernetes.io/controller-uid": "job-uid"},
        },
        "spec": {},
        "status": {"reason": "NodeLost"},
    }

    now = datetime(2026, 10, 14, 11, tzinfo=timezone.utc)
    if retained:
        [attempt] = attempts_from_live_resources(
            workload,
            [pod_without_node_name],
            [],
            now=now,
        )
        context = _context_from_attempt_evidence(
            _AttemptEvidence(
                attempt=attempt,
                pods={"pod-uid": pod_without_node_name},
                retained_coverage=[{}],
            )
        )
    else:
        context = _context_from_live_resources(
            workload,
            [pod_without_node_name],
            now,
        )

    assert context["state"] == "NODE_FAIL"
    assert context["nodes"] == []
    assert "failed_node" not in context


def test_scheduled_plain_pod_without_start_time_keeps_its_placement():
    """A plain Pod is created before its Workload is admitted. When the kubelet
    never reports `status.startTime`, only the scheduling time shows that the
    Pod belongs to the attempt."""
    workload = {
        "metadata": {
            "name": "pod-sample-pod-0a1b2",
            "namespace": "team-a",
            "uid": "workload-uid",
            "ownerReferences": [
                {
                    "kind": "Pod",
                    "name": "sample-pod",
                    "uid": "pod-uid",
                    "controller": True,
                }
            ],
        },
        "status": {
            "conditions": [_condition("Admitted", "2026-10-14T10:00:00Z")],
        },
    }
    scheduled_pod = {
        "metadata": {
            "name": "sample-pod",
            "namespace": "team-a",
            "uid": "pod-uid",
            "creationTimestamp": "2026-10-14T09:59:00Z",
        },
        "spec": {"nodeName": "node-a"},
        "status": {
            "phase": "Pending",
            "conditions": [_condition("PodScheduled", "2026-10-14T10:00:05Z")],
        },
    }

    context = _context_from_live_resources(
        workload,
        [scheduled_pod],
        datetime(2026, 10, 14, 11, tzinfo=timezone.utc),
    )

    assert context["nodes"] == ["node-a"]
    assert context["pod_nodes"] == {"sample-pod": "node-a"}


def test_same_attempt_unions_retained_and_new_live_failure_evidence(mocker):
    admitted = "2026-10-14T10:00:00Z"
    workload = {
        "metadata": {
            "name": "training-workload",
            "namespace": "team-a",
            "uid": "workload-uid",
            "labels": {"user": "grace"},
            "ownerReferences": [
                {
                    "kind": "Job",
                    "name": "training",
                    "uid": "job-uid",
                    "controller": True,
                }
            ],
        },
        "spec": {
            "queueName": "gpu",
            "podSets": [
                {
                    "count": 1,
                    "template": {"spec": {"containers": [{"resources": {"requests": {"nvidia.com/gpu": "8"}}}]}},
                }
            ],
        },
        "status": {
            "conditions": [_condition("Admitted", admitted)],
        },
    }
    live_pod = {
        "metadata": {
            "name": "new-failed-pod",
            "namespace": "team-a",
            "uid": "new-pod-uid",
            "creationTimestamp": "2026-10-14T10:30:00Z",
            "labels": {"batch.kubernetes.io/controller-uid": "job-uid"},
        },
        "spec": {"nodeName": "node-new"},
        "status": {
            "startTime": "2026-10-14T10:30:00Z",
            "phase": "Failed",
            "reason": "NodeLost",
        },
    }
    [live_attempt] = attempts_from_live_resources(
        workload,
        [live_pod],
        [],
        now=datetime(2026, 10, 14, 11, tzinfo=timezone.utc),
    )
    retained_attempt = WorkloadAttempt(
        **{
            **live_attempt.__dict__,
            "end_time": datetime(
                2026,
                10,
                14,
                10,
                15,
                tzinfo=timezone.utc,
            ),
            "pod_uids": frozenset({"old-pod-uid"}),
        }
    )
    retained_placement = PlacementRecord(
        namespace="team-a",
        pod_name="old-pod",
        pod_uid="old-pod-uid",
        node_name="node-old",
        observed_at="2026-10-14T10:05:00Z",
    )
    retained = _AttemptEvidence(
        attempt=retained_attempt,
        placements={"old-pod-uid": retained_placement},
        retained_coverage=[{}],
    )
    live = _AttemptEvidence(
        attempt=live_attempt,
        workload=workload,
        pods={"new-pod-uid": live_pod},
    )
    merge = mocker.patch(
        "attribution_blueprint.connectors.execution_contexts.kueue.connector.merge_attempts",
        wraps=merge_attempts,
    )

    [combined] = KueueExecutionContextAdapter._combine_attempt_evidence([retained, live])
    context = _context_from_attempt_evidence(combined)

    merge.assert_called_once()
    assert combined is not retained
    assert retained.attempt == retained_attempt
    assert retained.workload is None
    assert retained.pods == {}
    assert retained.placements == {"old-pod-uid": retained_placement}
    assert live.pods == {"new-pod-uid": live_pod}
    assert context["attempt_id"] == live_attempt.attempt_id
    assert context["nodes"] == ["node-new", "node-old"]
    assert context["failed_node"] == "node-new"
    assert context["gpu_count"] == 8
    assert context["queue_name"] == "gpu"
    assert context["user_name"] == "grace"


def test_retained_terminal_and_timeout_specificity_beat_stale_live_state(
    mocker,
):
    start = datetime(2026, 10, 14, 10, tzinfo=timezone.utc)
    failed = {
        "kind": "Workload",
        "uid": "workload-uid",
        "type": "Finished",
        "reason": "Failed",
        "time": "2026-10-14T11:00:00Z",
        "restart_attempt": None,
    }
    timeout = {
        "kind": "Job",
        "uid": "job-uid",
        "type": "Failed",
        "reason": "DeadlineExceeded",
        "time": "2026-10-14T11:00:00Z",
        "restart_attempt": "0",
    }

    def attempt(terminal):
        return WorkloadAttempt(
            workload_uid="workload-uid",
            namespace="team-a",
            workload_name="training-workload",
            owner_kind="Job",
            admission_key="2026-10-14T10:00:00Z",
            restart_attempt="0",
            start_time=start,
            end_time=datetime(
                2026,
                10,
                14,
                11,
                tzinfo=timezone.utc,
            ),
            terminal=terminal,
            open=terminal is None,
            boundary_resolved=True,
            pod_uids=frozenset(),
            job_uids=frozenset({"job-uid"}),
        )

    stale_live_workload = {
        "metadata": {
            "namespace": "team-a",
            "name": "training-workload",
            "uid": "workload-uid",
            "labels": {"user": "grace"},
        },
        "spec": {"queueName": "gpu"},
        "status": {"conditions": [_condition("Admitted", "2026-10-14T10:00:00Z")]},
    }
    evidence = _AttemptEvidence(
        attempt=merge_attempts(
            [attempt(failed), attempt(None), attempt(timeout)]
        ),
        workload=stale_live_workload,
        retained_coverage=[{}],
    )
    service_state = mocker.patch(
        "attribution_blueprint.connectors.execution_contexts.kueue.connector._service_state",
        side_effect=AssertionError("terminal attempts must not derive live state"),
    )

    context = _context_from_attempt_evidence(evidence)

    service_state.assert_not_called()
    assert context["state"] == "TIMEOUT"
    assert context["kueue_state"] == "FINISHED_FAILED"
    assert context["queue_name"] == "gpu"
    assert context["user_name"] == "grace"
    assert context["end_time"] == datetime(
        2026,
        10,
        14,
        11,
        tzinfo=timezone.utc,
    )


@pytest.mark.parametrize(
    ("scheduled_at", "accepted"),
    [
        ("2026-10-14T10:30:00Z", True),
        ("2026-10-14T09:30:00Z", False),
        (None, False),
    ],
)
def test_deleted_placement_requires_attempt_scheduling_evidence(
    scheduled_at,
    accepted,
):
    start = datetime(2026, 10, 14, 10, tzinfo=timezone.utc)
    attempt = WorkloadAttempt(
        workload_uid="workload-uid",
        namespace="team-a",
        workload_name="training-workload",
        owner_kind="Job",
        admission_key="2026-10-14T10:00:00Z",
        restart_attempt="0",
        start_time=start,
        end_time=datetime(
            2026,
            10,
            14,
            11,
            tzinfo=timezone.utc,
        ),
        terminal=None,
        open=True,
        boundary_resolved=True,
        pod_uids=frozenset(),
        job_uids=frozenset({"job-uid"}),
    )
    owner = ResourceIdentity(
        "batch/v1",
        "Job",
        "team-a",
        "training",
        "job-uid",
    )
    placement = _placement(
        "deleted-pod-uid",
        "node-deleted",
        scheduled_at=scheduled_at,
        owner_references=(owner,),
    )
    evidence = _AttemptEvidence(
        attempt=attempt,
        jobs={
            "job-uid": {
                "metadata": {
                    "namespace": "team-a",
                    "name": "training",
                    "uid": "job-uid",
                }
            }
        },
        placements={"deleted-pod-uid": placement},
    )

    context = _context_from_attempt_evidence(evidence)

    assert ("deleted-pod-uid" in {item["pod_uid"] for item in context.get("pod_placements") or []}) is accepted


def test_retained_time_range_requires_namespace():
    reader = MagicMock()
    reader.find_histories = MagicMock(return_value=[])
    adapter = KueueExecutionContextAdapter(
        placement_records_enabled=True,
        placement_reader=reader,
    )

    with pytest.raises(
        ValueError,
        match="retained-history time-range discovery requires",
    ):
        adapter.discover_by_time_range(
            datetime(2026, 10, 14, tzinfo=timezone.utc),
            datetime(2026, 10, 15, tzinfo=timezone.utc),
        )
