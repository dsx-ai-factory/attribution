# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import json
import tempfile
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path

import pytest
from kubernetes.dynamic import DynamicClient

from attribution_blueprint import cli
from attribution_blueprint.connectors.execution_contexts.kueue import (
    KueueExecutionContextAdapter,
)
from attribution_blueprint.connectors.execution_contexts.kueue.attempts import (
    attempt_id_for,
)
from attribution_blueprint.kubernetes.client import (
    KubernetesClientError,
)

from ...test_kubernetes_client import _stand_in_api_client

FIXTURES = Path(__file__).parent.parent.parent.parent / "fixtures"
WORKLOADS = json.loads((FIXTURES / "kueue_workloads.json").read_text())
PODS = json.loads((FIXTURES / "kueue_pods.json").read_text())
JOBS = json.loads((FIXTURES / "kueue_jobs.json").read_text())


class _FakeKubernetesClient:
    """A `KubernetesClient` stand-in that answers `get_one`/`list` the same
    way a real API server would, against in-memory fixture payloads.

    Every call is appended to `.calls` as a dict (`op`, `kind`, `name`,
    `namespace`, `label_selector`, `field_selector`), so tests can assert on
    exactly which queries the adapter issued without needing a real
    transport. `.call_count` mirrors `unittest.mock`'s call-count property
    for tests that only care whether any query was issued.
    """

    def __init__(
        self,
        *args,
        workloads_payload=WORKLOADS,
        pods_payload=PODS,
        jobs_payload=JOBS,
        events_payload=None,
        **kwargs,
    ):
        del args, kwargs  # accepts and ignores KubernetesClient's constructor kwargs
        self.workloads_payload = workloads_payload
        self.pods_payload = pods_payload
        self.jobs_payload = jobs_payload
        self.events_payload = events_payload or {"apiVersion": "v1", "kind": "List", "items": []}
        self.calls: list[dict] = []

    @property
    def call_count(self) -> int:
        return len(self.calls)

    @staticmethod
    def _by_name(items: list[dict], name: str, namespace: str | None) -> dict | None:
        for item in items:
            meta = item.get("metadata") or {}
            if meta.get("name") != name:
                continue
            if namespace and meta.get("namespace") != namespace:
                continue
            return item
        return None

    @staticmethod
    def _by_label(items: list[dict], selector: str | None, namespace: str | None) -> list[dict]:
        if not selector or "=" not in selector:
            return []
        key, value = selector.split("=", 1)
        matches = []
        for item in items:
            metadata = item.get("metadata") or {}
            if namespace and metadata.get("namespace") != namespace:
                continue
            labels = metadata.get("labels") or {}
            annotations = metadata.get("annotations") or {}
            if labels.get(key) == value or annotations.get(key) == value:
                matches.append(item)
        return matches

    def _by_controller_uid(self, uid: str, namespace: str | None) -> list[dict]:
        return [
            p
            for p in self.pods_payload["items"]
            if (p.get("metadata") or {}).get("labels", {}).get("batch.kubernetes.io/controller-uid") == uid
            and (not namespace or (p.get("metadata") or {}).get("namespace") == namespace)
        ]

    @staticmethod
    def _matches_field_selector(event: dict, selector: str | None) -> bool:
        """Emulate apiserver-side field-selector filtering for Events."""
        if not selector:
            return True
        involved = event.get("involvedObject") or {}
        field_values = {
            "reason": event.get("reason"),
            "involvedObject.uid": involved.get("uid"),
            "involvedObject.kind": involved.get("kind"),
            "involvedObject.name": involved.get("name"),
            "involvedObject.namespace": involved.get("namespace"),
        }
        for clause in selector.split(","):
            if "=" not in clause:
                continue
            key, value = clause.split("=", 1)
            if field_values.get(key) != value:
                return False
        return True

    def get_one(
        self,
        resource_kind,
        name: str,
        *,
        namespace: str,
        group=None,
        api_version=None,
        prefix=None,
    ) -> dict:
        kind = resource_kind.lower() + "s"
        self.calls.append(
            {
                "op": "get_one",
                "kind": kind,
                "name": name,
                "namespace": namespace,
                "label_selector": None,
                "field_selector": None,
            }
        )
        if kind == "workloads":
            items = self.workloads_payload["items"]
        elif kind == "jobs":
            items = self.jobs_payload["items"]
        else:
            raise AssertionError(f"_FakeKubernetesClient.get_one: unexpected kind {kind!r}")
        obj = self._by_name(items, name, namespace)
        if obj is None:
            raise KubernetesClientError(f"{kind} {name!r} not found in {namespace!r}", status=404, object_missing=True)
        return obj

    def list(
        self,
        resource_kind,
        *,
        namespace: str | None,
        field_selector: str | None = None,
        label_selector: str | None = None,
        group=None,
        api_version=None,
        prefix=None,
    ) -> list[dict]:
        kind = resource_kind.lower() + "s"
        self.calls.append(
            {
                "op": "list",
                "kind": kind,
                "name": None,
                "namespace": namespace,
                "label_selector": label_selector,
                "field_selector": field_selector,
            }
        )
        if kind == "workloads":
            items = self.workloads_payload["items"]
            if namespace:
                items = [item for item in items if (item.get("metadata") or {}).get("namespace") == namespace]
            return items
        if kind == "pods":
            if field_selector and field_selector.startswith("metadata.name="):
                pod = self._by_name(self.pods_payload["items"], field_selector.split("=", 1)[1], namespace)
                return [pod] if pod is not None else []
            if label_selector and label_selector.startswith("batch.kubernetes.io/controller-uid="):
                return self._by_controller_uid(label_selector.split("=", 1)[1], namespace)
            return self._by_label(self.pods_payload["items"], label_selector, namespace)
        if kind == "jobs":
            return self._by_label(self.jobs_payload["items"], label_selector, namespace)
        if kind == "events":
            return [
                event
                for event in self.events_payload.get("items", [])
                if (not namespace or (event.get("involvedObject") or {}).get("namespace", namespace) == namespace)
                and self._matches_field_selector(event, field_selector)
            ]
        raise AssertionError(f"_FakeKubernetesClient.list: unexpected kind {kind!r}")


def _kubectl_router(**kwargs):
    """Back-compat alias: returns a fake reader configured the same way the
    old subprocess-argv router was, for call sites that build one directly
    (rather than through `_wire_kubectl`) to compose a custom side effect."""
    return _FakeKubernetesClient(**kwargs)


def _wire_kubectl(mocker, **kwargs):
    """Patch the adapter's `KubernetesClient` construction to return a fake
    reader backed by in-memory fixtures, and return that fake so tests can
    assert on `.calls`/`.call_count`."""
    fake = _FakeKubernetesClient(**kwargs)
    mocker.patch(
        "attribution_blueprint.connectors.execution_contexts.kueue.connector.KubernetesClient",
        return_value=fake,
    )
    return fake


class _FailingKindReader:
    """Wraps a `_FakeKubernetesClient`, raising `error` for any `get_one`/
    `list` call `should_fail` accepts and delegating every other call."""

    def __init__(self, fake: _FakeKubernetesClient, error: Exception, should_fail):
        self._fake = fake
        self._error = error
        self._should_fail = should_fail

    def get_one(self, resource_kind, name, *, namespace, group=None, api_version=None, prefix=None):
        kind = resource_kind.lower()
        if self._should_fail(kind, {"name": name, "namespace": namespace}):
            raise self._error
        return self._fake.get_one(
            resource_kind,
            name,
            namespace=namespace,
            group=group,
            api_version=api_version,
            prefix=prefix,
        )

    def list(
        self,
        resource_kind,
        *,
        namespace,
        field_selector=None,
        label_selector=None,
        group=None,
        api_version=None,
        prefix=None,
    ):
        kind = resource_kind.lower() + "s"
        if self._should_fail(
            kind, {"namespace": namespace, "field_selector": field_selector, "label_selector": label_selector}
        ):
            raise self._error
        return self._fake.list(
            resource_kind,
            namespace=namespace,
            field_selector=field_selector,
            label_selector=label_selector,
            group=group,
            api_version=api_version,
            prefix=prefix,
        )


def _wire_failing_kind(mocker, *, failing_kinds, error, **fake_kwargs):
    """`_wire_kubectl`, but any query for a kind in `failing_kinds` raises
    `error` instead of answering from the fixtures."""
    fake = _FakeKubernetesClient(**fake_kwargs)
    reader = _FailingKindReader(fake, error, lambda kind, _args: kind in failing_kinds)
    mocker.patch(
        "attribution_blueprint.connectors.execution_contexts.kueue.connector.KubernetesClient",
        return_value=reader,
    )
    return fake


def test_discover_returns_empty_with_no_filter(mocker):
    """Like the Slurm adapter, no-arg discover() returns [] rather than scanning all workloads."""
    run_mock = _wire_kubectl(mocker)
    assert KueueExecutionContextAdapter().discover() == []
    assert run_mock.call_count == 0


def test_discover_by_ids_normalizes_finished_workload(mocker):
    _wire_kubectl(mocker)
    contexts = KueueExecutionContextAdapter().discover_by_ids(["team-alpha/job-train-mnist-abc12"])
    assert len(contexts) == 1
    ctx = contexts[0]
    expected_attempt_id = attempt_id_for(
        "uid-aaaa-1001",
        "2026-05-01T12:00:00Z",
        "0",
    )
    assert ctx["id"] == expected_attempt_id
    assert ctx["workload_uid"] == "uid-aaaa-1001"
    assert ctx["attempt_id"] == expected_attempt_id
    assert ctx["workload_type"] == "kueue"
    # BP-internal identity remains independent of the service wire field.
    assert ctx["scheduler"] == "kueue"
    assert ctx["job_id"] == "team-alpha/job-train-mnist-abc12"
    assert ctx["namespace"] == "team-alpha"
    assert ctx["name"] == "job-train-mnist-abc12"
    assert ctx["state"] == "COMPLETED"
    assert ctx["kueue_state"] == "FINISHED_SUCCEEDED"
    assert ctx["nodes"] == ["node005"]
    assert ctx["pod_nodes"] == {"train-mnist-abc12-0": "node005"}
    assert ctx["start_time"] == datetime(2026, 5, 1, 12, 0, 0, tzinfo=timezone.utc)
    assert ctx["end_time"] == datetime(2026, 5, 1, 12, 30, 0, tzinfo=timezone.utc)
    assert ctx["user_name"] == "alice"
    assert ctx["queue_name"] == "research-queue"
    assert ctx["priority_class"] == 100
    assert ctx["time_limit"] == 60
    assert "failed_node" not in ctx
    # kueue_phase was removed - it had no information beyond `state`.
    assert "kueue_phase" not in ctx


def test_finished_success_takes_precedence_over_retried_node_loss(mocker):
    pods = deepcopy(PODS)
    pod = next(
        item
        for item in pods["items"]
        if item["metadata"]["labels"].get("batch.kubernetes.io/controller-uid") == "owner-1001"
    )
    pod["status"] = {"phase": "Failed", "reason": "NodeLost"}
    _wire_kubectl(mocker, pods_payload=pods)

    ctx = KueueExecutionContextAdapter().discover_by_ids(["team-alpha/job-train-mnist-abc12"])[0]

    assert ctx["state"] == "COMPLETED"
    assert ctx["kueue_state"] == "FINISHED_SUCCEEDED"
    assert ctx["failed_node"] == "node005"


def test_live_attempt_excludes_node_loss_from_previous_restart_and_admission(mocker):
    workload = {
        "metadata": {
            "name": "training-workload",
            "namespace": "team-alpha",
            "uid": "workload-uid",
            "creationTimestamp": "2026-05-01T09:59:00Z",
            "ownerReferences": [
                {
                    "kind": "JobSet",
                    "name": "training",
                    "uid": "jobset-uid",
                    "controller": True,
                }
            ],
        },
        "spec": {},
        "status": {
            "conditions": [
                {
                    "type": "Admitted",
                    "status": "True",
                    "lastTransitionTime": "2026-05-01T10:00:00Z",
                },
                {
                    "type": "Admitted",
                    "status": "True",
                    "lastTransitionTime": "2026-05-01T11:00:00Z",
                },
                {
                    "type": "PodsReady",
                    "status": "True",
                    "lastTransitionTime": "2026-05-01T11:01:00Z",
                },
            ]
        },
    }

    def pod(name, uid, node, restart, created, *, node_lost=False):
        status = {"phase": "Running"}
        if node_lost:
            status = {"phase": "Failed", "reason": "NodeLost"}
        return {
            "metadata": {
                "name": name,
                "namespace": "team-alpha",
                "uid": uid,
                "creationTimestamp": created,
                "labels": {
                    "jobset.sigs.k8s.io/jobset-name": "training",
                    "jobset.sigs.k8s.io/restart-attempt": restart,
                },
            },
            "spec": {"nodeName": node},
            "status": status,
        }

    def job(name, uid, restart, created):
        return {
            "metadata": {
                "name": name,
                "namespace": "team-alpha",
                "uid": uid,
                "creationTimestamp": created,
                "labels": {
                    "jobset.sigs.k8s.io/jobset-name": "training",
                    "jobset.sigs.k8s.io/restart-attempt": restart,
                },
                "ownerReferences": [
                    {
                        "kind": "JobSet",
                        "name": "training",
                        "uid": "jobset-uid",
                        "controller": True,
                    }
                ],
            },
            "status": {"startTime": created},
        }

    _wire_kubectl(
        mocker,
        workloads_payload={"items": [workload]},
        pods_payload={
            "items": [
                pod(
                    "old-pod",
                    "old-pod-uid",
                    "node-old",
                    "0",
                    "2026-05-01T10:01:00Z",
                    node_lost=True,
                ),
                pod(
                    "new-pod",
                    "new-pod-uid",
                    "node-new",
                    "1",
                    "2026-05-01T11:01:00Z",
                ),
            ]
        },
        jobs_payload={
            "items": [
                job(
                    "training-workers-0",
                    "job-uid-0",
                    "0",
                    "2026-05-01T10:00:30Z",
                ),
                job(
                    "training-workers-1",
                    "job-uid-1",
                    "1",
                    "2026-05-01T11:00:30Z",
                ),
            ]
        },
    )

    [ctx] = KueueExecutionContextAdapter().discover_by_ids(["team-alpha/training-workload"])

    assert ctx["restart_attempt"] == "1"
    assert ctx["nodes"] == ["node-new"]
    assert ctx["pod_names"] == ["new-pod"]
    assert ctx["state"] == "RUNNING"
    assert "failed_node" not in ctx


