# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import json
import tempfile
from datetime import datetime, timezone
from pathlib import Path

import pytest
from kubernetes.dynamic import DynamicClient

from attribution_blueprint import cli, mca_registry
from attribution_blueprint.connectors.execution_contexts.kai import KaiExecutionContextAdapter
from attribution_blueprint.connectors.execution_contexts.kai.attempts import (
    attempt_id_for,
    snapshots_from_live_resources,
)
from attribution_blueprint.connectors.execution_contexts.kai.connector import _resolve_owner
from attribution_blueprint.exceptions import MCAError
from attribution_blueprint.kubernetes.client import KubernetesClientError
from attribution_blueprint.kubernetes.daemon.models import PlacementRecord

from ....test_reporting import _pass_end, _reporting_section
from ...test_kubernetes_client import _stand_in_api_client

FIXTURES = Path(__file__).parent.parent.parent.parent / "fixtures"
PODGROUPS = json.loads((FIXTURES / "kai_podgroups.json").read_text())
PODS = json.loads((FIXTURES / "kai_pods.json").read_text())
JOBS = json.loads((FIXTURES / "kai_jobs.json").read_text())


_DEFAULT_OWNER_GROUPS = {
    "JobSet": "jobset.x-k8s.io",
    "LeaderWorkerSet": "leaderworkerset.x-k8s.io",
    "PyTorchJob": "kubeflow.org",
    "RayJob": "ray.io",
    "Deployment": "apps",
    "DynamoGraphDeployment": "nvidia.com",
}

_DEFAULT_OWNER_VERSIONS = {
    "JobSet": "v1alpha2",
    "DynamoGraphDeployment": "v1alpha1",
}


def _podgroup(
    name="pg-a",
    namespace="team-alpha",
    uid="uid-pg-a",
    created="2026-05-01T12:00:00Z",
    owner=True,
    owner_kind="Job",
    owner_name=None,
    owner_group=None,
    owner_version=None,
    omit_group=False,
    spec=None,
    status=None,
):
    meta = {"name": name, "namespace": namespace, "uid": uid, "creationTimestamp": created}
    if owner:
        if owner_name is None:
            owner_name = f"{name}-job"
        if not omit_group and owner_group is None:
            owner_group = _DEFAULT_OWNER_GROUPS.get(owner_kind)
        if owner_version is None:
            owner_version = _DEFAULT_OWNER_VERSIONS.get(owner_kind, "v1")
        group = f"group: {owner_group}\n" if owner_group else ""
        meta["annotations"] = {
            "kai.scheduler/top-owner-metadata": (
                f"name: {owner_name}\nuid: uid-job-{uid}\nkind: {owner_kind}\n{group}version: {owner_version}\n"
            )
        }
    pg = {
        "apiVersion": "scheduling.run.ai/v2alpha2",
        "kind": "PodGroup",
        "metadata": meta,
        "spec": spec if spec is not None else {"queue": "q"},
    }
    if status is not None:
        pg["status"] = status
    return pg


def _pod(
    name,
    podgroup="pg-a",
    namespace="team-alpha",
    node="node001",
    created="2026-05-01T12:00:10Z",
    podgroup_assigned=None,
    phase="Running",
    finished=None,
    controller=None,
    top_owner=None,
    labels=None,
):
    meta = {"name": name, "namespace": namespace, "creationTimestamp": created}
    if labels is not None:
        meta["labels"] = dict(labels)
    if controller is not None:
        if len(controller) == 3:
            kind, controller_uid, controller_name = controller
        else:
            kind, controller_uid = controller
            controller_name = "pg-a-job-child"
        meta["ownerReferences"] = [{"kind": kind, "name": controller_name, "uid": controller_uid, "controller": True}]
    if podgroup is not None:
        annotations = {"pod-group-name": podgroup}
        if top_owner is not None:
            top_kind, top_uid = top_owner
            annotations["kai.scheduler/top-owner-metadata"] = (
                f"name: c\nuid: {top_uid}\nkind: {top_kind}\nversion: v1\n"
            )
        meta["annotations"] = annotations
        meta["managedFields"] = [
            {
                "manager": "pod-grouper",
                "operation": "Update",
                "time": podgroup_assigned or created,
                "fieldsV1": {
                    "f:metadata": {
                        "f:annotations": {
                            "f:pod-group-name": {},
                        },
                    },
                },
            },
        ]
    status = {"phase": phase}
    if finished:
        status["containerStatuses"] = [{"name": "c", "state": {"terminated": {"finishedAt": finished}}}]
    spec = {"nodeName": node} if node else {}
    return {"metadata": meta, "spec": spec, "status": status}


def _job(
    name,
    uid,
    completed=None,
    failed_at=None,
    namespace="team-alpha",
    reason=None,
    suspended=False,
    jobset=None,
    deadline_seconds=None,
):
    status = {}
    if completed:
        status["completionTime"] = completed
    if failed_at:
        failed = {"type": "Failed", "status": "True", "lastTransitionTime": failed_at}
        if reason:
            failed["reason"] = reason
        status["conditions"] = [failed]
    if suspended:
        status["conditions"] = [{"type": "Suspended", "status": "True"}]
    metadata = {"name": name, "namespace": namespace, "uid": uid}
    if jobset is not None:
        jobset_name, jobset_uid = jobset
        metadata["labels"] = {"jobset.sigs.k8s.io/jobset-name": jobset_name}
        metadata["ownerReferences"] = [{"kind": "JobSet", "name": jobset_name, "uid": jobset_uid, "controller": True}]
    spec = {"activeDeadlineSeconds": deadline_seconds} if deadline_seconds is not None else {}
    return {"metadata": metadata, "spec": spec, "status": status}


def _jobset(name, uid, completed_at=None, failed_at=None, namespace="team-alpha"):
    status = {}
    if completed_at or failed_at:
        condition_type, transition = ("Completed", completed_at) if completed_at else ("Failed", failed_at)
        status = {
            "terminalState": condition_type,
            "conditions": [
                {
                    "type": condition_type,
                    "status": "True",
                    "lastTransitionTime": transition,
                }
            ],
        }
    return {"metadata": {"name": name, "namespace": namespace, "uid": uid}, "status": status}


def _pytorchjob(
    name,
    uid,
    completed=None,
    succeeded_at=None,
    failed_at=None,
    *,
    succeeded=False,
    failed=False,
    reason=None,
    message=None,
    suspended=False,
    namespace="team-alpha",
):
    status = {}
    if completed:
        status["completionTime"] = completed
    conditions = []
    if succeeded_at or succeeded:
        cond = {"type": "Succeeded", "status": "True"}
        if succeeded_at:
            cond["lastTransitionTime"] = succeeded_at
        conditions.append(cond)
    if failed_at or failed:
        failed_cond = {"type": "Failed", "status": "True"}
        if failed_at:
            failed_cond["lastTransitionTime"] = failed_at
        if reason:
            failed_cond["reason"] = reason
        if message:
            failed_cond["message"] = message
        conditions.append(failed_cond)
    if suspended:
        conditions.append({"type": "Suspended", "status": "True"})
    if conditions:
        status["conditions"] = conditions
    return {"metadata": {"name": name, "namespace": namespace, "uid": uid}, "status": status}


def _rayjob(
    name,
    uid,
    job_status=None,
    deployment_status=None,
    end_time=None,
    ray_job_info=None,
    ray_cluster_name=None,
    ray_cluster_status=None,
    reason=None,
    conditions=None,
    namespace="team-alpha",
):
    status = {}
    if job_status is not None:
        status["jobStatus"] = job_status
    if deployment_status is not None:
        status["jobDeploymentStatus"] = deployment_status
    if end_time is not None:
        status["endTime"] = end_time
    if ray_job_info is not None:
        status["rayJobInfo"] = ray_job_info
    if ray_cluster_name is not None:
        status["rayClusterName"] = ray_cluster_name
    if ray_cluster_status is not None:
        status["rayClusterStatus"] = ray_cluster_status
    if reason is not None:
        status["reason"] = reason
    if conditions is not None:
        status["conditions"] = conditions
    return {"metadata": {"name": name, "namespace": namespace, "uid": uid}, "status": status}


def _lws(name, uid, conditions=None, namespace="team-alpha"):
    status = {"conditions": conditions} if conditions is not None else {}
    return {"metadata": {"name": name, "namespace": namespace, "uid": uid}, "status": status}


def _deployment(name, uid, conditions=None, namespace="team-alpha"):
    status = {"conditions": conditions} if conditions is not None else {}
    return {"metadata": {"name": name, "namespace": namespace, "uid": uid}, "status": status}


def _dynamo(name, uid, state=None, conditions=None, reason=None, end_time=None, namespace="team-alpha"):
    status = {}
    if state is not None:
        status["state"] = state
    if conditions is not None:
        status["conditions"] = conditions
    if reason is not None:
        status["reason"] = reason
    if end_time is not None:
        status["endTime"] = end_time
    return {"metadata": {"name": name, "namespace": namespace, "uid": uid}, "status": status}


class _FakeKubernetesClient:
    def __init__(
        self,
        *,
        podgroups=None,
        pods=None,
        jobs=None,
        jobsets=None,
        leaderworkersets=None,
        pytorchjobs=None,
        rayjobs=None,
        deployments=None,
        dynamographdeployments=None,
    ):
        self.podgroups = list(podgroups or [])
        self.pods = list(pods or [])
        if jobs is None:
            jobs = [
                _job(owner["name"], owner["uid"], namespace=pg["metadata"]["namespace"])
                for pg in self.podgroups
                if (owner := _resolve_owner(pg["metadata"])) is not None and owner["kind"] == "Job"
            ]
        self.jobs = list(jobs)
        if jobsets is None:
            jobsets = [
                _jobset(owner["name"], owner["uid"], namespace=pg["metadata"]["namespace"])
                for pg in self.podgroups
                if (owner := _resolve_owner(pg["metadata"])) is not None and owner["kind"] == "JobSet"
            ]
        self.jobsets = list(jobsets)
        if leaderworkersets is None:
            leaderworkersets = [
                _lws(owner["name"], owner["uid"], namespace=pg["metadata"]["namespace"])
                for pg in self.podgroups
                if (owner := _resolve_owner(pg["metadata"])) is not None and owner["kind"] == "LeaderWorkerSet"
            ]
        self.leaderworkersets = list(leaderworkersets)
        if pytorchjobs is None:
            pytorchjobs = [
                _pytorchjob(owner["name"], owner["uid"], namespace=pg["metadata"]["namespace"])
                for pg in self.podgroups
                if (owner := _resolve_owner(pg["metadata"])) is not None and owner["kind"] == "PyTorchJob"
            ]
        self.pytorchjobs = list(pytorchjobs)
        if rayjobs is None:
            rayjobs = [
                _rayjob(owner["name"], owner["uid"], namespace=pg["metadata"]["namespace"])
                for pg in self.podgroups
                if (owner := _resolve_owner(pg["metadata"])) is not None and owner["kind"] == "RayJob"
            ]
        self.rayjobs = list(rayjobs)
        if deployments is None:
            deployments = [
                _deployment(owner["name"], owner["uid"], namespace=pg["metadata"]["namespace"])
                for pg in self.podgroups
                if (owner := _resolve_owner(pg["metadata"])) is not None and owner["kind"] == "Deployment"
            ]
        self.deployments = list(deployments)
        if dynamographdeployments is None:
            dynamographdeployments = [
                _dynamo(owner["name"], owner["uid"], namespace=pg["metadata"]["namespace"])
                for pg in self.podgroups
                if (owner := _resolve_owner(pg["metadata"])) is not None and owner["kind"] == "DynamoGraphDeployment"
            ]
        self.dynamographdeployments = list(dynamographdeployments)
        self.calls: list[dict] = []
        self.failures: dict[str, Exception] = {}
        self.op_failures: dict[tuple[str, str], Exception] = {}
        self.versioned_failures: dict[tuple[str, str | None], Exception] = {}
        self.name_failures: dict[tuple[str, str], Exception] = {}

    def _items(self, kind):
        return {
            "PodGroup": self.podgroups,
            "Pod": self.pods,
            "Job": self.jobs,
            "JobSet": self.jobsets,
            "LeaderWorkerSet": self.leaderworkersets,
            "PyTorchJob": self.pytorchjobs,
            "RayJob": self.rayjobs,
            "Deployment": self.deployments,
            "DynamoGraphDeployment": self.dynamographdeployments,
        }[kind]

    def _selected(self, kind, namespace, label_selector=None):
        selected = [
            item
            for item in self._items(kind)
            if namespace is None or (item.get("metadata") or {}).get("namespace") == namespace
        ]
        if label_selector:
            key, value = label_selector.split("=", 1)
            selected = [
                item for item in selected if ((item.get("metadata") or {}).get("labels") or {}).get(key) == value
            ]
        return selected

    def get_one(self, kind, name, *, namespace, group=None, api_version=None):
        self.calls.append(
            {
                "op": "get_one",
                "kind": kind,
                "name": name,
                "namespace": namespace,
                "group": group,
                "api_version": api_version,
            }
        )
        if (kind, api_version) in self.versioned_failures:
            raise self.versioned_failures[(kind, api_version)]
        if ("get_one", kind) in self.op_failures:
            raise self.op_failures[("get_one", kind)]
        if kind in self.failures:
            raise self.failures[kind]
        if (kind, name) in self.name_failures:
            raise self.name_failures[(kind, name)]
        obj = next(
            (item for item in self._selected(kind, namespace) if (item.get("metadata") or {}).get("name") == name),
            None,
        )
        if obj is None:
            raise KubernetesClientError(f"{kind} {name!r} not found in {namespace!r}", status=404, object_missing=True)
        return obj

    def list(
        self,
        kind,
        *,
        namespace,
        field_selector=None,
        label_selector=None,
        group=None,
        api_version=None,
    ):
        self.calls.append(
            {
                "op": "list",
                "kind": kind,
                "namespace": namespace,
                "field_selector": field_selector,
                "label_selector": label_selector,
                "group": group,
                "api_version": api_version,
            }
        )
        if ("list", kind) in self.op_failures:
            raise self.op_failures[("list", kind)]
        if kind in self.failures:
            raise self.failures[kind]
        return self._selected(kind, namespace, label_selector)


