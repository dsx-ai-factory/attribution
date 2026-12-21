# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Resolve SkyPilot task placement from retained Kubernetes metrics."""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from attribution_blueprint.connectors.execution_contexts.skypilot.client import SkyPilotError
from attribution_blueprint.connectors.metrics.promql.client import PrometheusClient, promql_string, re2_escape
from attribution_blueprint.kubernetes.daemon.models import PodPlacement

from .source import DiscoveredAttempt, PodObservation

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_MILLISECOND = timedelta(milliseconds=1)


class SkyPilotPod(PodPlacement):
    """A sampled pod with its GPU request summed across observed containers."""

    gpus: int | None


@dataclass(frozen=True)
class AttemptPlacement:
    """Keep the observed pods tied to their execution and telemetry scope."""

    execution_id: str
    cluster: str
    namespace: str
    pods: tuple[SkyPilotPod, ...]


def _window(start: datetime, end: datetime) -> str | None:
    """Convert [start, end) to Prometheus's left-open, right-closed millisecond range."""
    # A scrape on a recovery boundary must belong to at most one attempt.
    before = (start - _EPOCH - timedelta.resolution) // _MILLISECOND
    last = (end - _EPOCH - timedelta.resolution) // _MILLISECOND
    if last <= before:
        return None
    return f"[{last - before}ms] @ {last / 1000:.3f}"