def test_discover_by_ids_carries_kueue_gpu_count(mocker):
    workloads = deepcopy(WORKLOADS)
    workload = workloads["items"][0]
    pod_set = workload["spec"]["podSets"][0]
    pod_set["count"] = 2
    pod_set["template"]["spec"]["containers"][0]["resources"] = {"requests": {"cpu": "4", "nvidia.com/gpu": "3"}}
    _wire_kubectl(mocker, workloads_payload=workloads)

    contexts = KueueExecutionContextAdapter().discover_by_ids(["team-alpha/job-train-mnist-abc12"])

    assert contexts[0]["gpu_count"] == 6


def test_discover_by_ids_carries_zero_gpu_count_for_cpu_only_kueue_workload(mocker):
    workloads = deepcopy(WORKLOADS)
    workload = workloads["items"][0]
    container = workload["spec"]["podSets"][0]["template"]["spec"]["containers"][0]
    container["resources"] = {"requests": {"cpu": "4"}}
    _wire_kubectl(mocker, workloads_payload=workloads)

    contexts = KueueExecutionContextAdapter().discover_by_ids(["team-alpha/job-train-mnist-abc12"])

    assert contexts[0]["gpu_count"] == 0


@pytest.mark.parametrize(
    ("pod_count", "resources", "expected_gpu_count"),
    [
        pytest.param(
            1,
            {"requests": {"cpu": "4", "nvidia.com/mig-1g.10gb": "1"}},
            1,
            id="one_instance_per_pod",
        ),
        pytest.param(
            2,
            {"requests": {"cpu": "4", "nvidia.com/mig-1g.10gb": "3"}},
            6,
            id="every_pod_of_the_pod_set_requests_its_own_instances",
        ),
        pytest.param(
            1,
            {"requests": {"nvidia.com/mig-1g.10gb": "2", "nvidia.com/mig-3g.40gb": "1"}},
            3,
            id="mixed_profiles_each_count_their_instances",
        ),
        pytest.param(
            1,
            {"requests": {"nvidia.com/gpu": "1", "nvidia.com/mig-2g.20gb": "1"}},
            2,
            id="whole_gpu_and_mig_instance_are_different_devices",
        ),
        pytest.param(
            1,
            {"limits": {"nvidia.com/mig-1g.10gb": "2"}},
            2,
            id="limits_are_used_when_requests_are_absent",
        ),
        pytest.param(
            1,
            {
                "requests": {"nvidia.com/mig-1g.10gb": "2"},
                "limits": {"nvidia.com/mig-1g.10gb": "2", "nvidia.com/gpu": "1"},
            },
            3,
            id="whole_gpu_declared_only_in_limits_still_counts_next_to_requested_instances",
        ),
        pytest.param(
            1,
            {
                "requests": {"nvidia.com/gpu": "1", "nvidia.com/mig-1g.10gb": "2"},
                "limits": {"nvidia.com/gpu": "1", "nvidia.com/mig-1g.10gb": "2"},
            },
            3,
            id="a_resource_in_both_requests_and_limits_counts_once",
        ),
        pytest.param(
            1,
            {
                "requests": {"nvidia.com/mig-1g.10gb": "1"},
                "limits": {"nvidia.com/mig-1g.10gb": "2"},
            },
            1,
            id="a_request_overrides_the_limit_for_the_same_resource",
        ),
        pytest.param(
            1,
            {"requests": {"nvidia.com/mig-1g.10gb": "0"}},
            0,
            id="zero_instances",
        ),
        pytest.param(
            1,
            {"requests": {"nvidia.com/mig-1g.10gb": "two"}},
            0,
            id="non_integer_quantity_is_ignored",
        ),
        pytest.param(
            1,
            {"requests": {"cpu": "4", "example.com/mig-1g.10gb": "1", "nvidia.com/migration": "1"}},
            0,
            id="names_that_only_resemble_mig_profiles_are_not_gpus",
        ),
    ],
)
def test_discover_by_ids_counts_mig_instance_requests_in_kueue_gpu_count(
    mocker, pod_count, resources, expected_gpu_count
):
    workloads = deepcopy(WORKLOADS)
    pod_set = workloads["items"][0]["spec"]["podSets"][0]
    pod_set["count"] = pod_count
    pod_set["template"]["spec"]["containers"][0]["resources"] = resources
    _wire_kubectl(mocker, workloads_payload=workloads)

    contexts = KueueExecutionContextAdapter().discover_by_ids(["team-alpha/job-train-mnist-abc12"])

    assert contexts[0]["gpu_count"] == expected_gpu_count


def test_active_deadline_seconds_rounds_up_to_service_minutes(mocker):
    jobs = deepcopy(JOBS)
    jobs["items"][0]["spec"]["activeDeadlineSeconds"] = 61
    _wire_kubectl(mocker, jobs_payload=jobs)

    ctx = KueueExecutionContextAdapter().discover_by_ids(["team-alpha/job-train-mnist-abc12"])[0]

    assert ctx["time_limit"] == 2


def test_failed_workload_surfaces_first_nonzero_exit_node(mocker):
    _wire_kubectl(mocker)
    contexts = KueueExecutionContextAdapter().discover_by_ids(["team-alpha/job-llama-7b-pretrain-xyz77"])
    ctx = contexts[0]
    assert ctx["state"] == "FAILED"
    assert ctx["kueue_state"] == "FINISHED_FAILED"
    assert ctx["nodes"] == ["node001", "node002", "node003"]
    # Only node002's container reported exitCode=137, even though all three
    # pods are in Failed phase. failed_node names the node that actually
    # produced the bad exit, not the whole nodelist.
    assert ctx["failed_node"] == "node002"
    assert ctx["time_limit"] == 120


def test_failed_workload_deadline_exceeded_normalizes_to_timeout(mocker):
    jobs = deepcopy(JOBS)
    jobs["items"][1]["status"] = {
        "conditions": [
            {
                "type": "Failed",
                "status": "True",
                "reason": "DeadlineExceeded",
                "lastTransitionTime": "2026-05-01T13:30:00Z",
            }
        ]
    }
    _wire_kubectl(mocker, jobs_payload=jobs)

    ctx = KueueExecutionContextAdapter().discover_by_ids(["team-alpha/job-llama-7b-pretrain-xyz77"])[0]

    assert ctx["state"] == "TIMEOUT"
    assert ctx["kueue_state"] == "FINISHED_FAILED"


def test_live_owner_terminal_is_not_downgraded_by_running_workload(mocker):
    workloads = deepcopy(WORKLOADS)
    workload = workloads["items"][1]
    workload["status"]["conditions"] = [
        condition for condition in workload["status"]["conditions"] if condition["type"] != "Finished"
    ]
    jobs = deepcopy(JOBS)
    jobs["items"][1]["status"] = {
        "startTime": "2026-05-01T13:00:00Z",
        "conditions": [
            {
                "type": "Failed",
                "status": "True",
                "reason": "DeadlineExceeded",
                "lastTransitionTime": "2026-05-01T13:30:00Z",
            }
        ],
    }
    _wire_kubectl(
        mocker,
        workloads_payload=workloads,
        jobs_payload=jobs,
    )

    [ctx] = KueueExecutionContextAdapter().discover_by_ids(["team-alpha/job-llama-7b-pretrain-xyz77"])

    assert ctx["state"] == "TIMEOUT"
    assert ctx["kueue_state"] == "FINISHED_FAILED"
    assert ctx["end_time"] == datetime(
        2026,
        5,
        1,
        13,
        30,
        tzinfo=timezone.utc,
    )


def test_reused_job_name_with_different_uid_is_not_used_as_owner(mocker):
    """Kubernetes names are reusable after deletion. If the Job the Workload
    pointed to (`owner-1002`) was deleted and a new, unrelated Job with the
    same name `llama-7b-pretrain` but a different uid now exists, that new
    Job must never be treated as this Workload's owner — even though a
    namespace/name lookup finds it."""
    jobs = deepcopy(JOBS)
    job = jobs["items"][1]
    assert job["metadata"]["name"] == "llama-7b-pretrain"
    job["metadata"]["uid"] = "owner-1002-REPLACEMENT"
    job["spec"] = {"activeDeadlineSeconds": 60}
    job["status"] = {
        "conditions": [
            {
                "type": "Failed",
                "status": "True",
                "reason": "DeadlineExceeded",
                "lastTransitionTime": "2026-05-01T13:30:00Z",
            }
        ]
    }
    _wire_kubectl(mocker, jobs_payload=jobs)

    ctx = KueueExecutionContextAdapter().discover_by_ids(["team-alpha/job-llama-7b-pretrain-xyz77"])[0]

    # The replacement Job's DeadlineExceeded/time_limit must not leak in.
    assert ctx["state"] == "FAILED"
    assert ctx["kueue_state"] == "FINISHED_FAILED"
    assert "time_limit" not in ctx


def test_failed_jobset_child_deadline_exceeded_normalizes_to_timeout(mocker):
    workload = {
        "apiVersion": "kueue.x-k8s.io/v1beta1",
        "kind": "Workload",
        "metadata": {
            "name": "jobset-timeout-abc12",
            "namespace": "team-alpha",
            "uid": "workload-jobset-timeout",
            "creationTimestamp": "2026-05-01T12:00:00Z",
            "ownerReferences": [{"kind": "JobSet", "name": "training", "uid": "jobset-uid", "controller": True}],
        },
        "spec": {"podSets": []},
        "status": {
            "conditions": [
                {
                    "type": "Admitted",
                    "status": "True",
                    "lastTransitionTime": "2026-05-01T12:01:00Z",
                },
                {
                    "type": "Finished",
                    "status": "True",
                    "reason": "Failed",
                    "lastTransitionTime": "2026-05-01T12:02:00Z",
                },
            ]
        },
    }
    child_job = {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": {
            "name": "training-workers-0",
            "namespace": "team-alpha",
            "uid": "training-workers-0-uid",
            "creationTimestamp": "2026-05-01T12:01:10Z",
            "labels": {
                "jobset.sigs.k8s.io/jobset-name": "training",
                "jobset.sigs.k8s.io/restart-attempt": "0",
            },
            "ownerReferences": [{"kind": "JobSet", "name": "training", "uid": "jobset-uid", "controller": True}],
        },
        "spec": {"activeDeadlineSeconds": 60},
        "status": {
            "startTime": "2026-05-01T12:01:10Z",
            "conditions": [
                {
                    "type": "Failed",
                    "status": "True",
                    "reason": "DeadlineExceeded",
                    "lastTransitionTime": "2026-05-01T12:02:00Z",
                }
            ],
        },
    }
    _wire_kubectl(
        mocker,
        workloads_payload={"items": [workload]},
        pods_payload={"items": []},
        jobs_payload={"items": [child_job]},
    )

    ctx = KueueExecutionContextAdapter().discover_by_ids(["team-alpha/jobset-timeout-abc12"])[0]

    assert ctx["state"] == "TIMEOUT"
    assert ctx["kueue_state"] == "FINISHED_FAILED"
    assert ctx["time_limit"] == 1


def test_reused_jobset_name_without_verified_restart_evidence_is_skipped(mocker):
    """The child Job is selected by `jobset-name=training`, a reusable name.
    If it is actually owned by a *replacement* JobSet with a different uid
    than the one on the Workload's ownerReference, it must not be treated
    as this Workload's child Job."""
    workload = {
        "apiVersion": "kueue.x-k8s.io/v1beta1",
        "kind": "Workload",
        "metadata": {
            "name": "jobset-timeout-abc12",
            "namespace": "team-alpha",
            "uid": "workload-jobset-timeout",
            "creationTimestamp": "2026-05-01T12:00:00Z",
            "ownerReferences": [{"kind": "JobSet", "name": "training", "uid": "jobset-uid-OLD", "controller": True}],
        },
        "spec": {"podSets": []},
        "status": {
            "conditions": [
                {"type": "Admitted", "status": "True", "lastTransitionTime": "2026-05-01T12:01:00Z"},
                {
                    "type": "Finished",
                    "status": "True",
                    "reason": "Failed",
                    "lastTransitionTime": "2026-05-01T12:02:00Z",
                },
            ]
        },
    }
    # Same jobset-name label, but owned by a different (replacement) JobSet uid.
    replacement_child_job = {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": {
            "name": "training-workers-0",
            "namespace": "team-alpha",
            "labels": {
                "jobset.sigs.k8s.io/jobset-name": "training",
                "jobset.sigs.k8s.io/restart-attempt": "0",
            },
            "ownerReferences": [{"kind": "JobSet", "name": "training", "uid": "jobset-uid-NEW", "controller": True}],
        },
        "spec": {"activeDeadlineSeconds": 60},
        "status": {
            "conditions": [
                {
                    "type": "Failed",
                    "status": "True",
                    "reason": "DeadlineExceeded",
                    "lastTransitionTime": "2026-05-01T12:02:00Z",
                }
            ]
        },
    }
    _wire_kubectl(
        mocker,
        workloads_payload={"items": [workload]},
        pods_payload={"items": []},
        jobs_payload={"items": [replacement_child_job]},
    )

    contexts = KueueExecutionContextAdapter().discover_by_ids(["team-alpha/jobset-timeout-abc12"])

    # The replacement JobSet's restart identity and deadline cannot identify
    # the old Workload's attempt.
    assert contexts == []