def _wire_kubectl(
    mocker,
    *,
    podgroups=None,
    pods=None,
    jobs=None,
    jobsets=None,
    leaderworkersets=None,
    pytorchjobs=None,
    rayjobs=None,
    deployments=None,
    dynamographdeployments=None,
):
    fake = _FakeKubernetesClient(
        podgroups=podgroups,
        pods=pods,
        jobs=jobs,
        jobsets=jobsets,
        leaderworkersets=leaderworkersets,
        pytorchjobs=pytorchjobs,
        rayjobs=rayjobs,
        deployments=deployments,
        dynamographdeployments=dynamographdeployments,
    )
    mocker.patch(
        "attribution_blueprint.connectors.execution_contexts.kai.connector.KubernetesClient",
        return_value=fake,
    )
    return fake


@pytest.fixture
def warnings(mocker):
    return mocker.patch("attribution_blueprint.connectors.execution_contexts.kai.connector.logger.warning")


@pytest.fixture
def frozen_now(mocker):
    now = datetime(2026, 5, 2, tzinfo=timezone.utc)
    clock = mocker.patch(
        "attribution_blueprint.connectors.execution_contexts.kai.connector.datetime",
        wraps=datetime,
    )
    clock.now.return_value = now
    return now


def _logged(warning) -> str:
    return "\n".join(str(call.args[0]) for call in warning.call_args_list)


START = datetime(2026, 5, 1, 0, 0, tzinfo=timezone.utc)
END = datetime(2026, 5, 2, 0, 0, tzinfo=timezone.utc)


def test_current_crd_shape_emits_incarnation_keyed_context(mocker, warnings):
    _wire_kubectl(
        mocker,
        podgroups=PODGROUPS["items"],
        pods=PODS["items"],
        jobs=JOBS["items"],
    )

    [ctx] = KaiExecutionContextAdapter().discover_by_ids(["team-alpha/pg-train-mnist-1a2b3c4d"])

    assert ctx["id"] == "uid-pg-1001"
    assert ctx["attempt_id"] == "uid-pg-1001"
    assert ctx["pod_group_uid"] == "uid-pg-1001"
    assert ctx["job_id"] == "team-alpha/pg-train-mnist-1a2b3c4d"
    assert ctx["workload_type"] == "kai"
    assert ctx["scheduler"] == "kai"
    assert ctx["queue_name"] == "research-queue"
    assert ctx["min_member"] == 2
    assert ctx["start_time"] == datetime(2026, 5, 1, 12, 0, tzinfo=timezone.utc)
    # The owning Job's completion closes the window.
    assert ctx["end_time"] == datetime(2026, 5, 1, 12, 32, tzinfo=timezone.utc)
    warnings.assert_not_called()
    assert ctx["nodes"] == ["node005", "node006"]
    assert ctx["pod_names"] == ["train-mnist-0", "train-mnist-1"]
    assert ctx["pod_nodes"] == {"train-mnist-0": "node005", "train-mnist-1": "node006"}


def test_context_does_not_claim_a_failed_node(mocker):
    _wire_kubectl(mocker, podgroups=PODGROUPS["items"], pods=PODS["items"])

    [ctx] = KaiExecutionContextAdapter().discover_by_ids(["team-alpha/pg-train-mnist-1a2b3c4d"])

    assert "failed_node" not in ctx


@pytest.mark.parametrize(
    "owner, state, owner_state",
    [
        (_job("pg-a-job", "uid-job-uid-pg-a", completed="2026-05-01T13:00:00Z"), "COMPLETED", "Complete"),
        (_job("pg-a-job", "uid-job-uid-pg-a", failed_at="2026-05-01T12:45:00Z"), "FAILED", "Failed"),
        (
            _job("pg-a-job", "uid-job-uid-pg-a", failed_at="2026-05-01T12:45:00Z", reason="BackoffLimitExceeded"),
            "FAILED",
            "Failed:BackoffLimitExceeded",
        ),
        (
            _job("pg-a-job", "uid-job-uid-pg-a", failed_at="2026-05-01T12:45:00Z", reason="DeadlineExceeded"),
            "TIMEOUT",
            "Failed:DeadlineExceeded",
        ),
        (_job("pg-a-job", "uid-job-uid-pg-a"), "RUNNING", "Active"),
        (_job("pg-a-job", "uid-job-uid-pg-a", suspended=True), "RUNNING", "Suspended"),
    ],
    ids=["completed", "failed", "backoff-limit", "deadline", "active", "suspended"],
)
def test_job_owner_state(mocker, owner, state, owner_state):
    _wire_kubectl(mocker, podgroups=[_podgroup()], pods=[], jobs=[owner])

    [ctx] = KaiExecutionContextAdapter().discover_by_ids(["team-alpha/pg-a"])

    assert ctx["state"] == state
    assert ctx["owner_state"] == owner_state


def test_job_deadline_is_forwarded_in_minutes(mocker):
    owner = _job(
        "pg-a-job",
        "uid-job-uid-pg-a",
        failed_at="2026-05-01T12:45:00Z",
        reason="DeadlineExceeded",
        deadline_seconds=30,
    )
    _wire_kubectl(mocker, podgroups=[_podgroup()], pods=[], jobs=[owner])

    [ctx] = KaiExecutionContextAdapter().discover_by_ids(["team-alpha/pg-a"])

    assert ctx["state"] == "TIMEOUT"
    assert ctx["time_limit"] == 1


@pytest.mark.parametrize(
    "owner, state, owner_state",
    [
        (_jobset("pg-a-job", "uid-job-uid-pg-a", completed_at="2026-05-01T13:00:00Z"), "COMPLETED", "Completed"),
        (_jobset("pg-a-job", "uid-job-uid-pg-a", failed_at="2026-05-01T12:45:00Z"), "FAILED", "Failed"),
        (_jobset("pg-a-job", "uid-job-uid-pg-a"), "RUNNING", "Active"),
    ],
    ids=["completed", "failed", "active"],
)
def test_jobset_owner_state(mocker, owner, state, owner_state):
    _wire_kubectl(mocker, podgroups=[_podgroup(owner_kind="JobSet")], pods=[], jobsets=[owner])

    [ctx] = KaiExecutionContextAdapter().discover_by_ids(["team-alpha/pg-a"])

    assert ctx["state"] == state
    assert ctx["owner_state"] == owner_state


def test_failed_jobset_reports_the_failed_reason(mocker):
    jobset = _jobset("pg-a-job", "uid-job-uid-pg-a", failed_at="2026-05-01T12:45:00Z")
    jobset["status"]["conditions"][0]["reason"] = "ReachedMaxRestarts"
    _wire_kubectl(mocker, podgroups=[_podgroup(owner_kind="JobSet")], pods=[], jobsets=[jobset])

    [ctx] = KaiExecutionContextAdapter().discover_by_ids(["team-alpha/pg-a"])

    assert ctx["state"] == "FAILED"
    assert ctx["owner_state"] == "Failed:ReachedMaxRestarts"


@pytest.mark.parametrize(
    "started",
    [False, True],
    ids=["unscheduled-fallback", "started-attempt"],
)
def test_jobset_uses_verified_child_deadline_and_failure_reason(
    mocker,
    started,
):
    jobset = _jobset("pg-a-job", "uid-job-uid-pg-a", failed_at="2026-05-01T12:45:00Z")
    jobset["status"]["conditions"][0]["reason"] = "ReachedMaxRestarts"
    children = [
        _job(
            "worker-0",
            "uid-worker-0",
            failed_at="2026-05-01T12:40:00Z",
            reason="DeadlineExceeded",
            jobset=("pg-a-job", "uid-job-uid-pg-a"),
            deadline_seconds=90,
        ),
        _job(
            "worker-1",
            "uid-worker-1",
            jobset=("pg-a-job", "uid-job-uid-pg-a"),
            deadline_seconds=300,
        ),
        _job(
            "stale-worker",
            "uid-stale",
            failed_at="2026-05-01T12:30:00Z",
            reason="BackoffLimitExceeded",
            jobset=("pg-a-job", "old-jobset-uid"),
            deadline_seconds=30,
        ),
    ]
    podgroup = _podgroup(
        owner_kind="JobSet",
        status=({"lastStartTimestamp": "2026-05-01T12:00:00Z"} if started else None),
    )
    _wire_kubectl(
        mocker,
        podgroups=[podgroup],
        pods=[],
        jobs=children,
        jobsets=[jobset],
    )

    [ctx] = KaiExecutionContextAdapter().discover_by_ids(["team-alpha/pg-a"])

    assert ctx["state"] == "TIMEOUT"
    assert ctx["owner_state"] == "Failed:ReachedMaxRestarts"
    assert ctx["time_limit"] == 2


def _lost_pod(name, node):
    pod = _pod(name, node=node, controller=("Job", "uid-job-uid-pg-a"))
    pod["status"]["reason"] = "NodeLost"
    return pod


@pytest.mark.parametrize(
    "owner, state",
    [
        (_job("pg-a-job", "uid-job-uid-pg-a"), "NODE_FAIL"),
        (_job("pg-a-job", "uid-job-uid-pg-a", failed_at="2026-05-01T12:45:00Z"), "NODE_FAIL"),
        (_job("pg-a-job", "uid-job-uid-pg-a", completed="2026-05-01T13:00:00Z"), "COMPLETED"),
    ],
    ids=["active", "failed", "completed"],
)
def test_node_loss_on_a_member_pod_sets_node_fail(mocker, owner, state):
    pods = [_lost_pod("a-0", "node002"), _lost_pod("a-1", "node001")]
    _wire_kubectl(mocker, podgroups=[_podgroup()], pods=pods, jobs=[owner])

    [ctx] = KaiExecutionContextAdapter().discover_by_ids(["team-alpha/pg-a"])

    assert ctx["state"] == state
    if state == "NODE_FAIL":
        assert ctx["failed_node"] == "node001"
    else:
        assert "failed_node" not in ctx


def test_healthy_pods_leave_no_failed_node(mocker):
    pod = _pod("a-0", controller=("Job", "uid-job-uid-pg-a"))
    _wire_kubectl(mocker, podgroups=[_podgroup()], pods=[pod], jobs=[_job("pg-a-job", "uid-job-uid-pg-a")])

    [ctx] = KaiExecutionContextAdapter().discover_by_ids(["team-alpha/pg-a"])

    assert "failed_node" not in ctx


def test_podgc_disruption_sets_node_fail(mocker):
    pod = _pod("a-0", controller=("Job", "uid-job-uid-pg-a"))
    pod["status"]["conditions"] = [
        {
            "type": "DisruptionTarget",
            "status": "True",
            "reason": "DeletionByPodGC",
            "lastTransitionTime": "2026-05-01T12:30:00Z",
        }
    ]
    _wire_kubectl(mocker, podgroups=[_podgroup()], pods=[pod], jobs=[_job("pg-a-job", "uid-job-uid-pg-a")])

    [ctx] = KaiExecutionContextAdapter().discover_by_ids(["team-alpha/pg-a"])

    assert ctx["state"] == "NODE_FAIL"
    assert ctx["failed_node"] == "node001"


def test_node_loss_on_a_stale_jobset_pod_is_ignored(mocker):
    pg = _podgroup(owner_kind="JobSet")
    jobs = [
        _job("current", "uid-current", jobset=("pg-a-job", "uid-job-uid-pg-a")),
        _job("stale", "uid-stale", jobset=("pg-a-job", "uid-old-jobset")),
    ]
    stale = _pod("stale-0", node="node009", controller=("Job", "uid-stale"))
    stale["status"]["reason"] = "NodeLost"
    pods = [_pod("current-0", controller=("Job", "uid-current")), stale]
    _wire_kubectl(mocker, podgroups=[pg], pods=pods, jobs=jobs)

    [ctx] = KaiExecutionContextAdapter().discover_by_ids(["team-alpha/pg-a"])

    assert ctx["state"] == "RUNNING"
    assert "failed_node" not in ctx


def test_surviving_pods_do_not_change_the_owner_state(mocker):
    pod = _pod("a-0", controller=("Job", "uid-job-uid-pg-a"))
    _wire_kubectl(mocker, podgroups=[_podgroup()], pods=[pod], jobs=[_job("pg-a-job", "uid-job-uid-pg-a")])

    [ctx] = KaiExecutionContextAdapter().discover_by_ids(["team-alpha/pg-a"])

    assert ctx["state"] == "RUNNING"


def test_current_status_is_preserved_raw(mocker):
    _wire_kubectl(mocker, podgroups=PODGROUPS["items"], pods=PODS["items"])

    [ctx] = KaiExecutionContextAdapter().discover_by_ids(["team-alpha/pg-train-mnist-1a2b3c4d"])

    assert ctx["scheduling_conditions"][0]["type"] == "Unschedulable"
    assert ctx["resources_status"] == {"allocated": {"nvidia.com/gpu": "2"}}


def test_removed_status_fields_are_ignored(mocker):
    old = _podgroup(status={"phase": "Running", "running": 2, "failed": 0})
    _wire_kubectl(mocker, podgroups=[old], pods=[])

    [ctx] = KaiExecutionContextAdapter().discover_by_ids(["team-alpha/pg-a"])

    assert ctx["state"] == "RUNNING"
    assert "scheduling_conditions" not in ctx
    assert "resources_status" not in ctx


def test_owner_comes_from_top_owner_annotation(mocker):
    _wire_kubectl(mocker, podgroups=PODGROUPS["items"], pods=PODS["items"])

    [ctx] = KaiExecutionContextAdapter().discover_by_ids(["team-alpha/pg-train-mnist-1a2b3c4d"])

    assert (ctx["owner_kind"], ctx["owner_name"], ctx["owner_uid"]) == ("Job", "train-mnist", "uid-job-1001")