class SkyPilotPlacementResolver:
    """Resolve a closed attempt using scoped queue observations and Kubernetes metrics.

    Exact service names take precedence. For clusters exporting SkyPilot
    metadata, a cluster label observed during the run or historical job and
    task annotations can establish membership without service names.
    Use a namespace unique to the control plane for historical job IDs.
    """

    def __init__(self, *, client: PrometheusClient, region: str, cluster: str, namespace: str) -> None:
        """Bind one SkyPilot region to its Kubernetes telemetry scope."""
        if not all(value.strip() for value in (region, cluster, namespace)):
            raise SkyPilotError("SkyPilot region, telemetry cluster and namespace are required")
        self.client = client
        self.region = region
        self.cluster = cluster
        self.namespace = namespace

    def resolve(
        self, run: DiscoveredAttempt, *, observations: Iterable[PodObservation] = ()
    ) -> AttemptPlacement | None:
        """Return None on missing or ambiguous placement. Query errors propagate for retry."""
        if run.region != self.region:
            raise SkyPilotError("SkyPilot attempt is outside the placement resolver's region")
        window = _window(run.attempt.start, run.attempt.end)
        if window is None:
            return None
        timestamp = int(run.attempt.end.timestamp())
        scope = f"cluster={promql_string(self.cluster)},namespace={promql_string(self.namespace)}"
        snapshots = [item.placement for item in observations if item.belongs_to(run)]
        maps = {item.services for item in snapshots if item.services}
        clusters = {item.cluster_name for item in snapshots if item.cluster_name}
        if len(maps) > 1 or len(clusters) > 1:
            return None
        names: set[str] = set()
        members: dict[str, str] = {}
        if maps:
            for pod, host in maps.pop():
                if not host.startswith(f"{pod}.{self.namespace}.svc."):
                    return None
                names.add(pod)
            selector = _matcher("pod", names)
        else:
            members = self._members(run, next(iter(clusters), None), scope, window, timestamp)
            if not members:
                return None
            names = set(members.values())
            selector = _matcher("uid", members)

        pods = self._pods(f"{scope},{selector}", window, timestamp, names, members)
        if not pods:
            return None
        self._add_gpu_requests(pods, scope, window, timestamp)
        return AttemptPlacement(
            run.execution_id, self.cluster, self.namespace, tuple(pods[uid] for uid in sorted(pods))
        )

    def _pods(
        self, selector: str, window: str, timestamp: int, names: set[str], members: dict[str, str]
    ) -> dict[str, SkyPilotPod]:
        """Require one UID and one node for each expected name inside the attempt."""
        rows = self.client.query(
            name="skypilot_pod_info",
            query=f'last_over_time(kube_pod_info{{{selector},node!=""}}{window})',
            timestamp=timestamp,
            raise_on_status=True,
        )
        pods: dict[str, SkyPilotPod] = {}
        for row in rows:
            labels = row.get("metric") or {}
            uid, name, node = labels.get("uid"), labels.get("pod"), labels.get("node")
            if not self._in_scope(labels) or name not in names or (members and members.get(uid) != name):
                continue
            if not all(isinstance(s, str) and s.strip() for s in (uid, node)):
                return {}
            pod = SkyPilotPod(pod_uid=uid, pod_name=name, node_name=node, source="prometheus", gpus=None)
            if pods.setdefault(uid, pod) != pod:
                return {}
        if len(pods) != len(names) or {pod["pod_name"] for pod in pods.values()} != names:
            return {}
        return pods

    def _in_scope(self, labels: dict) -> bool:
        return labels.get("cluster") == self.cluster and labels.get("namespace") == self.namespace

    def _members(
        self, run: DiscoveredAttempt, cluster_name: str | None, scope: str, window: str, timestamp: int
    ) -> dict[str, str]:
        """Identify pod UIDs without parsing a job ID out of a pod name."""
        selectors = []
        if cluster_name:
            selectors.append(("kube_pod_labels", {"label_skypilot_cluster_name": cluster_name}))
        # SkyPilot can lose the cluster handle on teardown. The controller
        # writes the task name to the managed-job-name annotation.
        if run.task_name:
            selectors.append(
                (
                    "kube_pod_annotations",
                    {
                        "annotation_skypilot_managed_job_id": str(run.job_id),
                        "annotation_skypilot_managed_job_name": run.task_name,
                    },
                )
            )
        for metric, identity in selectors:
            matchers = ",".join(f"{key}={promql_string(value)}" for key, value in identity.items())
            rows = self.client.query(
                name=f"skypilot_{metric}",
                query=f"last_over_time({metric}{{{scope},{matchers}}}{window})",
                timestamp=timestamp,
                raise_on_status=True,
            )
            members: dict[str, str] = {}
            for row in rows:
                labels = row.get("metric") or {}
                if not self._in_scope(labels) or not identity.items() <= labels.items():
                    continue
                uid, pod = labels.get("uid"), labels.get("pod")
                if not all(isinstance(s, str) and s.strip() for s in (uid, pod)):
                    return {}
                if members.setdefault(uid, pod) != pod:
                    return {}
            if members:
                # Two UIDs for one replica name cannot be represented unambiguously.
                return members if len(set(members.values())) == len(members) else {}
        return {}

    def _add_gpu_requests(self, pods: dict[str, SkyPilotPod], scope: str, window: str, timestamp: int) -> None:
        """Sum stable requests once per container. A missing request stays unknown."""
        selector = f'{scope},{_matcher("uid", pods)},resource="nvidia_com_gpu",node!=""'
        samples = f"kube_pod_container_resource_requests{{{selector}}}{window}"
        group = "by (cluster,namespace,uid,pod,node,container)"
        # Keep both extrema so a changing request or disagreement between
        # exporters invalidates the whole pod, even with other containers.
        rows = self.client.query(
            name="skypilot_pod_gpu_requests",
            query=(
                f"max {group} (max_over_time({samples})) or "
                f'label_replace(min {group} (min_over_time({samples})), "bound", "min", "uid", ".+")'
            ),
            timestamp=timestamp,
            raise_on_status=True,
        )
        requests: dict[str, dict[str, int]] = {}
        conflicting: set[str] = set()
        for row in rows:
            labels = row.get("metric") or {}
            uid = labels.get("uid")
            if not self._in_scope(labels) or uid not in pods:
                continue
            pod = pods[uid]
            if labels.get("pod") != pod["pod_name"] or labels.get("node") != pod["node_name"]:
                continue
            container = labels.get("container")
            if not isinstance(container, str) or not container.strip():
                conflicting.add(uid)
                continue
            count = _gpu_request(row.get("value"))
            containers = requests.setdefault(uid, {})
            if containers.setdefault(container, count) != count:
                conflicting.add(uid)
        for uid, containers in requests.items():
            if uid not in conflicting:
                pods[uid]["gpus"] = sum(containers.values())


def _matcher(label: str, values: Iterable[str]) -> str:
    pattern = "|".join(re2_escape(value) for value in sorted(values))
    return f"{label}=~{promql_string(pattern)}"


def _gpu_request(value: object) -> int:
    if not isinstance(value, list) or len(value) != 2 or not isinstance(value[1], str):
        raise SkyPilotError("Missing GPU request sample")
    try:
        count = float(value[1])
    except ValueError as exc:
        raise SkyPilotError("Invalid GPU request sample") from exc
    if not count.is_integer() or count < 0:
        raise SkyPilotError("Invalid GPU request count")
    return int(count)