def _jobset_workload_and_children(*, first_reason: str, second_reason: str) -> tuple[dict, list[dict]]:
    """Build a JobSet Workload with two children failing at different times.

    `first_reason` is on the child whose `Failed` condition transitions
    earliest; `second_reason` is on the child that fails afterward.
    """
    workload = {
        "apiVersion": "kueue.x-k8s.io/v1beta1",
        "kind": "Workload",
        "metadata": {
            "name": "jobset-mixed-abc12",
            "namespace": "team-alpha",
            "uid": "workload-jobset-mixed",
            "creationTimestamp": "2026-05-01T12:00:00Z",
            "ownerReferences": [{"kind": "JobSet", "name": "training", "uid": "jobset-uid", "controller": True}],
        },
        "spec": {"podSets": []},
        "status": {
            "conditions": [
                {"type": "Admitted", "status": "True", "lastTransitionTime": "2026-05-01T12:01:00Z"},
                {
                    "type": "Finished",
                    "status": "True",
                    "reason": "Failed",
                    "lastTransitionTime": "2026-05-01T12:05:00Z",
                },
            ]
        },
    }

    def _child(name: str, reason: str, transition_time: str) -> dict:
        return {
            "apiVersion": "batch/v1",
            "kind": "Job",
            "metadata": {
                "name": name,
                "namespace": "team-alpha",
                "uid": f"{name}-uid",
                "labels": {
                    "jobset.sigs.k8s.io/jobset-name": "training",
                    "jobset.sigs.k8s.io/restart-attempt": "0",
                },
                "ownerReferences": [{"kind": "JobSet", "name": "training", "uid": "jobset-uid", "controller": True}],
            },
            "spec": {},
            "status": {
                "startTime": "2026-05-01T12:01:10Z",
                "conditions": [
                    {"type": "Failed", "status": "True", "reason": reason, "lastTransitionTime": transition_time}
                ],
            },
        }

    children = [
        _child("training-workers-0", first_reason, "2026-05-01T12:02:00Z"),
        _child("training-workers-1", second_reason, "2026-05-01T12:04:00Z"),
    ]
    return workload, children


def test_jobset_mixed_child_failures_use_earliest_reason_not_deadline_exceeded(mocker):
    """A later DeadlineExceeded child must not override an earlier, different failure.

    Mirrors JobSet's own controller convention (findFirstFailedJob /
    findJobFailureTime): the earliest failing child is authoritative, with
    no special-casing of any particular reason.
    """
    workload, children = _jobset_workload_and_children(
        first_reason="BackoffLimitExceeded", second_reason="DeadlineExceeded"
    )
    _wire_kubectl(
        mocker,
        workloads_payload={"items": [workload]},
        pods_payload={"items": []},
        jobs_payload={"items": children},
    )

    ctx = KueueExecutionContextAdapter().discover_by_ids(["team-alpha/jobset-mixed-abc12"])[0]

    assert ctx["state"] == "FAILED"
    assert ctx["kueue_state"] == "FINISHED_FAILED"


def test_jobset_earliest_deadline_exceeded_wins_over_later_other_reason(mocker):
    """When the earliest-failing child is the DeadlineExceeded one, it wins --
    because it failed first, not because of any reason-specific preference."""
    workload, children = _jobset_workload_and_children(
        first_reason="DeadlineExceeded", second_reason="BackoffLimitExceeded"
    )
    _wire_kubectl(
        mocker,
        workloads_payload={"items": [workload]},
        pods_payload={"items": []},
        jobs_payload={"items": children},
    )

    ctx = KueueExecutionContextAdapter().discover_by_ids(["team-alpha/jobset-mixed-abc12"])[0]

    assert ctx["state"] == "TIMEOUT"
    assert ctx["kueue_state"] == "FINISHED_FAILED"


def test_failed_workload_node_lost_normalizes_to_node_fail(mocker):
    pods = deepcopy(PODS)
    failed_pod = pods["items"][1]
    failed_pod["status"] = {"phase": "Failed", "reason": "NodeLost"}
    _wire_kubectl(mocker, pods_payload=pods)

    ctx = KueueExecutionContextAdapter().discover_by_ids(["team-alpha/job-llama-7b-pretrain-xyz77"])[0]

    assert ctx["state"] == "NODE_FAIL"
    assert ctx["kueue_state"] == "FINISHED_FAILED"
    assert ctx["failed_node"] == "node001"


def test_disruption_target_pod_normalizes_admitted_workload_to_node_fail(mocker):
    workloads = deepcopy(WORKLOADS)
    workload = next(item for item in workloads["items"] if item["metadata"]["name"] == "job-still-running-qq01")
    workload["status"]["conditions"] = [
        condition for condition in workload["status"]["conditions"] if condition["type"] != "PodsReady"
    ]
    pods = deepcopy(PODS)
    pod = next(
        item
        for item in pods["items"]
        if item["metadata"]["labels"].get("batch.kubernetes.io/controller-uid") == "owner-1004"
    )
    pod["status"] = {
        "phase": "Failed",
        "conditions": [
            {
                "type": "DisruptionTarget",
                "status": "True",
                "reason": "DeletionByPodGC",
                "message": "PodGC: node no longer exists",
                "lastTransitionTime": "2026-05-02T08:05:00Z",
            }
        ],
    }
    _wire_kubectl(mocker, workloads_payload=workloads, pods_payload=pods)

    ctx = KueueExecutionContextAdapter().discover_by_ids(["team-alpha/job-still-running-qq01"])[0]

    assert ctx["state"] == "NODE_FAIL"
    assert ctx["kueue_state"] == "ADMITTED"
    assert ctx["failed_node"] == "node020"


def test_taint_manager_disruption_target_does_not_imply_node_failure(mocker):
    """DeletionByTaintManager only proves the node was unreachable/NotReady
    long enough for the NoExecute toleration window to expire - it does
    NOT prove the Node API object was ever deleted, unlike DeletionByPodGC.
    Treating it as node-loss evidence risks misclassifying transient
    unreachability or a routine eviction as a hardware failure, so it must
    not normalize the Workload to NODE_FAIL on its own.
    """
    workloads = deepcopy(WORKLOADS)
    workload = next(item for item in workloads["items"] if item["metadata"]["name"] == "job-still-running-qq01")
    workload["status"]["conditions"] = [
        condition for condition in workload["status"]["conditions"] if condition["type"] != "PodsReady"
    ]
    pods = deepcopy(PODS)
    pod = next(
        item
        for item in pods["items"]
        if item["metadata"]["labels"].get("batch.kubernetes.io/controller-uid") == "owner-1004"
    )
    pod["status"] = {
        "phase": "Running",
        "conditions": [
            {
                "type": "DisruptionTarget",
                "status": "True",
                "reason": "DeletionByTaintManager",
                "message": "Taint manager: deleting due to NoExecute taint",
                "lastTransitionTime": "2026-05-02T08:05:00Z",
            }
        ],
    }
    _wire_kubectl(mocker, workloads_payload=workloads, pods_payload=pods)

    ctx = KueueExecutionContextAdapter().discover_by_ids(["team-alpha/job-still-running-qq01"])[0]

    assert ctx["state"] == "ADMITTED"
    assert ctx["kueue_state"] == "ADMITTED"
    assert "failed_node" not in ctx


def test_evicted_workload_state_and_end_time(mocker):
    _wire_kubectl(mocker)
    contexts = KueueExecutionContextAdapter().discover_by_ids(["team-beta/job-hpl-bench-pp99"])
    ctx = contexts[0]
    # Evicted=True at 14:05 with reason=Preempted. No Finished condition,
    # so end_time falls back to the Evicted transition time.
    assert ctx["state"] == "PREEMPTED"
    assert ctx["kueue_state"] == "EVICTED_PREEMPTED"
    assert ctx["end_time"] == datetime(2026, 5, 1, 14, 5, 0, tzinfo=timezone.utc)
    assert ctx["nodes"] == ["node010"]
    # Hpl-bench has no batch/v1 Job owner in our fixture, so time_limit absent.
    assert "time_limit" not in ctx


@pytest.mark.parametrize(
    "reason",
    [
        "ClusterQueueStopped",
        "LocalQueueStopped",
        "PodsReadyTimeout",
        "AdmissionCheck",
        "Deactivated",
    ],
)
def test_noncanonical_eviction_reasons_normalize_to_evicted_for_service_fallback(mocker, reason):
    workloads = deepcopy(WORKLOADS)
    workload = next(item for item in workloads["items"] if item["metadata"]["name"] == "job-hpl-bench-pp99")
    evicted = next(condition for condition in workload["status"]["conditions"] if condition["type"] == "Evicted")
    evicted["reason"] = reason
    _wire_kubectl(mocker, workloads_payload=workloads)

    ctx = KueueExecutionContextAdapter().discover_by_ids(["team-beta/job-hpl-bench-pp99"])[0]

    assert ctx["state"] == "EVICTED"
    assert ctx["kueue_state"] == f"EVICTED_{reason.upper()}"


def test_topology_node_failure_eviction_normalizes_to_node_fail(mocker):
    workloads = deepcopy(WORKLOADS)
    workload = next(item for item in workloads["items"] if item["metadata"]["name"] == "job-hpl-bench-pp99")
    evicted = next(condition for condition in workload["status"]["conditions"] if condition["type"] == "Evicted")
    evicted["reason"] = "NodeFailures"
    _wire_kubectl(mocker, workloads_payload=workloads)

    ctx = KueueExecutionContextAdapter().discover_by_ids(["team-beta/job-hpl-bench-pp99"])[0]

    assert ctx["state"] == "NODE_FAIL"
    assert ctx["kueue_state"] == "EVICTED_NODEFAILURES"


def test_native_requeued_condition_takes_precedence_over_retryable_eviction(mocker):
    workloads = deepcopy(WORKLOADS)
    workload = next(item for item in workloads["items"] if item["metadata"]["name"] == "job-hpl-bench-pp99")
    evicted = next(condition for condition in workload["status"]["conditions"] if condition["type"] == "Evicted")
    evicted["reason"] = "PodsReadyTimeout"
    workload["status"]["conditions"].append(
        {
            "type": "Requeued",
            "status": "True",
            "reason": "BackoffFinished",
            "lastTransitionTime": "2026-05-01T14:06:00Z",
        }
    )
    _wire_kubectl(mocker, workloads_payload=workloads)

    ctx = KueueExecutionContextAdapter().discover_by_ids(["team-beta/job-hpl-bench-pp99"])[0]

    assert ctx["state"] == "REQUEUED"
    assert ctx["kueue_state"] == "EVICTED_PODSREADYTIMEOUT"


def test_stale_requeued_condition_does_not_override_readmission(mocker):
    """A workload readmitted after eviction must report RUNNING, not REQUEUED,
    even though its Requeued=True condition from the earlier eviction is
    still present (Kueue does not retroactively clear it)."""
    workloads = deepcopy(WORKLOADS)
    workload = next(item for item in workloads["items"] if item["metadata"]["name"] == "job-hpl-bench-pp99")
    workload["status"]["conditions"] = [
        {"type": "Admitted", "status": "True", "reason": "Admitted", "lastTransitionTime": "2026-05-01T14:10:00Z"},
        {"type": "PodsReady", "status": "True", "lastTransitionTime": "2026-05-01T14:11:00Z"},
        {"type": "Evicted", "status": "False", "reason": "Preempted", "lastTransitionTime": "2026-05-01T14:10:00Z"},
        {
            "type": "Requeued",
            "status": "True",
            "reason": "BackoffFinished",
            "lastTransitionTime": "2026-05-01T14:06:00Z",
        },
    ]
    _wire_kubectl(mocker, workloads_payload=workloads)

    ctx = KueueExecutionContextAdapter().discover_by_ids(["team-beta/job-hpl-bench-pp99"])[0]

    assert ctx["state"] == "RUNNING"
    assert ctx["kueue_state"] == "RUNNING"


def test_stale_requeued_condition_does_not_override_finished_timeout(mocker):
    """A workload that later finishes as TIMEOUT must not get stuck on a
    stale Requeued=True condition from an earlier eviction/readmission
    cycle."""
    workloads = deepcopy(WORKLOADS)
    workload = next(item for item in workloads["items"] if item["metadata"]["name"] == "job-hpl-bench-pp99")
    workload["status"]["conditions"] = [
        {"type": "Admitted", "status": "True", "reason": "Admitted", "lastTransitionTime": "2026-05-01T14:10:00Z"},
        {"type": "Evicted", "status": "False", "reason": "Preempted", "lastTransitionTime": "2026-05-01T14:10:00Z"},
        {
            "type": "Requeued",
            "status": "True",
            "reason": "BackoffFinished",
            "lastTransitionTime": "2026-05-01T14:06:00Z",
        },
        {"type": "Finished", "status": "True", "reason": "Failed", "lastTransitionTime": "2026-05-01T14:20:00Z"},
    ]
    jobs = deepcopy(JOBS)
    hpl_bench_job = next(item for item in jobs["items"] if item["metadata"]["name"] == "hpl-bench")
    hpl_bench_job["status"] = {
        "conditions": [
            {
                "type": "Failed",
                "status": "True",
                "reason": "DeadlineExceeded",
                "lastTransitionTime": "2026-05-01T14:19:00Z",
            }
        ]
    }
    _wire_kubectl(mocker, workloads_payload=workloads, jobs_payload=jobs)

    ctx = KueueExecutionContextAdapter().discover_by_ids(["team-beta/job-hpl-bench-pp99"])[0]

    assert ctx["state"] == "TIMEOUT"
    assert ctx["kueue_state"] == "FINISHED_FAILED"


def test_rejected_admission_check_preserves_native_eviction_state(mocker):
    workloads = deepcopy(WORKLOADS)
    workload = next(item for item in workloads["items"] if item["metadata"]["name"] == "job-hpl-bench-pp99")
    evicted = next(condition for condition in workload["status"]["conditions"] if condition["type"] == "Evicted")
    evicted["reason"] = "Deactivated"
    workload["status"]["admissionChecks"] = [{"name": "provisioning", "state": "Rejected"}]
    _wire_kubectl(mocker, workloads_payload=workloads)

    ctx = KueueExecutionContextAdapter().discover_by_ids(["team-beta/job-hpl-bench-pp99"])[0]

    assert ctx["state"] == "EVICTED"
    assert ctx["kueue_state"] == "EVICTED_DEACTIVATED"