@pytest.mark.parametrize(
    "api_version, kind, expected_group, expected_api_version",
    [
        ("batch/v1", "Job", None, "batch/v1"),
        ("jobset.x-k8s.io/v1alpha2", "JobSet", "jobset.x-k8s.io", None),
        ("leaderworkerset.x-k8s.io/v1", "LeaderWorkerSet", "leaderworkerset.x-k8s.io", "v1"),
        ("kubeflow.org/v1", "PyTorchJob", "kubeflow.org", "v1"),
        ("ray.io/v1", "RayJob", "ray.io", "v1"),
        ("ray.io/v1alpha1", "RayJob", "ray.io", "v1alpha1"),
        ("apps/v1", "Deployment", None, "apps/v1"),
        ("nvidia.com/v1alpha1", "DynamoGraphDeployment", "nvidia.com", "v1alpha1"),
    ],
)
def test_owner_falls_back_to_controller_owner_reference(
    mocker,
    api_version,
    kind,
    expected_group,
    expected_api_version,
):
    pg = _podgroup(owner=False)
    pg["metadata"]["ownerReferences"] = [
        {"apiVersion": api_version, "kind": kind, "name": "owner", "uid": "uid-owner", "controller": True},
    ]
    fake = _wire_kubectl(mocker, podgroups=[pg], pods=[])

    [ctx] = KaiExecutionContextAdapter().discover_by_ids(["team-alpha/pg-a"])

    assert (ctx["owner_kind"], ctx["owner_name"], ctx["owner_uid"]) == (kind, "owner", "uid-owner")
    assert ctx["podgroup_shape"] == "owned"
    assert any(
        call["op"] == "get_one"
        and call["kind"] == kind
        and call["group"] == expected_group
        and call["api_version"] == expected_api_version
        for call in fake.calls
    )


@pytest.mark.parametrize(
    "kind",
    [
        "Job",
        "JobSet",
        "LeaderWorkerSet",
        "PyTorchJob",
        "RayJob",
        "Deployment",
        "DynamoGraphDeployment",
    ],
)
def test_top_owner_without_group_is_accepted_for_supported_kinds(mocker, kind):
    pg = _podgroup(owner_kind=kind, omit_group=True)
    fake = _wire_kubectl(mocker, podgroups=[pg], pods=[])

    [ctx] = KaiExecutionContextAdapter().discover_by_ids(["team-alpha/pg-a"])

    assert ctx["owner_kind"] == kind
    assert ctx["owner_name"] == "pg-a-job"
    assert ctx["owner_uid"] == "uid-job-uid-pg-a"
    expected_version = _DEFAULT_OWNER_VERSIONS.get(kind, "v1")
    if kind in {"LeaderWorkerSet", "PyTorchJob", "RayJob", "DynamoGraphDeployment"}:
        assert any(
            call["op"] == "get_one" and call["kind"] == kind and call["api_version"] == expected_version
            for call in fake.calls
        )


def test_top_owner_custom_version_is_used_for_group_lookup(mocker):
    pg = _podgroup(owner_kind="RayJob", owner_version="v1alpha1")
    fake = _wire_kubectl(mocker, podgroups=[pg], pods=[])

    [ctx] = KaiExecutionContextAdapter().discover_by_ids(["team-alpha/pg-a"])

    assert ctx["owner_kind"] == "RayJob"
    assert any(
        call["op"] == "get_one"
        and call["kind"] == "RayJob"
        and call["group"] == "ray.io"
        and call["api_version"] == "v1alpha1"
        for call in fake.calls
    )


def test_unserved_owner_version_falls_back_to_group_lookup(mocker):
    pg = _podgroup(owner_kind="RayJob", owner_version="v1alpha1")
    fake = _wire_kubectl(mocker, podgroups=[pg], pods=[])
    fake.versioned_failures[("RayJob", "v1alpha1")] = KubernetesClientError(
        "Kubernetes resource discovery failed for 'RayJob': ResourceNotFoundError: No matches found"
    )

    [ctx] = KaiExecutionContextAdapter().discover_by_ids(["team-alpha/pg-a"])

    assert ctx["owner_kind"] == "RayJob"
    assert [
        (call["group"], call["api_version"])
        for call in fake.calls
        if call["op"] == "get_one" and call["kind"] == "RayJob"
    ] == [
        ("ray.io", "v1alpha1"),
        ("ray.io", None),
    ]


def test_an_owner_version_removed_while_cached_api_discovery_lists_it_is_read_at_the_served_version(
    monkeypatch, tmp_path
):
    """The client reloads its stale API discovery on the 404, and the owner is then read through its API group."""
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    pg = _podgroup(owner_kind="RayJob", owner_version="v1alpha1")
    served = {"PodGroup": ["scheduling.run.ai/v2alpha2"], "RayJob": ["ray.io/v1alpha1"]}
    objects = {
        "/apis/scheduling.run.ai/v2alpha2/namespaces/team-alpha/podgroups/pg-a": pg,
        "/api/v1/namespaces/team-alpha/pods": {"kind": "PodList", "items": []},
        "/apis/ray.io/v1/namespaces/team-alpha/rayjobs/pg-a-job": {
            "kind": "RayJob",
            "apiVersion": "ray.io/v1",
            **_rayjob("pg-a-job", "uid-job-uid-pg-a"),
        },
    }
    # An earlier run caches RayJob at v1alpha1 in the client library's discovery cache file.
    DynamicClient(_stand_in_api_client(served, objects)).resources.get(kind="RayJob", api_version="ray.io/v1alpha1")
    served["RayJob"] = ["ray.io/v1"]
    adapter = KaiExecutionContextAdapter()
    adapter._kubernetes._api = DynamicClient(_stand_in_api_client(served, objects))

    [ctx] = adapter.discover_by_ids(["team-alpha/pg-a"])

    assert ctx["owner_kind"] == "RayJob"
    assert adapter.discovery_incomplete is False


@pytest.mark.parametrize(
    ("kind", "cached", "expected_requests"),
    [
        pytest.param(
            "PodGroup",
            ["scheduling.run.ai/v2alpha2", "scheduling.run.ai/v2"],
            [
                "/version",
                "/apis",
                "/apis/scheduling.run.ai/v2",
                "/apis/scheduling.run.ai/v2/namespaces/team-alpha/podgroups/pg-a",
                "/api/v1",
                "/apis/batch/v1",
                "/api/v1/namespaces/team-alpha/pods",
                "/apis/jobset.x-k8s.io/v1alpha2",
                "/apis/jobset.x-k8s.io/v1alpha2/namespaces/team-alpha/jobsets/pg-a-job",
                "/apis/batch/v1/namespaces/team-alpha/jobs",
            ],
            id="podgroup",
        ),
        pytest.param(
            "JobSet",
            ["jobset.x-k8s.io/v1alpha1", "jobset.x-k8s.io/v1alpha2"],
            [
                "/apis/scheduling.run.ai/v2",
                "/apis/scheduling.run.ai/v2/namespaces/team-alpha/podgroups/pg-a",
                "/api/v1",
                "/apis/batch/v1",
                "/api/v1/namespaces/team-alpha/pods",
                "/version",
                "/apis",
                "/apis/jobset.x-k8s.io/v1alpha2",
                "/apis/jobset.x-k8s.io/v1alpha2/namespaces/team-alpha/jobsets/pg-a-job",
                "/apis/batch/v1",
                "/apis/batch/v1/namespaces/team-alpha/jobs",
            ],
            id="jobset-owner",
        ),
    ],
)
def test_a_kind_cached_at_a_removed_version_next_to_the_served_one_is_read_at_the_served_version(
    monkeypatch, tmp_path, kind, cached, expected_requests
):
    """The group lookup matches both cached versions, so the client reloads its API discovery and resolves it again."""
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    served = {"PodGroup": ["scheduling.run.ai/v2"], "JobSet": ["jobset.x-k8s.io/v1alpha2"], "Job": ["batch/v1"]}
    # An earlier run caches `kind` at both versions in the client library's discovery cache file.
    resources = DynamicClient(_stand_in_api_client({**served, kind: cached}, {})).resources
    resources.get(kind=kind, api_version=cached[0])
    resources.get(kind=kind, api_version=cached[1])
    objects = {
        "/apis/scheduling.run.ai/v2/namespaces/team-alpha/podgroups/pg-a": {
            **_podgroup(owner_kind="JobSet"),
            "apiVersion": "scheduling.run.ai/v2",
        },
        "/api/v1/namespaces/team-alpha/pods": {"kind": "PodList", "items": []},
        "/apis/jobset.x-k8s.io/v1alpha2/namespaces/team-alpha/jobsets/pg-a-job": {
            "kind": "JobSet",
            "apiVersion": "jobset.x-k8s.io/v1alpha2",
            **_jobset("pg-a-job", "uid-job-uid-pg-a"),
        },
        "/apis/batch/v1/namespaces/team-alpha/jobs": {"kind": "JobList", "items": []},
    }
    requests: list[str] = []
    adapter = KaiExecutionContextAdapter()
    adapter._kubernetes._api = DynamicClient(_stand_in_api_client(served, objects, requests))

    [ctx] = adapter.discover_by_ids(["team-alpha/pg-a"])

    assert (ctx["job_id"], ctx["owner_kind"]) == ("team-alpha/pg-a", "JobSet")
    assert adapter.discovery_incomplete is False
    assert requests == expected_requests


def test_a_podgroup_lookup_whose_api_discovery_reload_fails_is_skipped_and_marks_discovery_incomplete(
    mocker, monkeypatch, tmp_path
):
    """The client raises the 404 when the reload fails, so the adapter handles it as without a reload."""
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    served = {"PodGroup": ["scheduling.run.ai/v2alpha2"]}
    # An earlier run caches PodGroup at v2alpha2 in the client library's discovery cache file.
    DynamicClient(_stand_in_api_client(served, {})).resources.get(kind="PodGroup", group="scheduling.run.ai")
    served["PodGroup"] = ["scheduling.run.ai/v2"]
    adapter = KaiExecutionContextAdapter()
    adapter._kubernetes._api = DynamicClient(_stand_in_api_client(served, {}))
    reload = mocker.patch.object(
        adapter._kubernetes._api.resources, "invalidate_cache", side_effect=RuntimeError("timed out")
    )

    assert adapter.discover_by_ids(["team-alpha/pg-a"]) == []
    assert adapter.discovery_incomplete is True
    reload.assert_called_once_with()


def test_malformed_top_owner_annotation_leaves_the_podgroup_unowned(mocker):
    pg = _podgroup(owner=False)
    pg["metadata"]["annotations"] = {"kai.scheduler/top-owner-metadata": "{not: [valid"}
    _wire_kubectl(mocker, podgroups=[pg], pods=[])

    assert KaiExecutionContextAdapter().discover_by_ids(["team-alpha/pg-a"]) == []


def test_hierarchical_podgroup_is_emitted_and_flagged(mocker):
    pg = _podgroup(
        owner_kind="JobSet",
        spec={"queue": "q", "subGroups": [{"name": "decode", "minMember": 1}]},
    )
    _wire_kubectl(mocker, podgroups=[pg], pods=[])

    [ctx] = KaiExecutionContextAdapter().discover_by_ids(["team-alpha/pg-a"])

    assert ctx["podgroup_shape"] == "hierarchical"


def test_recreated_podgroup_under_unchanged_job_is_a_known_limitation(mocker):
    """Documents an accepted gap: Kubernetes exposes no reliable signal to
    tell a leftover Pod from an earlier, same-named PodGroup incarnation
    apart from a genuine new member when the owning Job is unchanged (see
    `_member_pods`). Both pods share the live owner Job UID, so both are
    treated as members; this is intentional, not a regression to "fix" with
    an unreliable timestamp guard."""
    new_pg = _podgroup(uid="uid-pg-new", created="2026-05-01T14:00:00Z")
    owner_uid = "uid-job-uid-pg-new"
    pods = [
        _pod(
            "old-0",
            created="2026-05-01T12:00:00Z",
            node="node-old",
            phase="Failed",
            controller=("Job", owner_uid),
        ),
        _pod(
            "new-0",
            created="2026-05-01T14:00:01Z",
            node="node-new",
            controller=("Job", owner_uid),
        ),
    ]
    _wire_kubectl(mocker, podgroups=[new_pg], pods=pods)

    [ctx] = KaiExecutionContextAdapter().discover_by_ids(["team-alpha/pg-a"])

    assert ctx["id"] == "uid-pg-new"
    assert ctx["pod_names"] == ["new-0", "old-0"]
    assert ctx["nodes"] == ["node-new", "node-old"]


def test_pod_created_before_its_podgroup_is_a_member(mocker):
    """KAI can create a PodGroup after submitting its Pods, so a Pod
    predating its PodGroup is the normal case, not stale-incarnation
    evidence; membership must not exclude it."""
    pg = _podgroup(created="2026-05-01T12:00:00Z")
    pod = _pod(
        "early-0",
        created="2026-05-01T11:59:00Z",
        node="node-early",
        controller=("Job", "uid-job-uid-pg-a"),
    )
    _wire_kubectl(mocker, podgroups=[pg], pods=[pod])

    [ctx] = KaiExecutionContextAdapter().discover_by_ids(["team-alpha/pg-a"])

    assert ctx["pod_names"] == ["early-0"]
    assert ctx["nodes"] == ["node-early"]
    assert ctx["start_time"] == datetime(2026, 5, 1, 11, 59, tzinfo=timezone.utc)


def test_pod_membership_does_not_require_managed_fields(mocker):
    pg = _podgroup()
    pod = _pod("ambiguous-0", controller=("Job", "uid-job-uid-pg-a"))
    del pod["metadata"]["managedFields"]
    _wire_kubectl(mocker, podgroups=[pg], pods=[pod])

    [ctx] = KaiExecutionContextAdapter().discover_by_ids(["team-alpha/pg-a"])

    assert ctx["pod_names"] == ["ambiguous-0"]
    assert ctx["nodes"] == ["node001"]


def test_time_range_uses_a_member_pod_that_predates_its_podgroup(mocker):
    pg = _podgroup(created="2026-05-01T12:00:00Z")
    pod = _pod(
        "early-0",
        created="2026-05-01T11:59:00Z",
        controller=("Job", "uid-job-uid-pg-a"),
    )
    _wire_kubectl(mocker, podgroups=[pg], pods=[pod])

    contexts = KaiExecutionContextAdapter(namespace="team-alpha").discover_by_time_range(
        datetime(2026, 5, 1, 11, 58, tzinfo=timezone.utc),
        datetime(2026, 5, 1, 11, 59, 30, tzinfo=timezone.utc),
    )

    assert [ctx["id"] for ctx in contexts] == ["uid-pg-a"]


def test_pod_with_a_non_job_controller_is_not_joined(mocker):
    pod = _pod("rs-0", node="node-rs", controller=("ReplicaSet", "uid-rs"))
    pg = _podgroup()
    _wire_kubectl(mocker, podgroups=[pg], pods=[pod])

    [ctx] = KaiExecutionContextAdapter().discover_by_ids(["team-alpha/pg-a"])

    assert "pod_names" not in ctx


