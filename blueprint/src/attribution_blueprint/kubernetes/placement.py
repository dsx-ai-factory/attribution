# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Resolve known Kubernetes pods and their GPU requests from retained metrics."""

from collections.abc import Iterable, Mapping, Set
from datetime import UTC, datetime, timedelta

from attribution_blueprint.connectors.metrics.promql.client import PrometheusClient, promql_string, re2_escape
from attribution_blueprint.exceptions import BlueprintComponentError
from attribution_blueprint.kubernetes.daemon.models import PodPlacement
from attribution_blueprint.types import assert_aware

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_MILLISECOND = timedelta(milliseconds=1)


class PlacementError(BlueprintComponentError):
    """Invalid Kubernetes placement input or malformed resource sample."""


class PlacedPod(PodPlacement):
    """A sampled pod with its GPU request summed across observed containers."""

    gpus: int | None


def _window(start: datetime, end: datetime) -> str | None:
    """Convert [start, end) to Prometheus's left-open, right-closed millisecond range."""
    # A scrape on a recovery boundary must belong to at most one attempt.
    before = (start - _EPOCH - timedelta.resolution) // _MILLISECOND
    last = (end - _EPOCH - timedelta.resolution) // _MILLISECOND
    if last <= before:
        return None
    return f"[{last - before}ms] @ {last / 1000:.3f}"


class PodPlacementLookup:
    """Look up an exact set of pods in one cluster, namespace and half-open time window.

    Callers establish workload membership. Require a unique UID and node for
    every expected name. If any placement is ambiguous, return no placements.
    """

    def __init__(
        self, *, client: PrometheusClient, cluster: str, namespace: str, start: datetime, end: datetime
    ) -> None:
        if not cluster.strip() or not namespace.strip():
            raise PlacementError("A cluster and namespace are required")
        self.client = client
        self.cluster = cluster
        self.namespace = namespace
        self.scope = f"cluster={promql_string(cluster)},namespace={promql_string(namespace)}"
        self.window = _window(assert_aware(start, "start"), assert_aware(end, "end"))
        self.timestamp = int(end.timestamp())

    def in_scope(self, labels: dict) -> bool:
        """Check returned labels even when the query already scoped the series."""
        return labels.get("cluster") == self.cluster and labels.get("namespace") == self.namespace

    def by_name(self, names: Set[str]) -> tuple[PlacedPod, ...]:
        """Resolve exact pod names when the caller has no UIDs."""
        return self._resolve(names, {})

    def by_uid(self, members: Mapping[str, str]) -> tuple[PlacedPod, ...]:
        """Resolve a UID-to-name mapping without accepting replacement pods."""
        names = set(members.values())
        if len(names) != len(members) or not all(uid.strip() for uid in members):
            return ()
        return self._resolve(names, members)

    def _resolve(self, names: Set[str], members: Mapping[str, str]) -> tuple[PlacedPod, ...]:
        if self.window is None or not names or not all(name.strip() for name in names):
            return ()
        selector = _matcher("uid", members) if members else _matcher("pod", names)
        pods = self._pods(selector, names, members)
        if not pods:
            return ()
        self._add_gpu_requests(pods)
        return tuple(pods[uid] for uid in sorted(pods))

    def _pods(self, selector: str, names: Set[str], members: Mapping[str, str]) -> dict[str, PlacedPod]:
        """Require one UID and one node for each expected name inside the attempt."""
        rows = self.client.query(
            name="kubernetes_pod_info",
            query=f'last_over_time(kube_pod_info{{{self.scope},{selector},node!=""}}{self.window})',
            timestamp=self.timestamp,
            raise_on_status=True,
        )
        pods: dict[str, PlacedPod] = {}
        for row in rows:
            labels = row.get("metric") or {}
            uid, name, node = labels.get("uid"), labels.get("pod"), labels.get("node")
            if not self.in_scope(labels) or name not in names or (members and members.get(uid) != name):
                continue
            if not all(isinstance(s, str) and s.strip() for s in (uid, node)):
                return {}
            pod = PlacedPod(pod_uid=uid, pod_name=name, node_name=node, source="prometheus", gpus=None)
            if pods.setdefault(uid, pod) != pod:
                return {}
        if len(pods) != len(names) or {pod["pod_name"] for pod in pods.values()} != names:
            return {}
        return pods

    def _add_gpu_requests(self, pods: dict[str, PlacedPod]) -> None:
        """Sum stable requests once per container. A missing request stays unknown."""
        selector = f'{self.scope},{_matcher("uid", pods)},resource="nvidia_com_gpu",node!=""'
        samples = f"kube_pod_container_resource_requests{{{selector}}}{self.window}"
        group = "by (cluster,namespace,uid,pod,node,container)"
        # Keep both extrema so a changing request or disagreement between
        # exporters invalidates the whole pod, even with other containers.
        rows = self.client.query(
            name="kubernetes_pod_gpu_requests",
            query=(
                f"max {group} (max_over_time({samples})) or "
                f'label_replace(min {group} (min_over_time({samples})), "bound", "min", "uid", ".+")'
            ),
            timestamp=self.timestamp,
            raise_on_status=True,
        )
        requests: dict[str, dict[str, int]] = {}
        conflicting: set[str] = set()
        for row in rows:
            labels = row.get("metric") or {}
            uid = labels.get("uid")
            if not self.in_scope(labels) or uid not in pods:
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
        raise PlacementError("Missing GPU request sample")
    try:
        count = float(value[1])
    except ValueError as exc:
        raise PlacementError("Invalid GPU request sample") from exc
    if not count.is_integer() or count < 0:
        raise PlacementError("Invalid GPU request count")
    return int(count)