def test_preemption_takes_precedence_over_node_loss_evidence(mocker):
    pods = deepcopy(PODS)
    pod = next(
        item
        for item in pods["items"]
        if item["metadata"]["labels"].get("batch.kubernetes.io/controller-uid") == "owner-1003"
    )
    pod["status"] = {"phase": "Failed", "reason": "NodeLost"}
    _wire_kubectl(mocker, pods_payload=pods)

    ctx = KueueExecutionContextAdapter().discover_by_ids(["team-beta/job-hpl-bench-pp99"])[0]

    assert ctx["state"] == "PREEMPTED"
    assert ctx["kueue_state"] == "EVICTED_PREEMPTED"
    assert ctx["failed_node"] == "node010"


def test_preempted_condition_normalizes_to_preempted(mocker):
    workloads = deepcopy(WORKLOADS)
    workload = next(item for item in workloads["items"] if item["metadata"]["name"] == "job-hpl-bench-pp99")
    workload["status"]["conditions"] = [
        condition for condition in workload["status"]["conditions"] if condition["type"] != "Evicted"
    ]
    _wire_kubectl(mocker, workloads_payload=workloads)

    ctx = KueueExecutionContextAdapter().discover_by_ids(["team-beta/job-hpl-bench-pp99"])[0]

    assert ctx["state"] == "PREEMPTED"
    assert ctx["kueue_state"] == "PREEMPTED"


def test_running_workload_substitutes_now_for_end_time(mocker):
    _wire_kubectl(mocker)
    before = datetime.now(tz=timezone.utc)
    contexts = KueueExecutionContextAdapter().discover_by_ids(["team-alpha/job-still-running-qq01"])
    after = datetime.now(tz=timezone.utc)
    ctx = contexts[0]
    assert ctx["state"] == "RUNNING"
    # end_time was substituted from now() because Finished hasn't fired yet.
    assert before <= ctx["end_time"] <= after
    assert ctx["start_time"] == datetime(2026, 5, 2, 8, 0, 0, tzinfo=timezone.utc)


@pytest.mark.parametrize(
    ("conditions", "expected_state"),
    [
        ([], "PENDING"),
        (
            [{"type": "QuotaReserved", "status": "True", "lastTransitionTime": "2026-05-02T09:00:00Z"}],
            "QUOTA_RESERVED",
        ),
        (
            [{"type": "Admitted", "status": "True", "lastTransitionTime": "2026-05-02T09:01:00Z"}],
            "ADMITTED",
        ),
    ],
    ids=["pending", "quota-reserved", "admitted"],
)
def test_pre_execution_states_pass_through_for_service_fallback(mocker, conditions, expected_state):
    workloads = deepcopy(WORKLOADS)
    workload = next(item for item in workloads["items"] if item["metadata"]["name"] == "job-pending-quota-rr11")
    workload["status"] = {"conditions": conditions}
    _wire_kubectl(mocker, workloads_payload=workloads)

    contexts = KueueExecutionContextAdapter().discover_by_ids(["team-alpha/job-pending-quota-rr11"])

    assert len(contexts) == 1
    assert contexts[0]["state"] == expected_state


def test_discover_by_ids_skips_missing_workload(mocker):
    """kubectl returning non-zero (NotFound) must come back as [] for that id."""
    _wire_kubectl(mocker)
    contexts = KueueExecutionContextAdapter().discover_by_ids(["team-alpha/does-not-exist"])
    assert contexts == []


def test_bare_id_rejected_without_namespace_config():
    """Bare names without a configured namespace are ambiguous and rejected."""
    with pytest.raises(ValueError, match="missing a namespace"):
        KueueExecutionContextAdapter().discover_by_ids(["job-train-mnist-abc12"])


def test_bare_id_works_when_namespace_configured(mocker):
    _wire_kubectl(mocker)
    eca = KueueExecutionContextAdapter(namespace="team-alpha")
    ctxs = eca.discover_by_ids(["job-train-mnist-abc12"])
    assert len(ctxs) == 1
    assert ctxs[0]["namespace"] == "team-alpha"


def test_discover_by_time_range_filters_window(mocker):
    _wire_kubectl(mocker)
    eca = KueueExecutionContextAdapter()
    # Window that overlaps only the May-1 workloads, not the May-2 ones.
    start = datetime(2026, 5, 1, 0, 0, 0, tzinfo=timezone.utc)
    end = datetime(2026, 5, 1, 23, 59, 0, tzinfo=timezone.utc)
    contexts = eca.discover_by_time_range(start, end)
    names = {c["name"] for c in contexts}
    assert names == {
        "job-train-mnist-abc12",
        "job-llama-7b-pretrain-xyz77",
        "job-hpl-bench-pp99",
    }


def test_discover_by_time_range_intersects_nodelist(mocker):
    _wire_kubectl(mocker)
    eca = KueueExecutionContextAdapter()
    start = datetime(2026, 5, 1, 0, 0, 0, tzinfo=timezone.utc)
    end = datetime(2026, 5, 2, 23, 59, 0, tzinfo=timezone.utc)
    contexts = eca.discover_by_time_range(start, end, nodelist=["node002"])
    names = {c["name"] for c in contexts}
    # Only the llama workload's pods landed on node002.
    assert names == {"job-llama-7b-pretrain-xyz77"}


def test_adapter_constructs_kubernetes_client_with_kubeconfig_and_context(mocker):
    """`kubeconfig`/`context`/`timeout_seconds` must reach the underlying
    `KubernetesClient` unchanged, so it loads the right kubeconfig/context."""
    client_cls = mocker.patch(
        "attribution_blueprint.connectors.execution_contexts.kueue.connector.KubernetesClient",
        return_value=_FakeKubernetesClient(),
    )
    KueueExecutionContextAdapter(
        kubeconfig="/tmp/kc",
        context="kind-kueue-demo",
        timeout_seconds=42,
    )
    client_cls.assert_called_once_with(
        kubeconfig="/tmp/kc",
        context="kind-kueue-demo",
        timeout_seconds=42,
    )


def test_namespace_scoped_list_passes_namespace_not_none(mocker):
    fake = _wire_kubectl(mocker)
    eca = KueueExecutionContextAdapter(namespace="team-alpha")
    start = datetime(2026, 5, 1, 0, 0, 0, tzinfo=timezone.utc)
    end = datetime(2026, 5, 2, 0, 0, 0, tzinfo=timezone.utc)
    eca.discover_by_time_range(start, end)
    listing_call = fake.calls[0]
    assert listing_call["kind"] == "workloads"
    assert listing_call["namespace"] == "team-alpha"


def test_unscoped_list_passes_namespace_none(mocker):
    fake = _wire_kubectl(mocker)
    eca = KueueExecutionContextAdapter()
    start = datetime(2026, 5, 1, 0, 0, 0, tzinfo=timezone.utc)
    end = datetime(2026, 5, 2, 0, 0, 0, tzinfo=timezone.utc)
    eca.discover_by_time_range(start, end)
    listing_call = fake.calls[0]
    assert listing_call["namespace"] is None


def test_namespace_scoped_discovery_excludes_other_namespaces(mocker):
    """A namespace-scoped adapter must only see Workloads (and their Pods)
    in its configured namespace, exercising the same scoping the real API
    server enforces when a namespace is supplied to `list`."""
    _wire_kubectl(mocker)
    eca = KueueExecutionContextAdapter(namespace="team-alpha")
    start = datetime(2026, 5, 1, 0, 0, 0, tzinfo=timezone.utc)
    end = datetime(2026, 5, 2, 23, 59, 0, tzinfo=timezone.utc)

    contexts = eca.discover_by_time_range(start, end)

    assert "job-hpl-bench-pp99" not in {c["name"] for c in contexts}
    assert all(c["namespace"] == "team-alpha" for c in contexts)


def test_denied_workload_list_fails_discovery(mocker):
    """Required reads (unlike optional Event recovery) must never be
    swallowed: a failed Workload listing fails discovery outright."""
    _wire_failing_kind(mocker, failing_kinds={"workloads"}, error=KubernetesClientError("Forbidden"))
    eca = KueueExecutionContextAdapter()
    with pytest.raises(KubernetesClientError, match="Forbidden"):
        eca.discover_by_time_range(
            datetime(2026, 5, 1, tzinfo=timezone.utc),
            datetime(2026, 5, 2, tzinfo=timezone.utc),
        )


def test_missing_workload_is_skipped(mocker):
    _wire_kubectl(mocker, workloads_payload={"items": []})

    assert KueueExecutionContextAdapter().discover_by_ids(["team-alpha/gone"]) == []


def test_denied_owner_job_lookup_fails_discovery(mocker):
    _wire_failing_kind(mocker, failing_kinds={"job"}, error=KubernetesClientError("Forbidden"))

    with pytest.raises(KubernetesClientError, match="Forbidden"):
        KueueExecutionContextAdapter().discover_by_ids(["team-alpha/job-train-mnist-abc12"])


def test_denied_pod_list_fails_discovery(mocker):
    _wire_failing_kind(mocker, failing_kinds={"pods"}, error=KubernetesClientError("Forbidden"))

    with pytest.raises(KubernetesClientError, match="Forbidden"):
        KueueExecutionContextAdapter().discover_by_ids(["team-alpha/job-train-mnist-abc12"])


def test_denied_jobset_child_job_list_fails_discovery(mocker):
    workload = {
        "metadata": {
            "name": "jobset-training",
            "namespace": "team-alpha",
            "uid": "workload-jobset",
            "creationTimestamp": "2026-05-01T12:00:00Z",
            "ownerReferences": [
                {"kind": "JobSet", "name": "training", "uid": "jobset-uid", "controller": True},
            ],
        },
        "spec": {},
        "status": {},
    }
    _wire_failing_kind(
        mocker,
        failing_kinds={"jobs"},
        error=KubernetesClientError("Forbidden"),
        workloads_payload={"items": [workload]},
        pods_payload={"items": []},
        jobs_payload={"items": []},
    )

    with pytest.raises(KubernetesClientError, match="Forbidden"):
        KueueExecutionContextAdapter().discover_by_ids(["team-alpha/jobset-training"])


def test_finished_state_wins_over_earlier_evicted(mocker):
    """A workload that was evicted earlier in its lifetime but finished later
    must report FINISHED_*, not EVICTED_*. Mirrors Slurm's terminal-state-wins
    rule."""
    payload = {
        "items": [
            {
                "apiVersion": "kueue.x-k8s.io/v1beta1",
                "kind": "Workload",
                "metadata": {
                    "name": "recovered",
                    "namespace": "team-alpha",
                    "uid": "uid-rec-1",
                    "creationTimestamp": "2026-05-03T11:59:00Z",
                },
                "spec": {"queueName": "q"},
                "status": {
                    "conditions": [
                        {"type": "Admitted", "status": "True", "lastTransitionTime": "2026-05-03T12:00:00Z"},
                        {
                            "type": "Evicted",
                            "status": "True",
                            "lastTransitionTime": "2026-05-03T12:05:00Z",
                            "reason": "PodsReadyTimeout",
                        },
                        {"type": "Admitted", "status": "True", "lastTransitionTime": "2026-05-03T12:10:00Z"},
                        {
                            "type": "Finished",
                            "status": "True",
                            "lastTransitionTime": "2026-05-03T12:30:00Z",
                            "reason": "Succeeded",
                        },
                    ]
                },
            }
        ]
    }
    pods = {"items": []}
    _wire_kubectl(mocker, workloads_payload=payload, pods_payload=pods, jobs_payload={"items": []})
    contexts = KueueExecutionContextAdapter().discover_by_time_range(
        datetime(2026, 5, 3, tzinfo=timezone.utc),
        datetime(2026, 5, 4, tzinfo=timezone.utc),
    )
    assert len(contexts) == 1
    assert contexts[0]["state"] == "COMPLETED"
    assert contexts[0]["kueue_state"] == "FINISHED_SUCCEEDED"


def test_missing_uid_workload_skipped(mocker):
    payload = {
        "items": [
            {
                "apiVersion": "kueue.x-k8s.io/v1beta1",
                "kind": "Workload",
                "metadata": {"name": "no-uid", "namespace": "team-alpha"},
                "spec": {},
                "status": {"conditions": []},
            }
        ]
    }
    _wire_kubectl(mocker, workloads_payload=payload, pods_payload={"items": []}, jobs_payload={"items": []})
    contexts = KueueExecutionContextAdapter().discover_by_time_range(
        datetime(2026, 5, 1, tzinfo=timezone.utc),
        datetime(2026, 5, 4, tzinfo=timezone.utc),
    )
    assert contexts == []