def test_pod_without_controller_is_not_joined(mocker):
    _wire_kubectl(mocker, podgroups=[_podgroup()], pods=[_pod("bare-0")])

    [ctx] = KaiExecutionContextAdapter().discover_by_ids(["team-alpha/pg-a"])

    assert "pod_names" not in ctx


def test_same_name_in_another_namespace_is_not_joined(mocker):
    pods = [
        _pod("mine-0", namespace="team-alpha", node="node-a", controller=("Job", "uid-job-uid-pg-a")),
        _pod("theirs-0", namespace="team-beta", node="node-b", controller=("Job", "uid-job-uid-pg-a")),
    ]
    _wire_kubectl(mocker, podgroups=[_podgroup()], pods=pods)

    [ctx] = KaiExecutionContextAdapter().discover_by_ids(["team-alpha/pg-a"])

    assert ctx["pod_names"] == ["mine-0"]
    assert ctx["nodes"] == ["node-a"]


def test_missing_podgroup_is_skipped(mocker):
    _wire_kubectl(mocker, podgroups=[], pods=[])

    assert KaiExecutionContextAdapter().discover_by_ids(["team-alpha/gone"]) == []


def test_podgroup_deleted_between_list_and_lookup_is_skipped(mocker):
    """The listing saw the PodGroup but a later lookup finds nothing."""
    pg = _podgroup()
    fake = _wire_kubectl(mocker, podgroups=[pg], pods=[])
    adapter = KaiExecutionContextAdapter(namespace="team-alpha")
    assert len(adapter.discover_by_time_range(START, END)) == 1

    fake.podgroups = []

    assert adapter.discover_by_ids(["team-alpha/pg-a"]) == []


def test_malformed_podgroups_are_skipped(mocker):
    no_uid = _podgroup(uid="")
    no_created = _podgroup(name="pg-b", uid="uid-b", created="")
    ok = _podgroup(name="pg-c", uid="uid-c")
    _wire_kubectl(mocker, podgroups=[no_uid, no_created, ok], pods=[])

    contexts = KaiExecutionContextAdapter(namespace="team-alpha").discover_by_time_range(START, END)

    assert [c["id"] for c in contexts] == ["uid-c"]


def test_active_job_window_ends_now_without_a_warning(mocker, warnings, frozen_now):
    pod = _pod("a-0", controller=("Job", "uid-job-uid-pg-a"))
    _wire_kubectl(mocker, podgroups=[_podgroup()], pods=[pod], jobs=[_job("pg-a-job", "uid-job-uid-pg-a")])

    [ctx] = KaiExecutionContextAdapter().discover_by_ids(["team-alpha/pg-a"])

    assert ctx["end_time"] == frozen_now
    warnings.assert_not_called()


def test_completed_job_end_survives_pod_deletion(mocker, warnings):
    job = _job("pg-a-job", "uid-job-uid-pg-a", completed="2026-05-01T13:00:00Z")
    _wire_kubectl(mocker, podgroups=[_podgroup()], pods=[], jobs=[job])

    [ctx] = KaiExecutionContextAdapter().discover_by_ids(["team-alpha/pg-a"])

    assert ctx["end_time"] == datetime(2026, 5, 1, 13, 0, tzinfo=timezone.utc)
    assert ctx["nodes"] == []
    assert "pod_names" not in ctx
    assert "node list unavailable" in _logged(warnings)


def test_failed_job_end_is_the_failed_condition_time(mocker, warnings):
    job = _job("pg-a-job", "uid-job-uid-pg-a", failed_at="2026-05-01T12:45:00Z")
    pod = _pod("a-0", controller=("Job", "uid-job-uid-pg-a"))
    _wire_kubectl(mocker, podgroups=[_podgroup()], pods=[pod], jobs=[job])

    [ctx] = KaiExecutionContextAdapter().discover_by_ids(["team-alpha/pg-a"])

    assert ctx["end_time"] == datetime(2026, 5, 1, 12, 45, tzinfo=timezone.utc)
    warnings.assert_not_called()


@pytest.mark.parametrize(
    "owner, expected_end",
    [
        (_jobset("pg-a-job", "uid-job-uid-pg-a", completed_at="2026-05-01T13:00:00Z"), "2026-05-01T13:00:00Z"),
        (_jobset("pg-a-job", "uid-job-uid-pg-a", failed_at="2026-05-01T12:45:00Z"), "2026-05-01T12:45:00Z"),
    ],
    ids=["completed", "failed"],
)
def test_terminal_jobset_condition_supplies_end_time(mocker, owner, expected_end):
    pg = _podgroup(owner_kind="JobSet")
    _wire_kubectl(mocker, podgroups=[pg], pods=[], jobsets=[owner])

    [ctx] = KaiExecutionContextAdapter().discover_by_ids(["team-alpha/pg-a"])

    assert ctx["owner_kind"] == "JobSet"
    assert ctx["end_time"] == datetime.fromisoformat(expected_end)


def test_active_jobset_window_ends_now(mocker, frozen_now):
    pg = _podgroup(owner_kind="JobSet")
    _wire_kubectl(mocker, podgroups=[pg], pods=[])

    [ctx] = KaiExecutionContextAdapter().discover_by_ids(["team-alpha/pg-a"])

    assert ctx["end_time"] == frozen_now


def test_jobset_joins_only_pods_from_current_child_jobs(mocker):
    pg = _podgroup(owner_kind="JobSet")
    jobset_name = "pg-a-job"
    jobset_uid = "uid-job-uid-pg-a"
    jobs = [
        _job("current", "uid-current", jobset=(jobset_name, jobset_uid)),
        _job("stale", "uid-stale", jobset=(jobset_name, "uid-old-jobset")),
    ]
    pods = [
        _pod("current-0", controller=("Job", "uid-current")),
        _pod("stale-0", controller=("Job", "uid-stale")),
    ]
    fake = _wire_kubectl(mocker, podgroups=[pg], pods=pods, jobs=jobs)

    [ctx] = KaiExecutionContextAdapter().discover_by_ids(["team-alpha/pg-a"])

    assert ctx["pod_names"] == ["current-0"]
    assert any(call["kind"] == "JobSet" and call["group"] == "jobset.x-k8s.io" for call in fake.calls)
    assert any(call["kind"] == "Job" and call["api_version"] == "batch/v1" for call in fake.calls)
    assert any(call["kind"] == "Pod" and call["api_version"] == "v1" for call in fake.calls)


def test_member_without_a_node_contributes_no_node(mocker):
    job = _job("pg-a-job", "uid-job-uid-pg-a", completed="2026-05-01T13:00:00Z")
    pods = [
        _pod("a-0", node="node001", controller=("Job", "uid-job-uid-pg-a")),
        _pod("a-1", node=None, controller=("Job", "uid-job-uid-pg-a")),
    ]
    _wire_kubectl(mocker, podgroups=[_podgroup()], pods=pods, jobs=[job])

    [ctx] = KaiExecutionContextAdapter().discover_by_ids(["team-alpha/pg-a"])

    assert ctx["pod_names"] == ["a-0", "a-1"]
    assert ctx["nodes"] == ["node001"]


def test_surviving_terminal_pods_do_not_prove_completion(mocker, frozen_now):
    pod = _pod(
        "a-0",
        phase="Succeeded",
        finished="2026-05-01T12:30:00Z",
        controller=("Job", "uid-job-uid-pg-a"),
    )
    _wire_kubectl(mocker, podgroups=[_podgroup()], pods=[pod], jobs=[_job("pg-a-job", "uid-job-uid-pg-a")])

    [ctx] = KaiExecutionContextAdapter().discover_by_ids(["team-alpha/pg-a"])

    assert ctx["end_time"] == frozen_now


def _non_batch_job_podgroup():
    pg = _podgroup()
    pg["metadata"]["annotations"]["kai.scheduler/top-owner-metadata"] += "group: example.com\n"
    return pg


@pytest.mark.parametrize(
    "podgroup, jobs, reason",
    [
        (_podgroup(owner=False), [], "not owned by a supported workload"),
        (_podgroup(owner_kind="CronJob"), [], "not owned by a supported workload"),
        (_podgroup(owner_kind="JobSet", owner_group="example.com"), [], "not owned by a supported workload"),
        (_podgroup(owner_kind="LeaderWorkerSet", owner_group="example.com"), [], "not owned by a supported workload"),
        (_podgroup(owner_kind="PyTorchJob", owner_group="example.com"), [], "not owned by a supported workload"),
        (_podgroup(owner_kind="RayJob", owner_group="example.com"), [], "not owned by a supported workload"),
        (_podgroup(owner_kind="Deployment", owner_group="example.com"), [], "not owned by a supported workload"),
        (
            _podgroup(owner_kind="DynamoGraphDeployment", owner_group="example.com"),
            [],
            "not owned by a supported workload",
        ),
        (_non_batch_job_podgroup(), [], "not owned by a supported workload"),
        (_podgroup(), [], "owner Job not found"),
        (
            _podgroup(),
            [_job("pg-a-job", "uid-other", completed="2026-05-01T13:00:00Z")],
            "owner Job uid mismatch",
        ),
    ],
    ids=[
        "no-owner",
        "unsupported-kind",
        "non-jobset-group",
        "non-lws-group",
        "non-pytorchjob-group",
        "non-rayjob-group",
        "non-deployment-group",
        "non-dynamo-group",
        "non-batch-job",
        "job-missing",
        "job-reused-name",
    ],
)
def test_podgroup_without_a_verified_owner_job_is_skipped(mocker, podgroup, jobs, reason):
    info = mocker.patch("attribution_blueprint.connectors.execution_contexts.kai.connector.logger.info")
    _wire_kubectl(mocker, podgroups=[podgroup], pods=[], jobs=jobs)

    assert KaiExecutionContextAdapter().discover_by_ids(["team-alpha/pg-a"]) == []
    assert any(f"{reason}; skipping" in str(c.args[0]) for c in info.call_args_list)


def test_unsupported_podgroups_are_not_enriched(mocker):
    fake = _wire_kubectl(mocker, podgroups=[_podgroup(owner_kind="CronJob")], pods=[])

    KaiExecutionContextAdapter(namespace="team-alpha").discover_by_time_range(START, END)

    assert all(call["kind"] not in {"Pod", "Job"} for call in fake.calls[1:])


@pytest.mark.parametrize(
    "owner, state, owner_state, expected_end",
    [
        (
            _pytorchjob("pg-a-job", "uid-job-uid-pg-a", completed="2026-05-01T13:00:00Z"),
            "COMPLETED",
            "Succeeded",
            "2026-05-01T13:00:00Z",
        ),
        (
            _pytorchjob("pg-a-job", "uid-job-uid-pg-a", succeeded_at="2026-05-01T13:05:00Z"),
            "COMPLETED",
            "Succeeded",
            "2026-05-01T13:05:00Z",
        ),
        (
            _pytorchjob("pg-a-job", "uid-job-uid-pg-a", failed_at="2026-05-01T12:45:00Z"),
            "FAILED",
            "Failed",
            "2026-05-01T12:45:00Z",
        ),
        (
            _pytorchjob(
                "pg-a-job",
                "uid-job-uid-pg-a",
                failed_at="2026-05-01T12:45:00Z",
                reason="BackoffLimitExceeded",
            ),
            "FAILED",
            "Failed:BackoffLimitExceeded",
            "2026-05-01T12:45:00Z",
        ),
        (
            _pytorchjob(
                "pg-a-job",
                "uid-job-uid-pg-a",
                failed_at="2026-05-01T12:45:00Z",
                reason="PyTorchJobFailed",
                message="PyTorchJob pg-a-job has failed because it has reached the specified backoff limit",
            ),
            "FAILED",
            "Failed:PyTorchJobFailed",
            "2026-05-01T12:45:00Z",
        ),
        (
            _pytorchjob(
                "pg-a-job",
                "uid-job-uid-pg-a",
                failed_at="2026-05-01T12:45:00Z",
                reason="DeadlineExceeded",
            ),
            "TIMEOUT",
            "Failed:DeadlineExceeded",
            "2026-05-01T12:45:00Z",
        ),
        (
            _pytorchjob(
                "pg-a-job",
                "uid-job-uid-pg-a",
                failed_at="2026-05-01T12:45:00Z",
                reason="PyTorchJobFailed",
                message="PyTorchJob pg-a-job has failed because it was active longer than specified deadline",
            ),
            "TIMEOUT",
            "Failed:PyTorchJobFailed",
            "2026-05-01T12:45:00Z",
        ),
        (
            _pytorchjob(
                "pg-a-job",
                "uid-job-uid-pg-a",
                failed_at="2026-05-01T12:45:00Z",
                message="Job active deadline exceeded",
            ),
            "TIMEOUT",
            "Failed:DeadlineExceeded",
            "2026-05-01T12:45:00Z",
        ),
        (
            _pytorchjob("pg-a-job", "uid-job-uid-pg-a", succeeded=True),
            "COMPLETED",
            "Succeeded",
            None,
        ),
        (
            _pytorchjob("pg-a-job", "uid-job-uid-pg-a", failed=True, reason="BackoffLimitExceeded"),
            "FAILED",
            "Failed:BackoffLimitExceeded",
            None,
        ),
        (
            _pytorchjob("pg-a-job", "uid-job-uid-pg-a", failed=True, reason="DeadlineExceeded"),
            "TIMEOUT",
            "Failed:DeadlineExceeded",
            None,
        ),
        (_pytorchjob("pg-a-job", "uid-job-uid-pg-a"), "RUNNING", "Active", None),
        (_pytorchjob("pg-a-job", "uid-job-uid-pg-a", suspended=True), "RUNNING", "Suspended", None),
    ],
    ids=[
        "completed-time",
        "succeeded-condition",
        "failed",
        "failed-reason",
        "generic-reason-backoff-message",
        "deadline-exceeded",
        "generic-reason-deadline-message",
        "missing-reason-deadline-message",
        "untimed-succeeded-condition",
        "untimed-failed-condition",
        "untimed-deadline-condition",
        "active",
        "suspended",
    ],
)
def test_pytorchjob_owner_state_and_end_time(mocker, owner, state, owner_state, expected_end):
    pg = _podgroup(owner_kind="PyTorchJob")
    pods = [_pod("worker-0", node="node001", controller=("PyTorchJob", "uid-job-uid-pg-a"))]
    _wire_kubectl(mocker, podgroups=[pg], pods=pods, pytorchjobs=[owner])

    before = datetime.now(tz=timezone.utc)
    [ctx] = KaiExecutionContextAdapter().discover_by_ids(["team-alpha/pg-a"])

    assert ctx["owner_kind"] == "PyTorchJob"
    assert ctx["state"] == state
    assert ctx["owner_state"] == owner_state
    assert ctx["nodes"] == ["node001"]
    if expected_end is not None:
        assert ctx["end_time"] == datetime.fromisoformat(expected_end)
    else:
        assert ctx["end_time"] >= before