def test_pods_filtered_by_batch_controller_uid_not_workload_uid_or_kueue_label(mocker):
    """Regression for two related bugs:

      1) Looking up pods by the Workload's `metadata.uid` returns zero pods
         on a real cluster (the original POC bug, masked by fixtures that
         conflated Workload UID with the label value).
      2) Looking up pods by Kueue's `kueue.x-k8s.io/job-uid` ALSO returns
         zero pods - per the Kueue docs that label is set on the Workload,
         not on its pods. The pods carry the standard Kubernetes
         Job-controller label `batch.kubernetes.io/controller-uid=<job uid>`.

    Only the pod carrying `batch.kubernetes.io/controller-uid` whose value
    is the owner Job's UID must be associated with this workload."""
    workloads = {
        "items": [
            {
                "apiVersion": "kueue.x-k8s.io/v1beta1",
                "kind": "Workload",
                "metadata": {
                    "name": "regression",
                    "namespace": "team-alpha",
                    "uid": "WORKLOAD-UID-1",
                    "creationTimestamp": "2026-05-10T11:59:00Z",
                    "ownerReferences": [
                        {
                            "apiVersion": "batch/v1",
                            "kind": "Job",
                            "name": "regr",
                            "uid": "JOB-UID-1",
                            "controller": True,
                        }
                    ],
                },
                "spec": {"queueName": "q"},
                "status": {
                    "conditions": [
                        {"type": "Admitted", "status": "True", "lastTransitionTime": "2026-05-10T12:00:00Z"},
                        {
                            "type": "Finished",
                            "status": "True",
                            "lastTransitionTime": "2026-05-10T12:30:00Z",
                            "reason": "Succeeded",
                        },
                    ]
                },
            }
        ]
    }
    pods = {
        "items": [
            {
                "apiVersion": "v1",
                "kind": "Pod",
                "metadata": {
                    "name": "p-batch-controller-uid",
                    "namespace": "team-alpha",
                    "uid": "pod-batch-controller-uid",
                    "labels": {
                        "batch.kubernetes.io/controller-uid": "JOB-UID-1",
                        "batch.kubernetes.io/job-name": "regr",
                    },
                },
                "spec": {"nodeName": "node-correct"},
                "status": {"phase": "Succeeded"},
            },
            {
                "apiVersion": "v1",
                "kind": "Pod",
                "metadata": {
                    "name": "p-kueue-label-only",
                    "namespace": "team-alpha",
                    "uid": "pod-kueue-label-only",
                    # Pod that ONLY carries the kueue label (with the owner
                    # job uid as value) - must NOT match, because pods
                    # don't actually carry this label in real clusters and
                    # the connector keys off the batch controller-uid label.
                    "labels": {"kueue.x-k8s.io/job-uid": "JOB-UID-1"},
                },
                "spec": {"nodeName": "node-wrong-kueue-label"},
                "status": {"phase": "Succeeded"},
            },
            {
                "apiVersion": "v1",
                "kind": "Pod",
                "metadata": {
                    "name": "p-workload-uid",
                    "namespace": "team-alpha",
                    "uid": "pod-workload-uid",
                    # batch label present but value is the Workload UID,
                    # not the owner Job UID - must NOT match.
                    "labels": {"batch.kubernetes.io/controller-uid": "WORKLOAD-UID-1"},
                },
                "spec": {"nodeName": "node-wrong-workload-uid"},
                "status": {"phase": "Succeeded"},
            },
        ]
    }
    jobs = {
        "items": [
            {
                "apiVersion": "batch/v1",
                "kind": "Job",
                "metadata": {"name": "regr", "namespace": "team-alpha", "uid": "JOB-UID-1"},
                "spec": {},
            }
        ]
    }
    _wire_kubectl(mocker, workloads_payload=workloads, pods_payload=pods, jobs_payload=jobs)
    ctxs = KueueExecutionContextAdapter().discover_by_ids(["team-alpha/regression"])
    assert len(ctxs) == 1
    assert ctxs[0]["nodes"] == ["node-correct"]


@pytest.mark.parametrize(
    ("live_pod_uid", "expected_nodes", "expected_pod_names"),
    [
        pytest.param("POD-UID-1", ["node-a"], ["trainer"], id="owner_pod"),
        pytest.param("POD-UID-REPLACEMENT", [], [], id="same_name_pod_with_another_uid"),
    ],
)
def test_plain_pod_workload_takes_placement_only_from_its_uid_matched_owner_pod(
    mocker, live_pod_uid, expected_nodes, expected_pod_names
):
    """Kueue creates a Workload for one plain Pod with that Pod as its
    controller owner. The Pod carries no Job label, and its name can be reused
    by a later Pod, so only the owner reference UID ties it to the Workload."""
    workloads = {
        "items": [
            {
                "apiVersion": "kueue.x-k8s.io/v1beta1",
                "kind": "Workload",
                "metadata": {
                    "name": "pod-trainer-0a1b2",
                    "namespace": "team-alpha",
                    "uid": "WORKLOAD-UID-1",
                    "creationTimestamp": "2026-05-10T11:59:00Z",
                    "ownerReferences": [
                        {"apiVersion": "v1", "kind": "Pod", "name": "trainer", "uid": "POD-UID-1", "controller": True}
                    ],
                },
                "spec": {"queueName": "q"},
                "status": {
                    "conditions": [
                        {"type": "Admitted", "status": "True", "lastTransitionTime": "2026-05-10T12:00:00Z"},
                        {
                            "type": "Finished",
                            "status": "True",
                            "lastTransitionTime": "2026-05-10T12:30:00Z",
                            "reason": "Succeeded",
                        },
                    ]
                },
            }
        ]
    }
    pods = {
        "items": [
            {
                "apiVersion": "v1",
                "kind": "Pod",
                "metadata": {
                    "name": "trainer",
                    "namespace": "team-alpha",
                    "uid": live_pod_uid,
                    "creationTimestamp": "2026-05-10T11:59:00Z",
                    "labels": {"kueue.x-k8s.io/managed": "true"},
                },
                "spec": {"nodeName": "node-a"},
                "status": {"phase": "Succeeded", "startTime": "2026-05-10T12:00:05Z"},
            }
        ]
    }
    _wire_kubectl(mocker, workloads_payload=workloads, pods_payload=pods, jobs_payload={"items": []})

    ctx = KueueExecutionContextAdapter().discover_by_ids(["team-alpha/pod-trainer-0a1b2"])[0]

    assert ctx["state"] == "COMPLETED"
    assert ctx["nodes"] == expected_nodes
    assert ctx.get("pod_names", []) == expected_pod_names


def test_pod_group_workload_takes_placement_only_from_its_uid_matched_owner_pods(mocker):
    """Kueue creates one Workload for a pod group, named after the group and
    owned by every member Pod without a controller owner. A Pod that carries
    the same group label but is not an owner, such as one left over from an
    earlier group of the same name, must not contribute placement."""

    def group_pod(name: str, uid: str, node: str) -> dict:
        return {
            "apiVersion": "v1",
            "kind": "Pod",
            "metadata": {
                "name": name,
                "namespace": "team-alpha",
                "uid": uid,
                "creationTimestamp": "2026-05-10T11:59:00Z",
                "labels": {"kueue.x-k8s.io/managed": "true", "kueue.x-k8s.io/pod-group-name": "sample-group"},
            },
            "spec": {"nodeName": node},
            "status": {"phase": "Succeeded", "startTime": "2026-05-10T12:00:05Z"},
        }

    workloads = {
        "items": [
            {
                "apiVersion": "kueue.x-k8s.io/v1beta1",
                "kind": "Workload",
                "metadata": {
                    "name": "sample-group",
                    "namespace": "team-alpha",
                    "uid": "WORKLOAD-UID-1",
                    "creationTimestamp": "2026-05-10T11:59:00Z",
                    "ownerReferences": [
                        {"apiVersion": "v1", "kind": "Pod", "name": "sample-group-0", "uid": "POD-UID-0"},
                        {"apiVersion": "v1", "kind": "Pod", "name": "sample-group-1", "uid": "POD-UID-1"},
                    ],
                },
                "spec": {"queueName": "q"},
                "status": {
                    "conditions": [
                        {"type": "Admitted", "status": "True", "lastTransitionTime": "2026-05-10T12:00:00Z"},
                        {
                            "type": "Finished",
                            "status": "True",
                            "lastTransitionTime": "2026-05-10T12:30:00Z",
                            "reason": "Succeeded",
                        },
                    ]
                },
            }
        ]
    }
    pods = {
        "items": [
            group_pod("sample-group-0", "POD-UID-0", "node-a"),
            group_pod("sample-group-1", "POD-UID-1", "node-b"),
            group_pod("sample-group-stale", "POD-UID-STALE", "node-c"),
        ]
    }
    _wire_kubectl(mocker, workloads_payload=workloads, pods_payload=pods, jobs_payload={"items": []})

    ctx = KueueExecutionContextAdapter().discover_by_ids(["team-alpha/sample-group"])[0]

    assert ctx["state"] == "COMPLETED"
    assert sorted(ctx["nodes"]) == ["node-a", "node-b"]
    assert sorted(ctx["pod_names"]) == ["sample-group-0", "sample-group-1"]


def test_missing_live_pods_are_recovered_from_uid_matched_events(mocker):
    """A completed Job may retain its Workload after its pod is deleted.

    Recover the pod from an aggregated, exact owner-UID SuccessfulCreate Event
    and its node from the corresponding scheduler Event. An Event for an older
    Job with the same name must not leak into the recreated Job's attempt.
    """
    events = {
        "items": [
            {
                "metadata": {"creationTimestamp": "2026-05-01T12:00:05Z"},
                "involvedObject": {
                    "kind": "Job",
                    "namespace": "team-alpha",
                    "name": "train-mnist",
                    "uid": "owner-OLD",
                },
                "reason": "SuccessfulCreate",
                "message": "Created pod: train-mnist-old",
                "lastTimestamp": "2026-05-01T12:00:05Z",
            },
            {
                "metadata": {"creationTimestamp": "2026-05-01T12:00:06Z"},
                "involvedObject": {
                    "kind": "Pod",
                    "namespace": "team-alpha",
                    "name": "train-mnist-old",
                    "uid": "pod-OLD",
                },
                "reason": "Scheduled",
                "message": "Successfully assigned team-alpha/train-mnist-old to node-old",
                "lastTimestamp": "2026-05-01T12:00:06Z",
            },
            {
                "metadata": {"creationTimestamp": "2026-05-01T12:00:10Z"},
                "involvedObject": {
                    "kind": "Job",
                    "namespace": "team-alpha",
                    "name": "train-mnist",
                    "uid": "owner-1001",
                },
                "reason": "SuccessfulCreate",
                "message": "(combined from similar events): Created pod: train-mnist-new",
                "lastTimestamp": "2026-05-01T12:00:10Z",
            },
            {
                "metadata": {"creationTimestamp": "2026-05-01T12:00:11Z"},
                "involvedObject": {
                    "kind": "Pod",
                    "namespace": "team-alpha",
                    "name": "train-mnist-new",
                    "uid": "pod-NEW",
                },
                "reason": "Scheduled",
                "message": "Successfully assigned team-alpha/train-mnist-new to node-new",
                "lastTimestamp": "2026-05-01T12:00:11Z",
            },
        ]
    }
    _wire_kubectl(mocker, pods_payload={"items": []}, events_payload=events)

    # Fixture end_time is fixed in the past; disable the age gate so this
    # test isn't coupled to wall-clock time.
    eca = KueueExecutionContextAdapter(event_max_age_seconds=2**31)
    ctx = eca.discover_by_ids(["team-alpha/job-train-mnist-abc12"])[0]

    assert ctx["pod_names"] == ["train-mnist-new"]
    assert ctx["nodes"] == ["node-new"]


@pytest.mark.parametrize(
    "failing_reason, expected_pods, expected_nodes",
    [
        ("SuccessfulCreate", None, []),
        ("Scheduled", ["train-mnist-new"], []),
    ],
    ids=["creation-events-fail", "scheduled-events-fail"],
)
def test_failed_event_query_is_skipped_not_fatal(mocker, failing_reason, expected_pods, expected_nodes):
    """Events are optional evidence: a failed Event query degrades the
    recovered pods/nodes instead of failing discovery."""
    events = {
        "items": [
            {
                "metadata": {"creationTimestamp": "2026-05-01T12:00:10Z"},
                "involvedObject": {
                    "kind": "Job",
                    "namespace": "team-alpha",
                    "name": "train-mnist",
                    "uid": "owner-1001",
                },
                "reason": "SuccessfulCreate",
                "message": "Created pod: train-mnist-new",
                "lastTimestamp": "2026-05-01T12:00:10Z",
            },
            {
                "metadata": {"creationTimestamp": "2026-05-01T12:00:11Z"},
                "involvedObject": {
                    "kind": "Pod",
                    "namespace": "team-alpha",
                    "name": "train-mnist-new",
                    "uid": "pod-NEW",
                },
                "reason": "Scheduled",
                "message": "Successfully assigned team-alpha/train-mnist-new to node-new",
                "lastTimestamp": "2026-05-01T12:00:11Z",
            },
        ]
    }
    fake = _FakeKubernetesClient(pods_payload={"items": []}, events_payload=events)
    reader = _FailingKindReader(
        fake,
        KubernetesClientError("Forbidden"),
        lambda kind, args: kind == "events" and f"reason={failing_reason}" in (args.get("field_selector") or ""),
    )
    mocker.patch(
        "attribution_blueprint.connectors.execution_contexts.kueue.connector.KubernetesClient",
        return_value=reader,
    )
    warning = mocker.patch("attribution_blueprint.connectors.execution_contexts.kueue.connector.logger.warning")

    eca = KueueExecutionContextAdapter(event_max_age_seconds=2**31)
    ctx = eca.discover_by_ids(["team-alpha/job-train-mnist-abc12"])[0]

    assert ctx.get("pod_names") == expected_pods
    assert ctx["nodes"] == expected_nodes
    assert any("event lookup" in str(call.args[0]) for call in warning.call_args_list)


def test_event_recovery_skipped_for_workloads_older_than_max_age(mocker):
    """A workload whose end_time is older than `event_max_age_seconds` skips
    Event recovery entirely (no `kubectl get events` calls), even though
    recoverable Events exist, since they've almost certainly expired."""
    events = {
        "items": [
            {
                "metadata": {"creationTimestamp": "2026-05-01T12:00:10Z"},
                "involvedObject": {
                    "kind": "Job",
                    "namespace": "team-alpha",
                    "name": "train-mnist",
                    "uid": "owner-1001",
                },
                "reason": "SuccessfulCreate",
                "message": "Created pod: train-mnist-new",
                "lastTimestamp": "2026-05-01T12:00:10Z",
            },
        ]
    }
    fake = _wire_kubectl(mocker, pods_payload={"items": []}, events_payload=events)

    eca = KueueExecutionContextAdapter(event_max_age_seconds=1)
    ctx = eca.discover_by_ids(["team-alpha/job-train-mnist-abc12"])[0]

    assert "pod_names" not in ctx
    assert ctx["nodes"] == []
    assert not any(call["kind"] in ("event", "events") for call in fake.calls)


def test_missing_pod_and_node_lists_are_reported_when_events_cannot_recover_them(mocker):
    warning = mocker.patch("attribution_blueprint.connectors.execution_contexts.kueue.connector.logger.warning")
    _wire_kubectl(mocker, pods_payload={"items": []}, events_payload={"items": []})

    ctx = KueueExecutionContextAdapter().discover_by_ids(["team-alpha/job-train-mnist-abc12"])[0]

    assert "pod_names" not in ctx
    assert ctx["nodes"] == []
    warning.assert_any_call(
        "workload team-alpha/job-train-mnist-abc12: "
        "pod list and node list unavailable from live pods and Kubernetes Events"
    )