@pytest.mark.parametrize(
    "owner, state, owner_state, expected_end",
    [
        (
            _rayjob("pg-a-job", "uid-job-uid-pg-a", job_status="SUCCEEDED", end_time="2026-05-01T13:00:00Z"),
            "COMPLETED",
            "Succeeded",
            "2026-05-01T13:00:00Z",
        ),
        (
            _rayjob(
                "pg-a-job",
                "uid-job-uid-pg-a",
                job_status="SUCCEEDED",
                deployment_status="Running",
                ray_job_info={"endTime": "2026-05-01T13:00:00Z"},
            ),
            "COMPLETED",
            "Succeeded",
            "2026-05-01T13:00:00Z",
        ),
        (
            _rayjob("pg-a-job", "uid-job-uid-pg-a", deployment_status="Complete", end_time="2026-05-01T13:00:00Z"),
            "COMPLETED",
            "Succeeded",
            "2026-05-01T13:00:00Z",
        ),
        (
            _rayjob(
                "pg-a-job",
                "uid-job-uid-pg-a",
                job_status="STOPPED",
                deployment_status="Complete",
                end_time="2026-05-01T12:40:00Z",
            ),
            "CANCELLED",
            "Stopped",
            "2026-05-01T12:40:00Z",
        ),
        (
            _rayjob(
                "pg-a-job",
                "uid-job-uid-pg-a",
                job_status="STOPPED",
                deployment_status="Complete",
                reason="JobStoppedByUser",
                end_time="2026-05-01T12:40:00Z",
            ),
            "CANCELLED",
            "Stopped:JobStoppedByUser",
            "2026-05-01T12:40:00Z",
        ),
        (
            _rayjob("pg-a-job", "uid-job-uid-pg-a", job_status="FAILED", end_time="2026-05-01T12:45:00Z"),
            "FAILED",
            "Failed",
            "2026-05-01T12:45:00Z",
        ),
        (
            _rayjob(
                "pg-a-job",
                "uid-job-uid-pg-a",
                job_status="FAILED",
                deployment_status="Running",
                ray_job_info={"endTime": "2026-05-01T12:45:00Z"},
            ),
            "FAILED",
            "Failed",
            "2026-05-01T12:45:00Z",
        ),
        (
            _rayjob(
                "pg-a-job",
                "uid-job-uid-pg-a",
                deployment_status="Failed",
                reason="SubmissionFailed",
                end_time="2026-05-01T12:45:00Z",
            ),
            "FAILED",
            "Failed:SubmissionFailed",
            "2026-05-01T12:45:00Z",
        ),
        (
            _rayjob(
                "pg-a-job",
                "uid-job-uid-pg-a",
                job_status="FAILED",
                reason="DeadlineExceeded",
                end_time="2026-05-01T12:45:00Z",
            ),
            "TIMEOUT",
            "Failed:DeadlineExceeded",
            "2026-05-01T12:45:00Z",
        ),
        (
            _rayjob(
                "pg-a-job",
                "uid-job-uid-pg-a",
                deployment_status="Failed",
                reason="PreRunningDeadlineExceeded",
                end_time="2026-05-01T12:45:00Z",
            ),
            "TIMEOUT",
            "Failed:PreRunningDeadlineExceeded",
            "2026-05-01T12:45:00Z",
        ),
        (
            _rayjob(
                "pg-a-job",
                "uid-job-uid-pg-a",
                job_status="FAILED",
                conditions=[{"type": "Failed", "status": "True", "lastTransitionTime": "2026-05-01T12:50:00Z"}],
            ),
            "FAILED",
            "Failed",
            "2026-05-01T12:50:00Z",
        ),
        (
            _rayjob(
                "pg-a-job",
                "uid-job-uid-pg-a",
                job_status="FAILED",
                deployment_status="Running",
                ray_cluster_status={
                    "conditions": [
                        {"type": "HeadPodReady", "status": "True", "lastTransitionTime": "2026-05-01T12:05:00Z"}
                    ]
                },
            ),
            "FAILED",
            "Failed",
            None,
        ),
        (
            _rayjob(
                "pg-a-job",
                "uid-job-uid-pg-a",
                job_status="FAILED",
                deployment_status="Retrying",
                ray_job_info={"endTime": "2026-05-01T12:45:00Z"},
            ),
            "RUNNING",
            "Active",
            None,
        ),
        (_rayjob("pg-a-job", "uid-job-uid-pg-a", job_status="RUNNING"), "RUNNING", "Active", None),
        (_rayjob("pg-a-job", "uid-job-uid-pg-a", deployment_status="Suspended"), "RUNNING", "Suspended", None),
    ],
    ids=[
        "succeeded",
        "kuberay-v1-34-succeeded",
        "complete-deployment",
        "stopped",
        "stopped-with-reason",
        "failed",
        "kuberay-v1-34-failed",
        "failed-reason",
        "deadline-exceeded",
        "pre-running-deadline-exceeded",
        "failed-condition-fallback",
        "untimed-failed-ignores-ray-cluster-readiness",
        "retrying-after-failed-attempt",
        "running",
        "suspended",
    ],
)
def test_rayjob_owner_state_and_end_time(mocker, owner, state, owner_state, expected_end):
    pg_name = "pg-pg-a-job-uid-job-uid-pg-a"
    pg = _podgroup(name=pg_name, owner_name="pg-a-job", owner_kind="RayJob")
    pods = [
        _pod(
            "ray-worker-0",
            podgroup=pg_name,
            node="node002",
            controller=("RayCluster", "uid-raycluster-1"),
        )
    ]
    _wire_kubectl(mocker, podgroups=[pg], pods=pods, rayjobs=[owner])

    before = datetime.now(tz=timezone.utc)
    [ctx] = KaiExecutionContextAdapter().discover_by_ids([f"team-alpha/{pg_name}"])

    assert ctx["owner_kind"] == "RayJob"
    assert ctx["state"] == state
    assert ctx["owner_state"] == owner_state
    assert ctx["nodes"] == ["node002"]
    if expected_end is not None:
        assert ctx["end_time"] == datetime.fromisoformat(expected_end)
    else:
        assert ctx["end_time"] >= before


@pytest.mark.parametrize(
    "owner, state, owner_state, expected_end",
    [
        (
            _deployment(
                "pg-a-job",
                "uid-job-uid-pg-a",
                conditions=[
                    {
                        "type": "Progressing",
                        "status": "True",
                        "reason": "NewReplicaSetAvailable",
                        "lastTransitionTime": "2026-05-01T12:05:00Z",
                    }
                ],
            ),
            "RUNNING",
            "Active",
            None,
        ),
        (
            _deployment(
                "pg-a-job",
                "uid-job-uid-pg-a",
                conditions=[
                    {
                        "type": "Progressing",
                        "status": "False",
                        "reason": "ProgressDeadlineExceeded",
                        "lastTransitionTime": "2026-05-01T12:45:00Z",
                    }
                ],
            ),
            "RUNNING",
            "ProgressDeadlineExceeded",
            None,
        ),
    ],
    ids=["active", "progress-deadline-exceeded"],
)
def test_deployment_owner_state_and_end_time(mocker, owner, state, owner_state, expected_end):
    pg_name = "pg-pg-a-job-uid-job-uid-pg-a"
    pg = _podgroup(name=pg_name, owner_name="pg-a-job", owner_kind="Deployment")
    pods = [
        _pod(
            "deploy-pod-0",
            podgroup=pg_name,
            node="node003",
            controller=("ReplicaSet", "uid-rs-1"),
        )
    ]
    _wire_kubectl(mocker, podgroups=[pg], pods=pods, deployments=[owner])

    before = datetime.now(tz=timezone.utc)
    [ctx] = KaiExecutionContextAdapter().discover_by_ids([f"team-alpha/{pg_name}"])

    assert ctx["owner_kind"] == "Deployment"
    assert ctx["state"] == state
    assert ctx["owner_state"] == owner_state
    assert ctx["nodes"] == ["node003"]
    if expected_end is not None:
        assert ctx["end_time"] == datetime.fromisoformat(expected_end)
    else:
        assert ctx["end_time"] >= before


@pytest.mark.parametrize(
    "owner, state, owner_state, expected_end",
    [
        (
            _lws(
                "pg-a-job",
                "uid-job-uid-pg-a",
                conditions=[{"type": "Available", "status": "True", "lastTransitionTime": "2026-05-01T12:05:00Z"}],
            ),
            "RUNNING",
            "Active",
            None,
        ),
        (
            _lws(
                "pg-a-job",
                "uid-job-uid-pg-a",
                conditions=[
                    {"type": "Available", "status": "False", "lastTransitionTime": "2026-05-01T12:40:00Z"},
                    {"type": "Progressing", "status": "False", "lastTransitionTime": "2026-05-01T12:45:00Z"},
                    {"type": "UpdateInProgress", "status": "False", "lastTransitionTime": "2026-05-01T12:30:00Z"},
                ],
            ),
            "RUNNING",
            "Active",
            None,
        ),
        (
            _lws(
                "pg-a-job",
                "uid-job-uid-pg-a",
                conditions=[
                    {
                        "type": "Failed",
                        "status": "True",
                        "reason": "ReplicaFailure",
                        "lastTransitionTime": "2026-05-01T12:45:00Z",
                    }
                ],
            ),
            "FAILED",
            "Failed:ReplicaFailure",
            "2026-05-01T12:45:00Z",
        ),
    ],
    ids=["active", "unavailable-not-terminal", "failed-condition"],
)
def test_leaderworkerset_owner_state_and_end_time(mocker, owner, state, owner_state, expected_end):
    pg_name = "pg-pg-a-job-uid-job-uid-pg-a-group-0"
    pg = _podgroup(name=pg_name, owner_name="pg-a-job", owner_kind="LeaderWorkerSet")
    pods = [
        _pod(
            "lws-0-0",
            podgroup=pg_name,
            node="node004",
            controller=("StatefulSet", "uid-sts-1"),
        )
    ]
    _wire_kubectl(mocker, podgroups=[pg], pods=pods, leaderworkersets=[owner])

    before = datetime.now(tz=timezone.utc)
    [ctx] = KaiExecutionContextAdapter().discover_by_ids([f"team-alpha/{pg_name}"])

    assert ctx["owner_kind"] == "LeaderWorkerSet"
    assert ctx["state"] == state
    assert ctx["owner_state"] == owner_state
    assert ctx["nodes"] == ["node004"]
    if expected_end is not None:
        assert ctx["end_time"] == datetime.fromisoformat(expected_end)
    else:
        assert ctx["end_time"] >= before


@pytest.mark.parametrize(
    "owner, state, owner_state",
    [
        (_dynamo("pg-a-job", "uid-job-uid-pg-a", state="successful"), "RUNNING", "Active"),
        (
            _dynamo(
                "pg-a-job",
                "uid-job-uid-pg-a",
                state="failed",
                conditions=[
                    {
                        "type": "Ready",
                        "status": "False",
                        "reason": "ComponentCrash",
                        "lastTransitionTime": "2026-05-01T12:45:00Z",
                    }
                ],
            ),
            "RUNNING",
            "Failed:ComponentCrash",
        ),
        (
            _dynamo(
                "pg-a-job",
                "uid-job-uid-pg-a",
                state="failed",
                reason="StartupCrash",
            ),
            "RUNNING",
            "Failed:StartupCrash",
        ),
        (
            _dynamo(
                "pg-a-job",
                "uid-job-uid-pg-a",
                conditions=[
                    {
                        "type": "Ready",
                        "status": "False",
                        "reason": "Failed",
                        "lastTransitionTime": "2026-05-01T12:50:00Z",
                    }
                ],
            ),
            "RUNNING",
            "Failed",
        ),
    ],
    ids=["active", "failed-state", "untimed-failed-state", "failed-ready-condition"],
)
def test_dynamographdeployment_owner_state_and_end_time(mocker, owner, state, owner_state):
    pg_name = "pg-uid-job-uid-pg-a-decode"
    pg = _podgroup(name=pg_name, owner_name="pg-a-job", owner_kind="DynamoGraphDeployment")
    pods = [
        _pod(
            "dynamo-worker-0",
            podgroup=pg_name,
            node="node005",
            controller=("StatefulSet", "uid-sts-1"),
        )
    ]
    _wire_kubectl(mocker, podgroups=[pg], pods=pods, dynamographdeployments=[owner])

    before = datetime.now(tz=timezone.utc)
    [ctx] = KaiExecutionContextAdapter().discover_by_ids([f"team-alpha/{pg_name}"])

    assert ctx["owner_kind"] == "DynamoGraphDeployment"
    assert ctx["state"] == state
    assert ctx["owner_state"] == owner_state
    assert ctx["nodes"] == ["node005"]
    assert ctx["end_time"] >= before


def test_failed_dynamographdeployment_sets_node_fail_on_member_pod_node_loss(mocker):
    pg_name = "pg-uid-job-uid-pg-a-decode"
    pg = _podgroup(name=pg_name, owner_name="pg-a-job", owner_kind="DynamoGraphDeployment")
    owner = _dynamo(
        "pg-a-job",
        "uid-job-uid-pg-a",
        state="failed",
        conditions=[
            {
                "type": "Ready",
                "status": "False",
                "reason": "ComponentCrash",
                "lastTransitionTime": "2026-05-01T12:45:00Z",
            }
        ],
    )
    lost = _pod(
        "dynamo-worker-0",
        podgroup=pg_name,
        node="node005",
        controller=("StatefulSet", "uid-sts-1"),
    )
    lost["status"]["reason"] = "NodeLost"
    _wire_kubectl(mocker, podgroups=[pg], pods=[lost], dynamographdeployments=[owner])

    before = datetime.now(tz=timezone.utc)
    [ctx] = KaiExecutionContextAdapter().discover_by_ids([f"team-alpha/{pg_name}"])

    assert ctx["state"] == "NODE_FAIL"
    assert ctx["owner_state"] == "Failed:ComponentCrash"
    assert ctx["failed_node"] == "node005"
    assert ctx["end_time"] >= before


@pytest.mark.parametrize(
    "owner_kind",
    [
        "LeaderWorkerSet",
        "PyTorchJob",
        "RayJob",
        "Deployment",
        "DynamoGraphDeployment",
    ],
)
def test_node_loss_on_non_job_owner_pod_sets_node_fail(mocker, owner_kind):
    pg = _podgroup(owner_kind=owner_kind)
    lost = _pod("member-0", node="node007", top_owner=(owner_kind, "uid-job-uid-pg-a"))
    lost["status"]["reason"] = "NodeLost"
    _wire_kubectl(mocker, podgroups=[pg], pods=[lost])

    [ctx] = KaiExecutionContextAdapter().discover_by_ids(["team-alpha/pg-a"])

    assert ctx["owner_kind"] == owner_kind
    assert ctx["state"] == "NODE_FAIL"
    assert ctx["owner_state"] == "Active"
    assert ctx["failed_node"] == "node007"


@pytest.mark.parametrize(
    "owner_kind",
    [
        "LeaderWorkerSet",
        "PyTorchJob",
        "RayJob",
        "Deployment",
        "DynamoGraphDeployment",
    ],
)
def test_non_job_owner_filters_out_cross_incarnation_pods(mocker, owner_kind):
    pg = _podgroup(owner_kind=owner_kind)
    owner_uid = "uid-job-uid-pg-a"
    pods = [
        _pod(
            "matching-top-owner",
            node="node001",
            top_owner=(owner_kind, owner_uid),
        ),
        _pod(
            "matching-direct-controller",
            node="node002",
            controller=(owner_kind, owner_uid),
        ),
        _pod(
            "child-controller-with-matching-top-owner",
            node="node003",
            controller=("StatefulSet", "uid-child-sts"),
            top_owner=(owner_kind, owner_uid),
        ),
        _pod(
            "child-controller-without-top-owner",
            node="node006",
            controller=("StatefulSet", "uid-child-sts"),
        ),
        _pod(
            "stale-top-owner",
            node="node008",
            top_owner=(owner_kind, "uid-stale-owner"),
        ),
        _pod(
            "stale-direct-controller",
            node="node009",
            controller=(owner_kind, "uid-stale-owner"),
        ),
        _pod(
            "conflicting-top-and-direct-controller",
            node="node010",
            controller=(owner_kind, "uid-stale-owner"),
            top_owner=(owner_kind, owner_uid),
        ),
    ]
    _wire_kubectl(mocker, podgroups=[pg], pods=pods)

    [ctx] = KaiExecutionContextAdapter().discover_by_ids(["team-alpha/pg-a"])

    assert ctx["pod_names"] == [
        "child-controller-with-matching-top-owner",
        "matching-direct-controller",
        "matching-top-owner",
    ]
    assert ctx["nodes"] == ["node001", "node002", "node003"]


@pytest.mark.parametrize(
    "owner_kind, child_kind, rejected_child_kind",
    [
        ("Deployment", "ReplicaSet", "StatefulSet"),
        ("LeaderWorkerSet", "StatefulSet", "ReplicaSet"),
        ("RayJob", "RayCluster", "ReplicaSet"),
        ("DynamoGraphDeployment", "PodClique", "CronJob"),
    ],
)
def test_child_controller_pods_match_uid_named_podgroup_without_top_owner_annotation(
    mocker,
    owner_kind,
    child_kind,
    rejected_child_kind,
):
    pg_name = "pg-pg-a-job-uid-job-uid-pg-a"
    pg = _podgroup(name=pg_name, owner_name="pg-a-job", owner_kind=owner_kind)
    pods = [
        _pod(
            "expected-child-pod",
            podgroup=pg_name,
            node="node001",
            controller=(child_kind, "uid-child-1", "pg-a-job-7f8d9"),
        ),
        _pod(
            "unrelated-child-pod",
            podgroup=pg_name,
            node="node002",
            controller=(rejected_child_kind, "uid-child-2", "pg-a-job-7f8d9"),
        ),
        _pod(
            "unrelated-controller-name-pod",
            podgroup=pg_name,
            node="node003",
            controller=(child_kind, "uid-child-3", "unrelated-deploy-7f8d9"),
        ),
    ]
    _wire_kubectl(mocker, podgroups=[pg], pods=pods)

    [ctx] = KaiExecutionContextAdapter().discover_by_ids([f"team-alpha/{pg_name}"])

    assert ctx["pod_names"] == ["expected-child-pod"]
    assert ctx["nodes"] == ["node001"]


def test_child_controller_pods_match_via_workload_labels_or_ray_cluster_name(mocker):
    pg_name = "pg-pg-a-job-uid-job-uid-pg-a"
    ray_pg = _podgroup(name=pg_name, owner_name="pg-a-job", owner_kind="RayJob")
    ray_owner = _rayjob("pg-a-job", "uid-job-uid-pg-a", ray_cluster_name="custom-ray-cluster")
    ray_pods = [
        _pod(
            "ray-by-cluster-controller",
            podgroup=pg_name,
            node="node001",
            controller=("RayCluster", "uid-rc-1", "custom-ray-cluster"),
        ),
        _pod(
            "ray-by-cluster-label",
            podgroup=pg_name,
            node="node002",
            controller=("RayCluster", "uid-rc-2", "worker-group"),
            labels={"ray.io/cluster": "custom-ray-cluster"},
        ),
        _pod(
            "ray-other-cluster-label",
            podgroup=pg_name,
            node="node003",
            controller=("RayCluster", "uid-rc-3", "pg-a-job-head"),
            labels={"ray.io/cluster": "other-ray-cluster"},
        ),
    ]
    _wire_kubectl(mocker, podgroups=[ray_pg], pods=ray_pods, rayjobs=[ray_owner])

    [ray_ctx] = KaiExecutionContextAdapter().discover_by_ids([f"team-alpha/{pg_name}"])

    assert ray_ctx["pod_names"] == ["ray-by-cluster-controller", "ray-by-cluster-label"]
    assert ray_ctx["nodes"] == ["node001", "node002"]

    dgd_pg = _podgroup(name=pg_name, owner_name="pg-a-job", owner_kind="DynamoGraphDeployment")
    dgd_pods = [
        _pod(
            "dgd-by-label",
            podgroup=pg_name,
            node="node004",
            controller=("PodClique", "uid-pc-1", "decode-clique"),
            labels={"nvidia.com/dynamo-graph-deployment-name": "pg-a-job"},
        ),
        _pod(
            "dgd-other-label",
            podgroup=pg_name,
            node="node005",
            controller=("PodClique", "uid-pc-2", "pg-a-job-decode"),
            labels={"nvidia.com/dynamo-graph-deployment-name": "other-dgd"},
        ),
    ]
    _wire_kubectl(mocker, podgroups=[dgd_pg], pods=dgd_pods)

    [dgd_ctx] = KaiExecutionContextAdapter().discover_by_ids([f"team-alpha/{pg_name}"])

    assert dgd_ctx["pod_names"] == ["dgd-by-label"]
    assert dgd_ctx["nodes"] == ["node004"]


@pytest.mark.parametrize(
    "jobsets, reason",
    [
        ([], "owner JobSet not found"),
        ([_jobset("pg-a-job", "uid-other", completed_at="2026-05-01T13:00:00Z")], "owner JobSet uid mismatch"),
    ],
    ids=["missing", "reused-name"],
)
def test_podgroup_without_a_verified_jobset_is_skipped(mocker, jobsets, reason):
    info = mocker.patch("attribution_blueprint.connectors.execution_contexts.kai.connector.logger.info")
    pg = _podgroup(owner_kind="JobSet")
    _wire_kubectl(mocker, podgroups=[pg], pods=[], jobsets=jobsets)

    assert KaiExecutionContextAdapter().discover_by_ids(["team-alpha/pg-a"]) == []
    assert any(f"{reason}; skipping" in str(c.args[0]) for c in info.call_args_list)


def test_podgroup_without_pods_has_no_nodes(mocker):
    _wire_kubectl(mocker, podgroups=[_podgroup()], pods=[])

    [ctx] = KaiExecutionContextAdapter().discover_by_ids(["team-alpha/pg-a"])

    assert ctx["nodes"] == []
    assert "pod_names" not in ctx


def test_time_range_keeps_only_intersecting_podgroups(mocker):
    inside = _podgroup(name="pg-in", uid="uid-in", created="2026-05-01T12:00:00Z")
    later = _podgroup(name="pg-late", uid="uid-late", created="2026-05-03T12:00:00Z")
    finished_before = _podgroup(name="pg-old", uid="uid-old", created="2026-04-01T12:00:00Z")
    jobs = [
        _job("pg-in-job", "uid-job-uid-in", completed="2026-05-01T13:00:00Z"),
        _job("pg-old-job", "uid-job-uid-old", completed="2026-04-01T13:00:00Z"),
        _job("pg-late-job", "uid-job-uid-late", completed="2026-05-03T13:00:00Z"),
    ]
    _wire_kubectl(mocker, podgroups=[inside, later, finished_before], pods=[], jobs=jobs)

    contexts = KaiExecutionContextAdapter(namespace="team-alpha").discover_by_time_range(START, END)

    assert [c["id"] for c in contexts] == ["uid-in"]


def test_time_range_skips_placement_reads_for_excluded_podgroups(mocker):
    later = _podgroup(created="2026-05-03T12:00:00Z")
    _wire_kubectl(
        mocker,
        podgroups=[later],
        pods=[],
        jobs=[_job("pg-a-job", "uid-job-uid-pg-a", completed="2026-05-03T13:00:00Z")],
    )
    reader = mocker.Mock()
    reader.list_for_resource.side_effect = RuntimeError("must not be called")
    adapter = KaiExecutionContextAdapter(
        namespace="team-alpha",
        placement_records_enabled=True,
        placement_reader=reader,
    )

    assert adapter.discover_by_time_range(START, END) == []
    reader.list_for_resource.assert_not_called()


def test_time_range_nodelist_includes_retained_nodes(mocker):
    _wire_kubectl(mocker, podgroups=[_podgroup()], pods=[], jobs=[_job("pg-a-job", "uid-job-uid-pg-a")])
    reader = mocker.Mock()
    reader.list_for_resource.return_value = [
        PlacementRecord(
            namespace="team-alpha",
            pod_name="deleted-0",
            pod_uid="pod-uid-deleted",
            node_name="node009",
            observed_at="2026-05-01T12:05:00Z",
        )
    ]
    adapter = KaiExecutionContextAdapter(
        namespace="team-alpha",
        placement_records_enabled=True,
        placement_reader=reader,
    )

    contexts = adapter.discover_by_time_range(START, END, nodelist=["node009"])

    assert [context["id"] for context in contexts] == ["uid-pg-a"]


def test_time_range_nodelist_filters_on_member_pod_nodes(mocker):
    a = _podgroup(name="pg-a", uid="uid-a")
    b = _podgroup(name="pg-b", uid="uid-b")
    pods = [
        _pod("a-0", podgroup="pg-a", node="node001", controller=("Job", "uid-job-uid-a")),
        _pod("b-0", podgroup="pg-b", node="node002", controller=("Job", "uid-job-uid-b")),
    ]
    _wire_kubectl(mocker, podgroups=[a, b], pods=pods)
    adapter = KaiExecutionContextAdapter(namespace="team-alpha")

    assert [c["id"] for c in adapter.discover_by_time_range(START, END, nodelist=["node002, node009"])] == ["uid-b"]
    assert len(adapter.discover_by_time_range(START, END, nodelist=[])) == 2


def test_time_range_rejects_naive_datetimes():
    with pytest.raises(ValueError):
        KaiExecutionContextAdapter(namespace="team-alpha").discover_by_time_range(datetime(2026, 5, 1), END)


def test_pods_are_listed_once_per_namespace(mocker):
    pgs = [
        _podgroup(name="pg-a", uid="uid-a", namespace="team-alpha"),
        _podgroup(name="pg-b", uid="uid-b", namespace="team-alpha"),
        _podgroup(name="pg-c", uid="uid-c", namespace="team-beta"),
    ]
    fake = _wire_kubectl(mocker, podgroups=pgs, pods=[])

    KaiExecutionContextAdapter().discover_by_ids(["team-alpha/pg-a", "team-alpha/pg-b", "team-beta/pg-c"])

    pod_lists = [call for call in fake.calls if call["op"] == "list" and call["kind"] == "Pod"]
    assert len(pod_lists) == 2
    assert {call["namespace"] for call in pod_lists} == {"team-alpha", "team-beta"}


def test_podgroups_are_requested_by_kind_and_group(mocker):
    fake = _wire_kubectl(mocker, podgroups=[], pods=[])

    KaiExecutionContextAdapter(namespace="team-alpha").discover_by_time_range(START, END)

    assert fake.calls[0]["kind"] == "PodGroup"
    assert fake.calls[0]["group"] == "scheduling.run.ai"


def test_time_range_uses_configured_namespace(mocker):
    fake = _wire_kubectl(mocker, podgroups=[], pods=[])
    KaiExecutionContextAdapter(namespace="team-alpha").discover_by_time_range(START, END)
    assert fake.calls[0]["namespace"] == "team-alpha"

    with pytest.raises(ValueError, match="requires eca.kai.namespace"):
        KaiExecutionContextAdapter().discover_by_time_range(START, END)


def test_bare_id_needs_a_namespace():
    with pytest.raises(ValueError, match="missing a namespace"):
        KaiExecutionContextAdapter().discover_by_ids(["pg-a"])


def test_bare_id_uses_configured_namespace(mocker):
    _wire_kubectl(mocker, podgroups=[_podgroup()], pods=[])

    [ctx] = KaiExecutionContextAdapter(namespace="team-alpha").discover_by_ids(["pg-a"])

    assert ctx["id"] == "uid-pg-a"


def test_kubernetes_client_carries_kubeconfig_context_and_timeout(mocker):
    client_cls = mocker.patch(
        "attribution_blueprint.connectors.execution_contexts.kai.connector.KubernetesClient",
        return_value=_FakeKubernetesClient(podgroups=[_podgroup()], pods=[]),
    )

    KaiExecutionContextAdapter(
        kubeconfig="/tmp/kc",
        context="kind-kai",
        timeout_seconds=42,
    ).discover_by_ids(["team-alpha/pg-a"])

    client_cls.assert_called_once_with(
        kubeconfig="/tmp/kc",
        context="kind-kai",
        timeout_seconds=42,
    )