def test_pod_selector_uses_batch_controller_uid_label(mocker):
    """The label selector the adapter sends must be
    `batch.kubernetes.io/controller-uid=<owner-job-uid>`. Kueue's own label
    (`kueue.x-k8s.io/job-uid`) is set on Workloads, not pods - using it as
    a pod selector matches zero pods on a real cluster."""
    fake = _wire_kubectl(mocker)
    KueueExecutionContextAdapter().discover_by_ids(["team-alpha/job-train-mnist-abc12"])
    pod_calls = [call for call in fake.calls if call["kind"] == "pods" and call["label_selector"]]
    assert pod_calls, "expected at least one pod list query with a label selector"
    selector = pod_calls[0]["label_selector"]
    assert selector.startswith("batch.kubernetes.io/controller-uid=")
    assert "kueue.x-k8s.io/job-uid" not in selector


def test_collect_pod_evidence_rejects_unlabelled_and_mismatched_pods():
    """Defensive filter: pods without the batch.kubernetes.io/controller-uid
    label (or with a different value) must never count toward a workload's
    evidence, even if they leaked into the input list. Previously the
    filter accepted `None` (unlabelled) as a match, which would associate
    any foreign pod that bypassed the server-side label selector."""
    from attribution_blueprint.connectors.execution_contexts.kueue.connector import _collect_pod_evidence, _PodSelector

    ns = "team-a"
    pods = [
        {
            "metadata": {"namespace": ns, "labels": {"batch.kubernetes.io/controller-uid": "owner-A"}},
            "spec": {"nodeName": "n-good"},
        },
        {"metadata": {"namespace": ns, "labels": {}}, "spec": {"nodeName": "n-unlabelled"}},
        {
            "metadata": {"namespace": ns, "labels": {"batch.kubernetes.io/controller-uid": "owner-B"}},
            "spec": {"nodeName": "n-other"},
        },
    ]
    selector = _PodSelector(ns, label=("batch.kubernetes.io/controller-uid", "owner-A"))
    nodes, failed_node, _, _, _, _, _ = _collect_pod_evidence(pods, selector)
    assert nodes == ["n-good"]
    assert failed_node is None


def test_discover_by_time_range_skips_pod_and_job_fetches_for_out_of_window_workloads(mocker):
    """`discover_by_time_range` parses workload timestamps cheaply, applies
    the [start, end] window filter, and only THEN fetches pods + owner Jobs for the
    survivors. Previously every workload in the cluster-wide listing took N
    kubectl round-trips up front, even when 99% were obviously outside the
    window. With long-running clusters this turned a millisecond query into
    minutes."""

    def _wl(name: str, ns: str, uid: str, owner_uid: str, owner_name: str, day: int) -> dict:
        return {
            "apiVersion": "kueue.x-k8s.io/v1beta1",
            "kind": "Workload",
            "metadata": {
                "name": name,
                "namespace": ns,
                "uid": uid,
                "creationTimestamp": f"2026-05-{day:02d}T11:59:00Z",
                "ownerReferences": [
                    {
                        "apiVersion": "batch/v1",
                        "kind": "Job",
                        "name": owner_name,
                        "uid": owner_uid,
                        "controller": True,
                    }
                ],
            },
            "spec": {"queueName": "q"},
            "status": {
                "conditions": [
                    {"type": "Admitted", "status": "True", "lastTransitionTime": f"2026-05-{day:02d}T12:00:00Z"},
                    {
                        "type": "Finished",
                        "status": "True",
                        "lastTransitionTime": f"2026-05-{day:02d}T12:30:00Z",
                        "reason": "Succeeded",
                    },
                ]
            },
        }

    workloads = {
        "items": [
            _wl("in-window", "team-alpha", "uid-in", "owner-in", "job-in", 1),
            _wl("out-of-window-1", "team-alpha", "uid-out1", "owner-out1", "job-out1", 10),
            _wl("out-of-window-2", "team-alpha", "uid-out2", "owner-out2", "job-out2", 15),
        ]
    }
    pods = {"items": []}
    jobs = {
        "items": [
            {
                "apiVersion": "batch/v1",
                "kind": "Job",
                "metadata": {"name": "job-in", "namespace": "team-alpha", "uid": "owner-in"},
                "spec": {},
            }
        ]
    }
    fake = _wire_kubectl(mocker, workloads_payload=workloads, pods_payload=pods, jobs_payload=jobs)
    eca = KueueExecutionContextAdapter()
    contexts = eca.discover_by_time_range(
        datetime(2026, 4, 30, tzinfo=timezone.utc),
        datetime(2026, 5, 2, tzinfo=timezone.utc),
    )
    assert {c["name"] for c in contexts} == {"in-window"}

    # Inspect every query issued. Pod / owner-Job fetches must only target
    # the in-window workload's owner Job. Out-of-window owners must NOT
    # appear in any selector or name.
    out_owner_uids = {"owner-out1", "owner-out2"}
    out_job_names = {"job-out1", "job-out2"}
    for call in fake.calls:
        if call["kind"] == "pods":
            selector = call["label_selector"] or ""
            assert not any(u in selector for u in out_owner_uids), (
                f"unexpected pod fetch for out-of-window owner: {call}"
            )
        elif call["kind"] == "jobs":
            assert call["name"] not in out_job_names, f"unexpected job fetch: {call}"


def test_failed_node_is_deterministic_across_pod_orderings():
    """`failed_node` must not depend on kubectl's response ordering.
    Previously `_collect_pod_evidence` picked the first iteration-order
    pod with a non-zero exit code, which made `failed_node` flake when
    the API returned pods in a different order between runs. Lock in
    the deterministic choice: lexicographically smallest node name
    among pods that reported a non-zero exit code."""
    from attribution_blueprint.connectors.execution_contexts.kueue.connector import _collect_pod_evidence, _PodSelector

    ns = "team-a"

    def _pod(node: str, exit_code: int | None) -> dict:
        cs: dict = {}
        if exit_code is not None:
            cs = {"containerStatuses": [{"state": {"terminated": {"exitCode": exit_code}}}]}
        return {
            "metadata": {"namespace": ns, "labels": {"batch.kubernetes.io/controller-uid": "owner-A"}},
            "spec": {"nodeName": node},
            "status": cs,
        }

    # Three pods with non-zero exits on different nodes. Input order is
    # scrambled - the deterministic result must be the same regardless.
    pods_a = [_pod("n-c", 137), _pod("n-a", 1), _pod("n-b", 2), _pod("n-d", 0)]
    pods_b = list(reversed(pods_a))
    pods_c = [_pod("n-b", 2), _pod("n-d", 0), _pod("n-a", 1), _pod("n-c", 137)]

    selector = _PodSelector(ns, label=("batch.kubernetes.io/controller-uid", "owner-A"))
    _, failed_a, _, _, _, _, _ = _collect_pod_evidence(pods_a, selector)
    _, failed_b, _, _, _, _, _ = _collect_pod_evidence(pods_b, selector)
    _, failed_c, _, _, _, _, _ = _collect_pod_evidence(pods_c, selector)

    assert failed_a == failed_b == failed_c == "n-a"


def test_collect_pod_evidence_prefers_node_loss_over_alphabetically_smaller_exit_code_node():
    """Node-loss evidence must outrank a generic non-zero exit code: a
    collateral exit on an alphabetically-smaller node must not get blamed
    instead of the node that was actually lost."""
    from attribution_blueprint.connectors.execution_contexts.kueue.connector import _collect_pod_evidence, _PodSelector

    ns = "team-a"
    node_lost_pod = {
        "metadata": {"namespace": ns, "labels": {"batch.kubernetes.io/controller-uid": "owner-A"}},
        "spec": {"nodeName": "node-z"},
        "status": {"reason": "NodeLost"},
    }
    collateral_exit_pod = {
        "metadata": {"namespace": ns, "labels": {"batch.kubernetes.io/controller-uid": "owner-A"}},
        "spec": {"nodeName": "node-a"},
        "status": {"containerStatuses": [{"state": {"terminated": {"exitCode": 137}}}]},
    }
    selector = _PodSelector(ns, label=("batch.kubernetes.io/controller-uid", "owner-A"))

    _, failed_node, _, _, _, _, _ = _collect_pod_evidence([node_lost_pod, collateral_exit_pod], selector)

    assert failed_node == "node-z"


def test_collect_pod_evidence_reports_node_failure_without_a_resolvable_node_name():
    """A verified Pod can report NodeLost with no resolvable `spec.nodeName`
    (e.g. a retained snapshot that selected the failure reason but not
    the node binding). `has_node_failure` must still be True even though
    there's no node name to add to `node_loss_nodes` or pick as
    `failed_node` — losing this signal would let a genuinely failed
    attempt get reported as RUNNING."""
    from attribution_blueprint.connectors.execution_contexts.kueue.connector import _collect_pod_evidence, _PodSelector

    ns = "team-a"
    node_lost_pod_without_node_name = {
        "metadata": {"namespace": ns, "labels": {"batch.kubernetes.io/controller-uid": "owner-A"}},
        "spec": {},
        "status": {"reason": "NodeLost"},
    }
    selector = _PodSelector(ns, label=("batch.kubernetes.io/controller-uid", "owner-A"))

    evidence = _collect_pod_evidence([node_lost_pod_without_node_name], selector)

    assert evidence.has_node_failure is True
    assert evidence.node_loss_nodes == frozenset()
    assert evidence.failed_node is None


def test_collect_pod_evidence_returns_empty_for_workload_with_no_owner_job():
    """A Workload without an owner Job (e.g. pending, never-admitted) has no
    pods to attribute. Returning ([], None) avoids accidentally folding
    every pod in the cluster into such workloads."""
    from attribution_blueprint.connectors.execution_contexts.kueue.connector import _collect_pod_evidence

    pods = [{"metadata": {"labels": {"batch.kubernetes.io/controller-uid": "anything"}}, "spec": {"nodeName": "n"}}]
    assert _collect_pod_evidence(pods, None) == ([], None, [], {}, [], frozenset(), False)


def test_pod_nodes_maps_scheduled_pods_and_omits_unscheduled_ones():
    from attribution_blueprint.connectors.execution_contexts.kueue.connector import _collect_pod_evidence, _PodSelector

    ns = "team-a"
    selector = _PodSelector(ns, label=("batch.kubernetes.io/controller-uid", "owner-A"))
    label_key, label_value = selector.label
    pods = [
        {"metadata": {"name": "w-0", "namespace": ns, "labels": {label_key: label_value}}, "spec": {"nodeName": "n-1"}},
        {"metadata": {"name": "w-1", "namespace": ns, "labels": {label_key: label_value}}, "spec": {"nodeName": "n-2"}},
        {"metadata": {"name": "w-pending", "namespace": ns, "labels": {label_key: label_value}}, "spec": {}},
    ]
    evidence = _collect_pod_evidence(pods, selector)
    assert evidence.pod_nodes == {"w-0": "n-1", "w-1": "n-2"}
    assert evidence.pod_names == ["w-0", "w-1", "w-pending"]


def test_same_named_jobsets_in_two_namespaces_keep_separate_pod_evidence():
    """The pod list is pooled across workloads and the JobSet label is only
    unique per namespace, so pods must be scoped to the workload's namespace
    before matching or `pod_nodes` from one tenant overwrites the other's."""
    from attribution_blueprint.connectors.execution_contexts.kueue.attempts import attempts_from_live_resources
    from attribution_blueprint.connectors.execution_contexts.kueue.connector import (
        _AttemptEvidence,
        _context_from_attempt_evidence,
        _jobs_for_workload,
    )

    def _context_for(workload: dict, pods: list[dict], now: datetime) -> dict:
        """Build one admitted context via the real discovery/evidence path,
        the same one `discover_by_ids`/`discover_by_time_range` use."""
        jobs = _jobs_for_workload(workload, {})
        attempt = attempts_from_live_resources(workload, pods, jobs, now=now)[-1]
        evidence = _AttemptEvidence(
            attempt=attempt,
            workload=workload,
            pods={
                uid: pod for pod in pods if (uid := (pod.get("metadata") or {}).get("uid")) and uid in attempt.pod_uids
            },
            jobs={
                uid: job for job in jobs if (uid := (job.get("metadata") or {}).get("uid")) and uid in attempt.job_uids
            },
        )
        return _context_from_attempt_evidence(evidence)

    def _wl(ns: str) -> dict:
        return {
            "metadata": {
                "name": "train",
                "namespace": ns,
                "uid": f"wl-{ns}",
                "creationTimestamp": "2026-05-01T11:59:00Z",
                "ownerReferences": [
                    {
                        "apiVersion": "jobset.x-k8s.io/v1alpha2",
                        "kind": "JobSet",
                        "name": "train",
                        "uid": f"jobset-{ns}",
                        "controller": True,
                    }
                ],
            },
            "spec": {},
            "status": {
                "conditions": [
                    {"type": "Admitted", "status": "True", "lastTransitionTime": "2026-05-01T12:00:00Z"},
                    {"type": "Finished", "status": "True", "lastTransitionTime": "2026-05-01T12:30:00Z"},
                ]
            },
        }

    def _pod(ns: str, node: str) -> dict:
        return {
            "metadata": {
                "name": "train-w-0-0",
                "namespace": ns,
                "uid": f"pod-{ns}",
                "creationTimestamp": "2026-05-01T12:01:00Z",
                "labels": {
                    "jobset.sigs.k8s.io/jobset-name": "train",
                    "jobset.sigs.k8s.io/restart-attempt": "0",
                },
            },
            "spec": {"nodeName": node},
            "status": {},
        }

    pods = [_pod("team-alpha", "node-a"), _pod("team-beta", "node-b")]
    now = datetime(2026, 5, 1, 13, 0, tzinfo=timezone.utc)
    alpha = _context_for(_wl("team-alpha"), pods, now)
    beta = _context_for(_wl("team-beta"), pods, now)
    assert alpha["nodes"] == ["node-a"] and alpha["pod_nodes"] == {"train-w-0-0": "node-a"}
    assert beta["nodes"] == ["node-b"] and beta["pod_nodes"] == {"train-w-0-0": "node-b"}