def test_failed_podgroup_list_fails_the_pass(mocker):
    fake = _wire_kubectl(mocker, podgroups=[], pods=[])
    fake.failures["PodGroup"] = KubernetesClientError("connection timed out")

    with pytest.raises(KubernetesClientError):
        KaiExecutionContextAdapter(namespace="team-alpha").discover_by_time_range(START, END)


def test_time_range_bounds_retained_history_query(mocker):
    _wire_kubectl(mocker, podgroups=[], pods=[])
    history_reader = mocker.Mock()
    history_reader.find_histories.return_value = []
    adapter = KaiExecutionContextAdapter(
        namespace="team-alpha",
        history_reader=history_reader,
    )

    assert adapter.discover_by_time_range(START, END) == []

    history_reader.find_histories.assert_called_once_with(
        "team-alpha",
        "PodGroup",
        start=START,
        end=END,
    )


def test_started_live_and_retained_resources_share_canonical_attempt(mocker):
    started = "2026-05-01T12:00:00Z"
    podgroup = _podgroup()
    podgroup["metadata"]["annotations"]["kai.scheduler/last-start-timestamp"] = started
    live_owner = _job("pg-a-job", "uid-job-uid-pg-a")
    live_pod = _pod(
        "live-pod",
        node="node-b",
        controller=("Job", "uid-job-uid-pg-a"),
    )
    live_pod["metadata"]["uid"] = "live-pod-uid"
    live_pod["status"]["startTime"] = "2026-05-01T12:02:00Z"
    _wire_kubectl(
        mocker,
        podgroups=[podgroup],
        pods=[live_pod],
        jobs=[live_owner],
    )

    retained_owner = _job(
        "pg-a-job",
        "uid-job-uid-pg-a",
        failed_at="2026-05-01T13:00:00Z",
    )
    retained_pod = _pod(
        "retained-pod",
        node="node-a",
        controller=("Job", "uid-job-uid-pg-a"),
    )
    retained_pod["metadata"]["uid"] = "retained-pod-uid"
    retained_pod["status"]["startTime"] = "2026-05-01T12:01:00Z"
    history_reader = mocker.Mock()
    history_reader.find_histories.return_value = [
        {
            "snapshots": snapshots_from_live_resources(
                podgroup,
                [retained_pod],
                [retained_owner],
                retained_owner,
                now=datetime(2026, 5, 1, 13, tzinfo=timezone.utc),
            ),
            "coverage": {},
        }
    ]
    adapter = KaiExecutionContextAdapter(
        history_reader=history_reader,
    )

    contexts = adapter.discover_by_ids(["team-alpha/pg-a"])

    assert len(contexts) == 1
    [context] = contexts
    assert context["id"] == context["attempt_id"] == attempt_id_for("uid-pg-a", started, "0")
    assert context["state"] == "FAILED"
    assert context["nodes"] == ["node-a", "node-b"]


def test_live_restart_evidence_corrects_provisional_retained_identity(
    mocker,
):
    started = "2026-05-01T12:00:00Z"
    podgroup = _podgroup(
        owner_kind="JobSet",
        status={"lastStartTimestamp": started},
    )
    jobset = _jobset("pg-a-job", "uid-job-uid-pg-a")
    child = _job(
        "worker-0",
        "uid-worker-0",
        jobset=("pg-a-job", "uid-job-uid-pg-a"),
    )
    child["metadata"]["labels"]["jobset.sigs.k8s.io/restart-attempt"] = "1"
    child["status"]["startTime"] = started
    live_pod = _pod(
        "worker-0-pod",
        node="node-b",
        controller=("Job", "uid-worker-0"),
    )
    live_pod["metadata"]["uid"] = "live-pod-uid"
    live_pod["metadata"]["labels"] = {"jobset.sigs.k8s.io/restart-attempt": "1"}
    live_pod["status"]["startTime"] = "2026-05-01T12:01:00Z"
    _wire_kubectl(
        mocker,
        podgroups=[podgroup],
        pods=[live_pod],
        jobs=[child],
        jobsets=[jobset],
    )
    history_reader = mocker.Mock()
    history_reader.find_histories.return_value = [
        {
            "snapshots": [
                {
                    "kind": "PodGroup",
                    "metadata": {
                        "namespace": "team-alpha",
                        "name": "pg-a",
                        "uid": "uid-pg-a",
                    },
                    "selectedMetadata": {"annotations": podgroup["metadata"]["annotations"]},
                    "observedAt": started,
                    "status": {"lastStartTimestamp": started},
                }
            ],
            "coverage": {},
        }
    ]
    adapter = KaiExecutionContextAdapter(
        history_reader=history_reader,
    )

    contexts = adapter.discover_by_ids(["team-alpha/pg-a"])

    assert len(contexts) == 1
    [context] = contexts
    assert context["attempt_id"] == attempt_id_for(
        "uid-pg-a",
        started,
        "1",
    )
    assert context["nodes"] == ["node-b"]


def _fail_on(mocker, resource, error, *, status=None):
    fake = _wire_kubectl(mocker, podgroups=[_podgroup()], pods=[], jobs=[])
    fake.failures[resource] = KubernetesClientError(error, status=status)


def test_denied_pod_list_fails_the_pass(mocker):
    _fail_on(mocker, "Pod", "Kubernetes API query failed with status 403: Forbidden", status=403)

    with pytest.raises(KubernetesClientError, match="Forbidden"):
        KaiExecutionContextAdapter(namespace="team-alpha").discover_by_time_range(START, END)


@pytest.mark.parametrize(
    "denied_kind",
    [
        "Deployment",
        "LeaderWorkerSet",
        "PyTorchJob",
        "RayJob",
        "DynamoGraphDeployment",
    ],
)
def test_forbidden_owner_lookup_logs_warning_and_preserves_readable_jobs_and_jobsets(
    mocker,
    warnings,
    denied_kind,
):
    info = mocker.patch("attribution_blueprint.connectors.execution_contexts.kai.connector.logger.info")
    pg_denied = _podgroup(name="pg-denied", uid="uid-pg-denied", owner_kind=denied_kind)
    pg_job = _podgroup(name="pg-job", uid="uid-pg-job", owner_kind="Job")
    pg_jobset = _podgroup(name="pg-jobset", uid="uid-pg-jobset", owner_kind="JobSet")
    child_job = _job("js-worker-0", "uid-js-worker-0", jobset=("pg-jobset-job", "uid-job-uid-pg-jobset"))
    pods = [
        _pod("job-pod-0", podgroup="pg-job", node="node001", controller=("Job", "uid-job-uid-pg-job")),
        _pod("jobset-pod-0", podgroup="pg-jobset", node="node002", controller=("Job", "uid-js-worker-0")),
    ]
    fake = _wire_kubectl(
        mocker,
        podgroups=[pg_denied, pg_job, pg_jobset],
        pods=pods,
        jobs=[_job("pg-job-job", "uid-job-uid-pg-job"), child_job],
        jobsets=[_jobset("pg-jobset-job", "uid-job-uid-pg-jobset")],
    )
    fake.failures[denied_kind] = KubernetesClientError(
        "Kubernetes API query failed with status 403: Forbidden",
        status=403,
    )

    adapter = KaiExecutionContextAdapter(namespace="team-alpha")
    range_contexts = adapter.discover_by_time_range(START, END)
    id_contexts = adapter.discover_by_ids(["team-alpha/pg-denied", "team-alpha/pg-job", "team-alpha/pg-jobset"])

    assert [(ctx["id"], ctx["nodes"]) for ctx in range_contexts] == [
        ("uid-pg-job", ["node001"]),
        ("uid-pg-jobset", ["node002"]),
    ]
    assert [ctx["id"] for ctx in id_contexts] == ["uid-pg-job", "uid-pg-jobset"]
    assert f"podgroup team-alpha/pg-denied: owner {denied_kind} 'pg-denied-job' lookup forbidden; skipping" in _logged(
        warnings
    )
    assert all("pg-denied" not in str(call.args[0]) for call in info.call_args_list)


@pytest.mark.parametrize(
    "denied_podgroup, surviving_podgroup, op_failure, expected_id, expected_warning",
    [
        (
            _podgroup(name="pg-job", uid="uid-pg-job", owner_kind="Job"),
            _podgroup(name="pg-pt", uid="uid-pg-pt", owner_kind="PyTorchJob"),
            ("get_one", "Job"),
            "uid-pg-pt",
            "podgroup team-alpha/pg-job: owner Job 'pg-job-job' lookup forbidden; skipping",
        ),
        (
            _podgroup(name="pg-jobset", uid="uid-pg-jobset", owner_kind="JobSet"),
            _podgroup(name="pg-job", uid="uid-pg-job", owner_kind="Job"),
            ("get_one", "JobSet"),
            "uid-pg-job",
            "podgroup team-alpha/pg-jobset: owner JobSet 'pg-jobset-job' lookup forbidden; skipping",
        ),
        (
            _podgroup(name="pg-jobset", uid="uid-pg-jobset", owner_kind="JobSet"),
            _podgroup(name="pg-job", uid="uid-pg-job", owner_kind="Job"),
            ("list", "Job"),
            "uid-pg-job",
            "podgroup team-alpha/pg-jobset: owner JobSet 'pg-jobset-job' lookup forbidden; skipping",
        ),
    ],
    ids=["denied-job-get", "denied-jobset-get", "denied-jobset-child-job-list"],
)
def test_forbidden_job_or_jobset_lookup_skips_only_that_podgroup_and_marks_discovery_incomplete(
    mocker,
    warnings,
    denied_podgroup,
    surviving_podgroup,
    op_failure,
    expected_id,
    expected_warning,
):
    fake = _wire_kubectl(mocker, podgroups=[denied_podgroup, surviving_podgroup], pods=[])
    fake.op_failures[op_failure] = KubernetesClientError(
        "Kubernetes API query failed with status 403: Forbidden",
        status=403,
    )

    adapter = KaiExecutionContextAdapter(namespace="team-alpha")
    contexts = adapter.discover_by_time_range(START, END)

    assert [ctx["id"] for ctx in contexts] == [expected_id]
    assert expected_warning in _logged(warnings)
    assert adapter.discovery_incomplete is True


@pytest.mark.parametrize(
    "owner_kind, op, failed_kind, status, message",
    [
        ("Deployment", "get_one", "Deployment", 401, "Kubernetes API query failed with status 401: Unauthorized"),
        (
            "Deployment",
            "get_one",
            "Deployment",
            500,
            "Kubernetes API query failed with status 500: Internal Server Error",
        ),
        ("RayJob", "get_one", "RayJob", 503, "Kubernetes API query failed with status 503: Service Unavailable"),
        ("Job", "get_one", "Job", 401, "Kubernetes API query failed with status 401: Unauthorized"),
        ("Job", "get_one", "Job", 500, "Kubernetes API query failed with status 500: Internal Server Error"),
        ("JobSet", "get_one", "JobSet", 500, "Kubernetes API query failed with status 500: Internal Server Error"),
        ("JobSet", "list", "Job", 401, "Kubernetes API query failed with status 401: Unauthorized"),
        ("JobSet", "list", "Job", 500, "Kubernetes API query failed with status 500: Internal Server Error"),
        ("Job", "get_one", "Job", None, "Kubernetes API query failed: TimeoutError: connection timed out"),
    ],
    ids=[
        "deployment-401",
        "deployment-500",
        "rayjob-503",
        "job-401",
        "job-500",
        "jobset-500",
        "jobset-child-list-401",
        "jobset-child-list-500",
        "job-timeout",
    ],
)
def test_non_forbidden_owner_lookup_errors_still_fail_the_pass(
    mocker,
    owner_kind,
    op,
    failed_kind,
    status,
    message,
):
    pg_failing = _podgroup(name="pg-failing", uid="uid-pg-failing", owner_kind=owner_kind)
    pg_readable = _podgroup(name="pg-readable", uid="uid-pg-readable", owner_kind="PyTorchJob")
    fake = _wire_kubectl(mocker, podgroups=[pg_failing, pg_readable], pods=[])
    fake.op_failures[(op, failed_kind)] = KubernetesClientError(message, status=status)

    with pytest.raises(KubernetesClientError):
        KaiExecutionContextAdapter(namespace="team-alpha").discover_by_time_range(START, END)


def test_out_of_namespace_id_rejected_before_kubernetes_read_when_placement_records_enabled(mocker):
    fake = _wire_kubectl(mocker, podgroups=[_podgroup()], pods=[])
    adapter = KaiExecutionContextAdapter(
        namespace="team-alpha",
        placement_records_enabled=True,
        placement_reader=mocker.Mock(),
    )

    with pytest.raises(ValueError, match="outside configured namespace"):
        adapter.discover_by_ids(["team-beta/pg-a"])

    assert fake.calls == []


def test_daemon_placements_restore_deleted_pod_and_node_failure(mocker):
    _wire_kubectl(mocker, podgroups=[_podgroup()], pods=[], jobs=[_job("pg-a-job", "uid-job-uid-pg-a")])
    reader = mocker.Mock()
    reader.list_for_resource.return_value = [
        PlacementRecord(
            namespace="team-alpha",
            pod_name="deleted-0",
            pod_uid="pod-uid-deleted",
            node_name="node009",
            observed_at="2026-05-01T12:05:00Z",
            node_failure_reason="NodeLost",
        )
    ]
    adapter = KaiExecutionContextAdapter(
        placement_records_enabled=True,
        placement_reader=reader,
    )

    [ctx] = adapter.discover_by_ids(["team-alpha/pg-a"])

    reader.list_for_resource.assert_called_once_with("team-alpha", "uid-pg-a")
    assert ctx["state"] == "NODE_FAIL"
    assert ctx["failed_node"] == "node009"
    assert ctx["nodes"] == ["node009"]
    assert ctx["pod_names"] == ["deleted-0"]
    assert ctx["pod_nodes"] == {"deleted-0": "node009"}
    assert ctx["pod_placements"] == [
        {
            "pod_uid": "pod-uid-deleted",
            "pod_name": "deleted-0",
            "node_name": "node009",
            "source": "kubernetes_daemon",
        }
    ]