def test_identically_named_jobsets_in_different_namespaces_do_not_cross_contaminate(mocker):
    """`jobset.sigs.k8s.io/jobset-name` carries only a name, which is only
    unique per namespace. Cluster-wide discovery pools pods from every
    namespace before filtering, so a namespace-unaware match would let
    team-b's node-loss evidence leak into team-a's identically-named
    JobSet Workload."""

    def _workload(namespace: str, uid: str) -> dict:
        return {
            "apiVersion": "kueue.x-k8s.io/v1beta1",
            "kind": "Workload",
            "metadata": {
                "name": "trainer-wl",
                "namespace": namespace,
                "uid": uid,
                "creationTimestamp": "2026-05-01T12:00:00Z",
                "ownerReferences": [
                    {
                        "kind": "JobSet",
                        "name": "trainer",
                        "uid": f"jobset-{namespace}",
                        "controller": True,
                    }
                ],
            },
            "spec": {"podSets": []},
            "status": {
                "conditions": [
                    {"type": "Admitted", "status": "True", "lastTransitionTime": "2026-05-01T12:01:00Z"},
                    {"type": "PodsReady", "status": "True", "lastTransitionTime": "2026-05-01T12:02:00Z"},
                ]
            },
        }

    def _pod(namespace: str, name: str, node: str, *, node_lost: bool) -> dict:
        pod = {
            "metadata": {
                "name": name,
                "namespace": namespace,
                "uid": f"pod-{namespace}",
                "creationTimestamp": "2026-05-01T12:01:30Z",
                "labels": {
                    "jobset.sigs.k8s.io/jobset-name": "trainer",
                    "jobset.sigs.k8s.io/restart-attempt": "0",
                },
            },
            "spec": {"nodeName": node},
            "status": {"startTime": "2026-05-01T12:01:30Z"},
        }
        if node_lost:
            pod["status"] = {"phase": "Failed", "reason": "NodeLost"}
        return pod

    workloads = {"items": [_workload("team-a", "wl-team-a"), _workload("team-b", "wl-team-b")]}
    pods = {
        "items": [
            _pod("team-a", "trainer-a-0", "node-a", node_lost=False),
            _pod("team-b", "trainer-b-0", "node-b", node_lost=True),
        ]
    }
    _wire_kubectl(mocker, workloads_payload=workloads, pods_payload=pods, jobs_payload={"items": []})

    contexts = {
        ctx["namespace"]: ctx
        for ctx in KueueExecutionContextAdapter().discover_by_ids(["team-a/trainer-wl", "team-b/trainer-wl"])
    }

    assert contexts["team-a"]["state"] != "NODE_FAIL"
    assert contexts["team-a"]["nodes"] == ["node-a"]
    assert contexts["team-a"]["pod_names"] == ["trainer-a-0"]
    assert "failed_node" not in contexts["team-a"]

    assert contexts["team-b"]["state"] == "NODE_FAIL"
    assert contexts["team-b"]["nodes"] == ["node-b"]
    assert contexts["team-b"]["pod_names"] == ["trainer-b-0"]
    assert contexts["team-b"]["failed_node"] == "node-b"


def test_discover_by_time_range_rejects_naive_datetimes(mocker):
    """Naive `start`/`end` would crash mid-loop (TypeError comparing naive vs
    tz-aware in the per-workload filter). Reject at the boundary instead so
    the failure is local and actionable."""
    _wire_kubectl(mocker)
    eca = KueueExecutionContextAdapter()
    with pytest.raises(ValueError, match="tz-aware"):
        eca.discover_by_time_range(
            datetime(2026, 5, 1),  # naive
            datetime(2026, 5, 2, tzinfo=timezone.utc),
        )
    with pytest.raises(ValueError, match="tz-aware"):
        eca.discover_by_time_range(
            datetime(2026, 5, 1, tzinfo=timezone.utc),
            datetime(2026, 5, 2),  # naive
        )


def test_live_start_time_uses_latest_admission_attempt(mocker):
    """Live discovery represents the current attempt after re-admission."""
    payload = {
        "items": [
            {
                "apiVersion": "kueue.x-k8s.io/v1beta1",
                "kind": "Workload",
                "metadata": {
                    "name": "reattempted",
                    "namespace": "team-alpha",
                    "uid": "u-reattempted",
                    "creationTimestamp": "2026-05-03T11:59:00Z",
                },
                "spec": {},
                "status": {
                    "conditions": [
                        {"type": "Admitted", "status": "True", "lastTransitionTime": "2026-05-03T12:00:00Z"},
                        {
                            "type": "Evicted",
                            "status": "True",
                            "lastTransitionTime": "2026-05-03T12:05:00Z",
                            "reason": "PodsReadyTimeout",
                        },
                        {"type": "Admitted", "status": "True", "lastTransitionTime": "2026-05-03T12:10:00Z"},
                        {
                            "type": "Finished",
                            "status": "True",
                            "lastTransitionTime": "2026-05-03T12:30:00Z",
                            "reason": "Succeeded",
                        },
                    ]
                },
            }
        ]
    }
    _wire_kubectl(mocker, workloads_payload=payload, pods_payload={"items": []}, jobs_payload={"items": []})
    contexts = KueueExecutionContextAdapter().discover_by_ids(["team-alpha/reattempted"])
    assert len(contexts) == 1
    assert contexts[0]["start_time"] == datetime(2026, 5, 3, 12, 10, 0, tzinfo=timezone.utc)


def test_build_with_none_timeout_falls_back_to_default():
    """TOML `null` (Python None) for timeout_seconds must fall back to the
    documented 60s default rather than disabling the request timeout."""
    from attribution_blueprint.connectors.execution_contexts.kueue import _build

    adapter = _build({"timeout_seconds": None}, ctx={"framework": "eca"})
    assert adapter.timeout_seconds == 60


def test_build_without_workload_api_version_uses_adapter_default():
    from attribution_blueprint.connectors.execution_contexts.kueue import _build
    from attribution_blueprint.connectors.execution_contexts.kueue.connector import (
        _DEFAULT_WORKLOAD_API_VERSION,
    )

    adapter = _build({}, ctx={"framework": "eca"})
    assert adapter.workload_api_version == _DEFAULT_WORKLOAD_API_VERSION


def test_build_passes_configured_workload_api_version_to_adapter():
    """`eca.kueue.workload_api_version` must reach the adapter unchanged —
    it's documented as the override for clusters serving a Workload CRD
    version other than the default."""
    from attribution_blueprint.connectors.execution_contexts.kueue import _build

    adapter = _build({"workload_api_version": "kueue.x-k8s.io/v1"}, ctx={"framework": "eca"})
    assert adapter.workload_api_version == "kueue.x-k8s.io/v1"


def test_build_rejects_empty_workload_api_version():
    from attribution_blueprint.connectors.execution_contexts.kueue import _build
    from attribution_blueprint.exceptions import MCAError

    with pytest.raises(MCAError, match="workload_api_version"):
        _build({"workload_api_version": ""}, ctx={"framework": "eca"})


def test_build_rejects_placement_records_without_namespace():
    """A daemon installation watches exactly one namespace. Without a
    configured `namespace`, discovery could span namespaces the daemon
    doesn't cover, and its response would be indistinguishable from `no
    placements recorded yet` for a namespace it does watch."""
    from attribution_blueprint.connectors.execution_contexts.kueue import _build
    from attribution_blueprint.exceptions import MCAError

    spec = {
        "placement_records_enabled": True,
        "kubernetes_daemon": {"endpoint": "http://daemon:8080"},
    }
    with pytest.raises(MCAError, match="eca.kueue.namespace"):
        _build(spec, ctx={"framework": "eca"})


def test_discover_by_time_range_intersects_csv_nodelist(mocker):
    """The kueue adapter accepts CSV-separated node names in its nodelist
    argument and intersects them client-side. Moving this parsing from
    cli.py into the adapter keeps the orchestrator's nodelist contract
    scheduler-agnostic."""
    _wire_kubectl(mocker)
    eca = KueueExecutionContextAdapter()
    start = datetime(2026, 5, 1, 0, 0, 0, tzinfo=timezone.utc)
    end = datetime(2026, 5, 2, 23, 59, 0, tzinfo=timezone.utc)
    contexts = eca.discover_by_time_range(start, end, nodelist=["node002, node005"])
    names = {c["name"] for c in contexts}
    assert names == {"job-llama-7b-pretrain-xyz77", "job-train-mnist-abc12"}

class TestMergePrometheusPlacements:
    def _workload(self, *, kind="Job", name="job-a", uid="job-uid-1"):
        return {
            "metadata": {
                "namespace": "team-a",
                "name": "workload-a",
                "ownerReferences": [
                    {
                        "apiVersion": "batch/v1" if kind == "Job" else "jobset.x-k8s.io/v1alpha2",
                        "kind": kind,
                        "name": name,
                        "uid": uid,
                        "controller": True,
                    }
                ],
            }
        }

    def _context(self, **overrides):
        ctx = {
            "namespace": "team-a",
            "workload_uid": "workload-uid-1",
            "owner_job_uids": ["job-uid-1"],
            "attempt_identity_resolved": True,
            "nodes": [],
            "pod_names": [],
            "start_time": datetime(2026, 5, 1, tzinfo=timezone.utc),
            "end_time": datetime(2026, 5, 1, 1, tzinfo=timezone.utc),
        }
        ctx.update(overrides)
        ctx.setdefault(
            "attempt_pod_uids",
            [
                placement["pod_uid"]
                for placement in ctx.get("pod_placements") or []
            ],
        )
        return ctx

    @staticmethod
    def _placement(pod_uid, pod_name, node_name):
        return {
            "pod_uid": pod_uid,
            "pod_name": pod_name,
            "node_name": node_name,
            "source": "live_pod",
        }

    def test_complete_live_placement_still_queries_prometheus(self, mocker):
        """G5 regression: neither the live Pod count nor the Workload's
        declared podSets count proves every historical Pod attempt has been
        observed (a deleted-and-replaced Pod would look identical to a
        never-recycled one from a live-only view). Prometheus must still be
        queried even when live evidence already looks complete."""
        resolver = mocker.Mock()
        resolver.placements_for_many.return_value = {"workload-uid-1": []}
        eca = KueueExecutionContextAdapter(prometheus_placement_resolver=resolver)

        eca._merge_prometheus_placements_batched(
            [(self._workload(), self._context(nodes=["node-a"], pod_names=["pod-a"]))],
        )

        resolver.placements_for_many.assert_called_once()

    def test_unverified_attempt_omits_prometheus_query(self, mocker):
        resolver = mocker.Mock()
        eca = KueueExecutionContextAdapter(prometheus_placement_resolver=resolver)
        context = self._context(
            attempt_identity_resolved=False,
            owner_job_uids=["job-uid-1"],
        )

        eca._merge_prometheus_placements_batched(
            [(self._workload(), context)],
        )

        resolver.placements_for_many.assert_not_called()

    def test_partial_multi_pod_placement_queries_prometheus(self, mocker):
        resolver = mocker.Mock()
        resolver.placements_for_many.return_value = {"workload-uid-1": []}
        eca = KueueExecutionContextAdapter(prometheus_placement_resolver=resolver)
        workload = self._workload()
        workload["spec"] = {"podSets": [{"name": "workers", "count": 2}]}
        context = self._context(
            nodes=["node-a"],
            pod_names=["pod-a"],
            pod_placements=[self._placement("pod-uid-1", "pod-a", "node-a")],
        )

        eca._merge_prometheus_placements_batched([(workload, context)])

        resolver.placements_for_many.assert_called_once()

    def test_declared_multi_pod_placement_still_queries_prometheus_when_complete(self, mocker):
        """G5 regression: a Workload declaring 2 desired Pods, with 2 live
        placements observed, must still query Prometheus — the desired
        count can be satisfied entirely by replacement Pods, silently
        losing an earlier deleted Pod's placement if the query is skipped."""
        resolver = mocker.Mock()
        resolver.placements_for_many.return_value = {"workload-uid-1": []}
        eca = KueueExecutionContextAdapter(prometheus_placement_resolver=resolver)
        workload = self._workload()
        workload["spec"] = {"podSets": [{"name": "workers", "count": 2}]}
        context = self._context(
            nodes=["node-a", "node-b"],
            pod_names=["pod-a", "pod-b"],
            pod_placements=[
                self._placement(
                    f"pod-uid-{index}",
                    f"pod-{name}",
                    f"node-{name}",
                )
                for index, name in enumerate(("a", "b"), start=1)
            ],
        )

        eca._merge_prometheus_placements_batched([(workload, context)])

        resolver.placements_for_many.assert_called_once()

    @pytest.mark.parametrize(
        ("nodes", "pod_names"),
        [
            ([], ["pod-a"]),
            (["node-a"], []),
            ([], []),
        ],
    )
    def test_incomplete_placement_queries_by_direct_job_uid(self, mocker, nodes, pod_names):
        resolver = mocker.Mock()
        resolver.placements_for_many.return_value = {"workload-uid-1": []}
        eca = KueueExecutionContextAdapter(prometheus_placement_resolver=resolver)
        workload = self._workload()
        context = self._context(nodes=nodes, pod_names=pod_names)

        eca._merge_prometheus_placements_batched([(workload, context)])

        query = resolver.placements_for_many.call_args.args[0][0]
        assert query.owner_job_uids == {"job-uid-1"}

    def test_jobset_queries_by_child_job_uids(self, mocker):
        """`owner_job_uids` on the context already carries the exact set of
        child Job UIDs a JobSet-owned Workload resolved to (populated by
        `_context_from_attempt_evidence`); the batched query must forward
        that set unchanged."""
        resolver = mocker.Mock()
        resolver.placements_for_many.return_value = {"workload-uid-1": []}
        eca = KueueExecutionContextAdapter(prometheus_placement_resolver=resolver)
        workload = self._workload(kind="JobSet", name="set-a", uid="jobset-uid-1")
        context = self._context(
            owner_job_uids=["child-job-uid-1", "child-job-uid-2"],
        )

        eca._merge_prometheus_placements_batched([(workload, context)])

        query = resolver.placements_for_many.call_args.args[0][0]
        assert query.owner_job_uids == {
            "child-job-uid-1",
            "child-job-uid-2",
        }

    def test_multiple_workloads_share_one_resolver_call_and_partition_results(self, mocker):
        resolver = mocker.Mock()
        resolver.placements_for_many.return_value = {
            "workload-uid-1": [
                {
                    "pod_uid": "pod-uid-1",
                    "pod_name": "pod-a",
                    "node_name": "node-a",
                    "source": "prometheus",
                }
            ],
            "workload-uid-2": [
                {
                    "pod_uid": "pod-uid-2",
                    "pod_name": "pod-b",
                    "node_name": "node-b",
                    "source": "prometheus",
                }
            ],
        }
        eca = KueueExecutionContextAdapter(prometheus_placement_resolver=resolver)
        first = self._context(
            owner_job_uids=["job-uid-1"],
            pod_placements=[self._placement("pod-uid-1", "pod-a", "node-a")],
        )
        second = self._context(
            workload_uid="workload-uid-2",
            owner_job_uids=["job-uid-2"],
            pod_placements=[self._placement("pod-uid-2", "pod-b", "node-b")],
        )

        eca._merge_prometheus_placements_batched(
            [
                (self._workload(uid="job-uid-1"), first),
                (self._workload(uid="job-uid-2"), second),
            ],
        )

        resolver.placements_for_many.assert_called_once()
        queries = resolver.placements_for_many.call_args.args[0]
        assert [query.owner_job_uids for query in queries] == [{"job-uid-1"}, {"job-uid-2"}]
        assert first["nodes"] == ["node-a"]
        assert second["nodes"] == ["node-b"]

    def test_resolved_attempt_recovers_only_verified_prometheus_pods(self, mocker):
        resolver = mocker.Mock()
        resolver.placements_for_many.return_value = {
            "workload-uid-1": [
                {
                    "pod_uid": "missing-pod-uid",
                    "pod_name": "missing-pod",
                    "node_name": "node-recovered",
                    "source": "prometheus",
                },
                {
                    "pod_uid": "old-pod-uid",
                    "pod_name": "old-pod",
                    "node_name": "node-old",
                    "source": "prometheus",
                }
            ]
        }
        eca = KueueExecutionContextAdapter(
            prometheus_placement_resolver=resolver,
        )
        context = self._context(
            attempt_pod_uids=["current-pod-uid", "missing-pod-uid"],
            nodes=["node-current"],
            pod_names=["current-pod"],
            pod_placements=[
                self._placement(
                    "current-pod-uid",
                    "current-pod",
                    "node-current",
                )
            ],
        )

        eca._merge_prometheus_placements_batched(
            [(self._workload(), context)],
        )

        assert context["nodes"] == ["node-current", "node-recovered"]
        assert context["pod_names"] == ["current-pod", "missing-pod"]
        assert {
            placement["pod_uid"]
            for placement in context["pod_placements"]
        } == {"current-pod-uid", "missing-pod-uid"}