def test_retained_placement_does_not_overwrite_live_pod_name_mapping(mocker):
    pod = _pod(
        "trainer-0",
        node="node-live",
        controller=("Job", "uid-job-uid-pg-a"),
    )
    _wire_kubectl(mocker, podgroups=[_podgroup()], pods=[pod])
    reader = mocker.Mock()
    reader.list_for_resource.return_value = [
        PlacementRecord(
            namespace="team-alpha",
            pod_name="trainer-0",
            pod_uid="pod-uid-deleted",
            node_name="node-old",
            observed_at="2026-05-01T12:05:00Z",
        )
    ]
    adapter = KaiExecutionContextAdapter(
        placement_records_enabled=True,
        placement_reader=reader,
    )

    [ctx] = adapter.discover_by_ids(["team-alpha/pg-a"])

    assert ctx["pod_nodes"] == {"trainer-0": "node-live"}
    assert {placement["pod_uid"] for placement in ctx["pod_placements"]} == {
        "pod-uid-deleted",
    }


def test_denied_podgroup_lookup_fails_instead_of_skipping(mocker):
    fake = _wire_kubectl(mocker, podgroups=[], pods=[])
    fake.failures["PodGroup"] = KubernetesClientError(
        "Kubernetes API query failed with status 403: Forbidden",
        status=403,
    )

    with pytest.raises(KubernetesClientError):
        KaiExecutionContextAdapter().discover_by_ids(["team-alpha/pg-a"])


def test_discover_without_selector_is_empty():
    assert KaiExecutionContextAdapter().discover() == []


def test_registered_as_eca_component():
    component = mca_registry.get_component("eca", "kai")

    assert component.name == "kai"
    assert {"ids", "kubeconfig", "context", "namespace", "timeout_seconds"} <= set(component.schema)
    assert "kubectl_path" not in component.schema


def test_builder_defaults_and_validation():
    component = mca_registry.get_component("eca", "kai")

    adapter = component.build({"timeout_seconds": None, "namespace": "team-alpha"}, ctx={"framework": "eca"})
    assert isinstance(adapter, KaiExecutionContextAdapter)
    assert adapter.timeout_seconds == 60
    assert adapter.namespace == "team-alpha"

    with pytest.raises(MCAError, match="positive"):
        component.build({"timeout_seconds": 0}, ctx={"framework": "eca"})

    with pytest.raises(MCAError, match="requires eca.kai.kubernetes_daemon"):
        component.build(
            {"namespace": "team-alpha", "placement_records_enabled": True},
            ctx={"framework": "eca"},
        )

    with pytest.raises(MCAError, match="requires eca.kai.namespace"):
        component.build(
            {
                "placement_records_enabled": True,
                "kubernetes_daemon": {"endpoint": "http://daemon:8080"},
            },
            ctx={"framework": "eca"},
        )


def test_builder_coerces_cli_and_environment_boolean_strings():
    component = mca_registry.get_component("eca", "kai")

    disabled = component.build(
        {"placement_records_enabled": "false"},
        ctx={"framework": "eca"},
    )
    enabled = component.build(
        {
            "namespace": "team-alpha",
            "placement_records_enabled": "true",
            "kubernetes_daemon": {"endpoint": "http://daemon:8080"},
        },
        ctx={"framework": "eca"},
    )

    assert disabled.placement_records_enabled is False
    assert enabled.placement_records_enabled is True
    with pytest.raises(MCAError, match="must be a bool"):
        component.build(
            {"placement_records_enabled": "sometimes"},
            ctx={"framework": "eca"},
        )


@pytest.mark.parametrize("subgroups, expected", [([], "owned"), ([{"name": "workers"}], "hierarchical")])
def test_live_podgroup_shape_is_preserved(mocker, subgroups, expected):
    podgroup = _podgroup()
    podgroup["spec"]["subGroups"] = subgroups
    _wire_kubectl(
        mocker,
        podgroups=[podgroup],
        pods=[],
        jobs=[_job("pg-a-job", "uid-job-uid-pg-a")],
    )
    [context] = KaiExecutionContextAdapter().discover_by_ids(["team-alpha/pg-a"])
    assert context["podgroup_shape"] == expected


def test_scheduled_non_job_owner_podgroup_emits_live_context(mocker):
    pg = _podgroup(
        owner_kind="PyTorchJob",
        status={"lastStartTimestamp": "2026-05-01T12:00:05Z"},
    )
    owner = _pytorchjob(
        "pg-a-job",
        "uid-job-uid-pg-a",
        completed="2026-05-01T13:00:00Z",
    )
    pods = [_pod("worker-0", node="node001", controller=("PyTorchJob", "uid-job-uid-pg-a"))]
    _wire_kubectl(mocker, podgroups=[pg], pods=pods, pytorchjobs=[owner])

    [ctx] = KaiExecutionContextAdapter().discover_by_ids(["team-alpha/pg-a"])

    assert ctx["id"] == "uid-pg-a"
    assert ctx["owner_kind"] == "PyTorchJob"
    assert ctx["state"] == "COMPLETED"
    assert ctx["owner_state"] == "Succeeded"
    assert ctx["nodes"] == ["node001"]
    assert ctx["end_time"] == datetime(2026, 5, 1, 13, 0, tzinfo=timezone.utc)


@pytest.mark.parametrize("by_ids", [False, True])
def test_falling_back_to_retained_history_marks_discovery_incomplete_and_logs_the_cause(mocker, by_ids):
    from loguru import logger

    fake = _wire_kubectl(mocker, podgroups=[], pods=[])
    fake.failures["PodGroup"] = KubernetesClientError("connection timed out")
    history_reader = mocker.Mock()
    history_reader.find_histories.return_value = [{"snapshots": [], "coverage": {}}]
    adapter = KaiExecutionContextAdapter(namespace="team-alpha", history_reader=history_reader)

    logged: list[str] = []
    sink = logger.add(lambda message: logged.append(str(message)), level="WARNING")
    try:
        if by_ids:
            adapter.discover_by_ids(["team-alpha/pg-a"])
        else:
            adapter.discover_by_time_range(START, END)
    finally:
        logger.remove(sink)

    assert adapter.discovery_incomplete is True
    assert any("connection timed out; using retained history" in line for line in logged)


@pytest.mark.parametrize(
    "selection",
    [
        ["--connector", "eca", "kai", "ids", "pg-a"],
        ["--connector", "eca", "kai", "start_time", "2026-04-01T00:00:00Z"]
        + ["--connector", "eca", "kai", "end_time", "2026-04-02T00:00:00Z"],
    ],
    ids=["by-ids", "time-range-ending-before-the-podgroup"],
)
def test_a_forbidden_owner_lookup_fails_the_run_as_incomplete_discovery(mocker, monkeypatch, tmp_path, selection):
    mocker.patch.dict("os.environ", clear=True)
    monkeypatch.chdir(tmp_path)
    error = mocker.patch("attribution_blueprint.cli.logger.error")
    fake = _wire_kubectl(mocker, podgroups=[_podgroup()], pods=[])
    fake.failures["Job"] = KubernetesClientError("Kubernetes API query failed with status 403: Forbidden", status=403)

    assert cli.main(["--connector", "eca", "kai", "namespace", "team-alpha", *selection]) == 1
    error.assert_called_once_with("attribution run incomplete: execution-context discovery did not complete cleanly")


def _report_kai_pass_with_a_forbidden_owner(mocker, tmp_path, config: str) -> Path:
    """Run the CLI, reporting on, on the ID of the only PodGroup, whose owner lookup is forbidden.

    The pass's configuration file is ``<config>.toml``. Returns the reporting log.
    """
    mocker.patch.dict("os.environ", clear=True)
    _fail_on(mocker, "Job", "Kubernetes API query failed with status 403: Forbidden", status=403)
    log = tmp_path / "records.jsonl"
    path = tmp_path / f"{config}.toml"
    path.write_text(
        f'{_reporting_section(log)}\n[eca]\ncomponent = "kai"\n[eca.kai]\nnamespace = "team-alpha"\nids = "pg-a"\n'
    )
    cli.main(["--config", str(path)])
    return log


def test_a_forbidden_owner_lookup_is_reported_as_incomplete_discovery_in_the_pass_record(mocker, tmp_path):
    log = _report_kai_pass_with_a_forbidden_owner(mocker, tmp_path, "kai-pass-record")

    assert _pass_end(log) == {
        "status": "failed",
        "stage": "discover",
        "reason": {"code": "discovery_incomplete"},
        "counts": {"started": 0, "attributed": 0, "succeeded": 0, "failed": 0, "conflicted": 0},
        "unavailable": ["discovered"],
    }


def test_a_forbidden_owner_lookup_is_reported_as_incomplete_discovery_in_the_pass_metrics(
    mocker, tmp_path, metric_points
):
    config = "kai-owner-forbidden"
    _report_kai_pass_with_a_forbidden_owner(mocker, tmp_path, config)

    ended = {"status": "failed", "reason": "discovery_incomplete", "stage": "discover"}
    assert [point.value for point in metric_points("attribution.passes", config=config, **ended)] == [1]
    assert metric_points("attribution.contexts.discovered", config=config) == []
    assert metric_points("attribution.contexts.remaining", config=config) == []


def test_a_complete_discovery_clears_the_incomplete_flag(mocker):
    _wire_kubectl(mocker, podgroups=[_podgroup()], pods=[])
    adapter = KaiExecutionContextAdapter(namespace="team-alpha")
    adapter.discovery_incomplete = True

    adapter.discover_by_time_range(START, END)

    assert adapter.discovery_incomplete is False


def test_deleted_podgroup_found_in_retained_history_is_a_complete_discovery(mocker):
    started = "2026-05-01T12:00:00Z"
    podgroup = _podgroup()
    podgroup["metadata"]["annotations"]["kai.scheduler/last-start-timestamp"] = started
    owner = _job("pg-a-job", "uid-job-uid-pg-a", failed_at="2026-05-01T13:00:00Z")
    pod = _pod("retained-pod", node="node-a", controller=("Job", "uid-job-uid-pg-a"))
    pod["status"]["startTime"] = "2026-05-01T12:01:00Z"
    # The PodGroup is gone from the live API, so its lookup returns 404.
    _wire_kubectl(mocker, podgroups=[], pods=[])
    history_reader = mocker.Mock()
    history_reader.find_histories.return_value = [
        {
            "snapshots": snapshots_from_live_resources(
                podgroup, [pod], [owner], owner, now=datetime(2026, 5, 1, 13, tzinfo=timezone.utc)
            ),
            "coverage": {},
        }
    ]
    adapter = KaiExecutionContextAdapter(namespace="team-alpha", history_reader=history_reader)

    contexts = adapter.discover_by_ids(["team-alpha/pg-a"])

    assert [context["state"] for context in contexts] == ["FAILED"]
    assert adapter.discovery_incomplete is False


@pytest.mark.parametrize("status", [None, 404, 410, 500, 503])
def test_failed_podgroup_lookup_with_retained_history_stays_incomplete(mocker, status):
    fake = _wire_kubectl(mocker, podgroups=[], pods=[])
    fake.failures["PodGroup"] = KubernetesClientError("PodGroup lookup failed", status=status)
    history_reader = mocker.Mock()
    history_reader.find_histories.return_value = [{"snapshots": [], "coverage": {}}]
    adapter = KaiExecutionContextAdapter(namespace="team-alpha", history_reader=history_reader)

    adapter.discover_by_ids(["team-alpha/pg-a"])

    assert adapter.discovery_incomplete is True


def test_unknown_podgroup_without_retained_history_is_skipped(mocker):
    _wire_kubectl(mocker, podgroups=[], pods=[])
    history_reader = mocker.Mock()
    history_reader.find_histories.return_value = []
    adapter = KaiExecutionContextAdapter(namespace="team-alpha", history_reader=history_reader)

    assert adapter.discover_by_ids(["team-alpha/no-such-podgroup"]) == []
    assert adapter.discovery_incomplete is False


@pytest.mark.parametrize(
    "failing_lookup, expected_warning",
    [
        (
            ("PodGroup", "pg-a"),
            "live PodGroup lookup failed for team-alpha/pg-a: "
            "Kubernetes API query failed with status 404: Not Found; skipping it",
        ),
        (
            ("Job", "pg-a-job"),
            "owner Job 'pg-a-job' lookup in team-alpha failed: "
            "Kubernetes API query failed with status 404: Not Found; skipping its PodGroup",
        ),
    ],
    ids=["podgroup-lookup", "owner-lookup"],
)
def test_a_lookup_path_the_server_does_not_serve_skips_only_that_podgroup_marks_discovery_incomplete_and_warns(
    mocker, warnings, failing_lookup, expected_warning
):
    fake = _wire_kubectl(mocker, podgroups=[_podgroup(), _podgroup(name="pg-b", uid="uid-pg-b")], pods=[])
    fake.name_failures[failing_lookup] = KubernetesClientError(
        "Kubernetes API query failed with status 404: Not Found", status=404
    )
    adapter = KaiExecutionContextAdapter(namespace="team-alpha")

    contexts = adapter.discover_by_ids(["team-alpha/pg-a", "team-alpha/pg-b"])

    assert [ctx["id"] for ctx in contexts] == ["uid-pg-b"]
    assert adapter.discovery_incomplete is True
    assert expected_warning in _logged(warnings)


def test_an_owner_the_api_reports_not_found_leaves_discovery_complete(mocker):
    _wire_kubectl(mocker, podgroups=[_podgroup()], pods=[], jobs=[])
    adapter = KaiExecutionContextAdapter(namespace="team-alpha")

    adapter.discover_by_ids(["team-alpha/pg-a"])

    assert adapter.discovery_incomplete is False


@pytest.mark.parametrize("kind", ["PodGroup", "Job"], ids=["podgroup-lookup", "owner-lookup"])
def test_a_lookup_path_the_server_does_not_serve_fails_the_run_as_incomplete_discovery(
    mocker, monkeypatch, tmp_path, kind
):
    mocker.patch.dict("os.environ", clear=True)
    monkeypatch.chdir(tmp_path)
    error = mocker.patch("attribution_blueprint.cli.logger.error")
    fake = _wire_kubectl(mocker, podgroups=[_podgroup()], pods=[])
    fake.failures[kind] = KubernetesClientError("Kubernetes API query failed with status 404: Not Found", status=404)

    assert cli.main(["--connector", "eca", "kai", "ids", "team-alpha/pg-a"]) == 1
    error.assert_called_once_with("attribution run incomplete: execution-context discovery did not complete cleanly")