class TestPlacementReader:
    def test_disabled_records_do_not_query_reader(self, mocker):
        reader = mocker.Mock()
        eca = KueueExecutionContextAdapter(placement_reader=reader)
        mocker.patch.object(eca._kubernetes, "get_one", return_value=None)

        assert eca._fetch_placement_records({"namespace": "ns", "workload_uid": "wl-uid"}) == []
        assert eca.discover_by_ids(["ns/workload"]) == []
        reader.list_for_resource.assert_not_called()
        reader.find_histories.assert_not_called()

    def test_enabled_records_query_reader(self, mocker):
        reader = mocker.Mock()
        reader.list_for_resource.return_value = []
        eca = KueueExecutionContextAdapter(placement_reader=reader, placement_records_enabled=True)

        assert eca._fetch_placement_records({"namespace": "ns", "workload_uid": "wl-uid"}) == []
        reader.list_for_resource.assert_called_once_with("ns", "wl-uid")

    def test_enabled_records_propagate_reader_outage(self, mocker):
        reader = mocker.Mock()
        reader.list_for_resource.side_effect = OSError("unavailable")
        eca = KueueExecutionContextAdapter(placement_reader=reader, placement_records_enabled=True)

        with pytest.raises(RuntimeError, match="KubernetesDaemon placement lookup failed"):
            eca._fetch_placement_records({"namespace": "ns", "workload_uid": "wl-uid"})

    def test_enabled_records_require_reader(self):
        eca = KueueExecutionContextAdapter(placement_records_enabled=True)

        with pytest.raises(RuntimeError, match="no KubernetesDaemon client"):
            eca._fetch_placement_records({"namespace": "ns", "workload_uid": "wl-uid"})


@pytest.mark.parametrize("by_ids", [False, True], ids=["by-time-range", "by-ids"])
def test_falling_back_to_retained_history_marks_discovery_incomplete_and_logs_the_cause(mocker, by_ids, captured_logs):
    _wire_failing_kind(mocker, failing_kinds={"workload", "workloads"}, error=KubernetesClientError("timed out"))
    reader = mocker.Mock()
    reader.find_histories.return_value = [{"snapshots": [], "coverage": {}}]
    adapter = KueueExecutionContextAdapter(
        namespace="team-alpha", placement_records_enabled=True, placement_reader=reader
    )
    start = datetime(2026, 5, 1, tzinfo=timezone.utc)
    end = datetime(2026, 5, 2, tzinfo=timezone.utc)

    with captured_logs("WARNING") as logged:
        if by_ids:
            adapter.discover_by_ids(["team-alpha/job-train-mnist-abc12"])
        else:
            adapter.discover_by_time_range(start, end)

    assert adapter.discovery_incomplete is True
    assert any("timed out; using retained history" in line for line in logged)


@pytest.mark.parametrize("by_ids", [False, True], ids=["by-time-range", "by-ids"])
def test_a_complete_kueue_discovery_clears_the_incomplete_flag(mocker, by_ids):
    _wire_kubectl(mocker)
    adapter = KueueExecutionContextAdapter()
    adapter.discovery_incomplete = True

    if by_ids:
        adapter.discover_by_ids(["team-alpha/job-train-mnist-abc12"])
    else:
        adapter.discover_by_time_range(
            datetime(2026, 5, 1, tzinfo=timezone.utc), datetime(2026, 5, 2, tzinfo=timezone.utc)
        )

    assert adapter.discovery_incomplete is False


def test_deleted_workload_found_in_retained_history_is_a_complete_discovery(mocker):
    _wire_failing_kind(
        mocker,
        failing_kinds={"workload"},
        error=KubernetesClientError("workloads 'job-train-mnist-abc12' not found", status=404, object_missing=True),
    )
    reader = mocker.Mock()
    reader.find_histories.return_value = [{"snapshots": [], "coverage": {}}]
    adapter = KueueExecutionContextAdapter(
        namespace="team-alpha", placement_records_enabled=True, placement_reader=reader
    )

    adapter.discover_by_ids(["team-alpha/job-train-mnist-abc12"])

    assert adapter.discovery_incomplete is False


@pytest.mark.parametrize("status", [None, 404, 410, 500, 503])
def test_failed_workload_lookup_with_retained_history_stays_incomplete(mocker, status):
    _wire_failing_kind(
        mocker,
        failing_kinds={"workload"},
        error=KubernetesClientError("workload lookup failed", status=status),
    )
    reader = mocker.Mock()
    reader.find_histories.return_value = [{"snapshots": [], "coverage": {}}]
    adapter = KueueExecutionContextAdapter(
        namespace="team-alpha", placement_records_enabled=True, placement_reader=reader
    )

    adapter.discover_by_ids(["team-alpha/job-train-mnist-abc12"])

    assert adapter.discovery_incomplete is True


def test_unknown_workload_without_retained_history_is_skipped(mocker):
    _wire_kubectl(mocker)
    reader = mocker.Mock()
    reader.find_histories.return_value = []
    adapter = KueueExecutionContextAdapter(
        namespace="team-alpha", placement_records_enabled=True, placement_reader=reader
    )

    assert adapter.discover_by_ids(["team-alpha/no-such-workload"]) == []
    assert adapter.discovery_incomplete is False


def test_a_workload_lookup_path_the_server_does_not_serve_skips_only_that_workload_marks_discovery_incomplete_and_warns(
    mocker,
):
    unserved = KubernetesClientError("Kubernetes API query failed with status 404: Not Found", status=404)
    reader = _FailingKindReader(
        _FakeKubernetesClient(),
        unserved,
        lambda kind, args: kind == "workload" and args["name"] == "job-train-mnist-abc12",
    )
    mocker.patch(
        "attribution_blueprint.connectors.execution_contexts.kueue.connector.KubernetesClient",
        return_value=reader,
    )
    warning = mocker.patch("attribution_blueprint.connectors.execution_contexts.kueue.connector.logger.warning")
    adapter = KueueExecutionContextAdapter()

    contexts = adapter.discover_by_ids(["team-alpha/job-train-mnist-abc12", "team-alpha/job-llama-7b-pretrain-xyz77"])

    assert [ctx["name"] for ctx in contexts] == ["job-llama-7b-pretrain-xyz77"]
    assert adapter.discovery_incomplete is True
    warning.assert_called_once_with(
        "live Workload lookup failed for team-alpha/job-train-mnist-abc12: "
        "Kubernetes API query failed with status 404: Not Found; skipping it"
    )


def test_a_workload_lookup_path_the_server_does_not_serve_fails_the_run_as_incomplete_discovery(
    mocker, monkeypatch, tmp_path
):
    mocker.patch.dict("os.environ", clear=True)
    monkeypatch.chdir(tmp_path)
    error = mocker.patch("attribution_blueprint.cli.logger.error")
    unserved = KubernetesClientError("Kubernetes API query failed with status 404: Not Found", status=404)
    _wire_failing_kind(mocker, failing_kinds={"workload"}, error=unserved)

    assert cli.main(["--connector", "eca", "kueue", "ids", "team-alpha/job-train-mnist-abc12"]) == 1
    error.assert_called_once_with("attribution run incomplete: execution-context discovery did not complete cleanly")


def _adapter_whose_cached_workload_api_version_was_removed(
    monkeypatch, tmp_path, requests: list[str], **kwargs
) -> KueueExecutionContextAdapter:
    """An adapter on a real `KubernetesClient` whose discovery cache file still lists the pinned Workload API version
    that the server no longer serves; each request to the server is appended to `requests`."""
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    # An earlier run caches Workload at v1beta1 in the client library's discovery cache file.
    DynamicClient(_stand_in_api_client({"Workload": ["kueue.x-k8s.io/v1beta1"]}, {})).resources.get(
        kind="Workload", api_version="kueue.x-k8s.io/v1beta1"
    )
    adapter = KueueExecutionContextAdapter(
        namespace="team-alpha", workload_api_version="kueue.x-k8s.io/v1beta1", **kwargs
    )
    adapter._kubernetes._api = DynamicClient(
        _stand_in_api_client({"Workload": ["kueue.x-k8s.io/v1beta2"]}, {}, requests)
    )
    return adapter


_REMOVED_WORKLOAD_VERSION_REQUESTS = [
    "/apis/kueue.x-k8s.io/v1beta1/namespaces/team-alpha/workloads/job-train-mnist-abc12",
    "/version",
    "/apis",
    "/version",
    "/apis",
]


def test_a_removed_workload_api_version_without_retained_history_fails_the_lookup_after_the_discovery_reload(
    monkeypatch, tmp_path
):
    """The client reloads its stale API discovery on the 404, and the version is then not served at all."""
    requests: list[str] = []
    adapter = _adapter_whose_cached_workload_api_version_was_removed(monkeypatch, tmp_path, requests)

    with pytest.raises(KubernetesClientError) as excinfo:
        adapter.discover_by_ids(["team-alpha/job-train-mnist-abc12"])

    assert str(excinfo.value) == (
        "Kubernetes resource discovery failed for 'Workload': ResourceNotFoundError: No matches found for "
        "{'kind': 'Workload', 'group': None, 'api_version': 'kueue.x-k8s.io/v1beta1', 'prefix': None}"
    )
    assert requests == _REMOVED_WORKLOAD_VERSION_REQUESTS


def test_a_removed_workload_api_version_with_retained_history_uses_it_after_the_discovery_reload(
    mocker, monkeypatch, tmp_path
):
    """The lookup fails as without retained history, so the Workload is taken from its history."""
    admitted = "2026-10-14T10:00:00Z"
    finished = "2026-10-14T11:00:00Z"
    reader = mocker.Mock()
    reader.find_histories.return_value = [
        {
            "snapshots": [
                {
                    "kind": "Workload",
                    "metadata": {"namespace": "team-alpha", "name": "job-train-mnist-abc12", "uid": "workload-uid"},
                    "observedAt": admitted,
                    "status": {
                        "conditions": [
                            {"type": "Admitted", "status": "True", "lastTransitionTime": admitted},
                            {
                                "type": "Finished",
                                "status": "True",
                                "lastTransitionTime": finished,
                                "reason": "Succeeded",
                            },
                        ]
                    },
                }
            ],
            "coverage": {},
        }
    ]
    requests: list[str] = []
    adapter = _adapter_whose_cached_workload_api_version_was_removed(
        monkeypatch, tmp_path, requests, placement_records_enabled=True, placement_reader=reader
    )

    contexts = adapter.discover_by_ids(["team-alpha/job-train-mnist-abc12"])

    assert [(ctx["job_id"], ctx["state"]) for ctx in contexts] == [("team-alpha/job-train-mnist-abc12", "COMPLETED")]
    assert adapter.discovery_incomplete is True
    assert requests == _REMOVED_WORKLOAD_VERSION_REQUESTS
