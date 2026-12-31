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


def _window(start: datetime, end: datetime) -> tuple[int, int] | None:
    """Return the first and last millisecond in [start, end)."""
    first = (start - _EPOCH - timedelta.resolution) // _MILLISECOND + 1
    last = (end - _EPOCH - timedelta.resolution) // _MILLISECOND
    return (first, last) if first <= last else None


class PodPlacementLookup:
    """Look up an exact set of pods in one cluster, namespace and half-open time window.

    Callers establish workload membership. Require a unique UID and node for
    every expected name. If any placement is ambiguous, return no placements.
    Set created_since to the last recovery time to exclude pods that survived
    from an earlier run. This requires kube_pod_created for the candidate UIDs.
    """

    def __init__(
        self,
        *,
        client: PrometheusClient,
        cluster: str,
        namespace: str,
        start: datetime,
        end: datetime,
        created_since: datetime | None = None,
    ) -> None:
        if not cluster.strip() or not namespace.strip():
            raise PlacementError("A cluster and namespace are required")
        self.client = client
        self.cluster = cluster
        self.namespace = namespace
        self.scope = f"cluster={promql_string(cluster)},namespace={promql_string(namespace)}"
        self.window = _window(assert_aware(start, "start"), assert_aware(end, "end"))
        self.timestamp = int(end.timestamp())
        self.created_since = assert_aware(created_since, "created_since").timestamp() if created_since else None
        if self.created_since is not None and self.created_since > start.timestamp():
            raise PlacementError("Pod creation boundary must not follow the placement start")

    def samples(self, selector: str, function: str = "last_over_time") -> str:
        """Include the first millisecond on both Prometheus 2 and 3 without accepting older scrapes."""
        if self.window is None:
            raise PlacementError("No millisecond falls inside the placement window")
        first, last = self.window
        # Prometheus 2 includes the left edge, 3 excludes it. Match the first
        # sample exactly, bypassing instant-selector lookback, on both engines.
        at = f"{first / 1000:.3f}"
        instant = f"{selector} @ {at}"
        exact = f"({instant} and timestamp({instant}) == {at})"
        if first == last:
            return exact
        span = f"{function}({selector}[{last - first}ms] @ {last / 1000:.3f})"
        # Keep the first value in both extrema even when the series changes.
        if function != "last_over_time":
            exact = f'label_replace({exact}, "bound", "first", "uid", ".+")'
        return f"{span} or {exact}"

    def in_scope(self, labels: dict) -> bool:
        """Check returned labels even when the query already scoped the series."""
        return labels.get("cluster") == self.cluster and labels.get("namespace") == self.namespace

    def by_name(self, names: Set[str]) -> tuple[PlacedPod, ...]:
        """Resolve exact pod names when the caller has no UIDs."""
        return self._resolve(names, {})

    def by_uid(self, members: Mapping[str, str]) -> tuple[PlacedPod, ...]:
        """Resolve a UID-to-name mapping without accepting replacement pods."""
        names = set(members.values())
        if not all(uid.strip() for uid in members):
            return ()
        return self._resolve(names, members)

    def _resolve(self, names: Set[str], members: Mapping[str, str]) -> tuple[PlacedPod, ...]:
        if self.window is None or not names or not all(name.strip() for name in names):
            return ()
        if members and self.created_since is not None:
            members = self._created_since(members, self.created_since)
            if not members:
                return ()
            names = set(members.values())
        if members and len(names) != len(members):
            return ()
        pods = self._pods(names, members)
        if not pods:
            return ()
        self._add_gpu_requests(pods)
        return tuple(pods[uid] for uid in sorted(pods))

    def _created_since(
        self, members: Mapping[str, str], boundary: float, *, names: Set[str] | None = None
    ) -> dict[str, str]:
        """A terminating pod can still be scraped after its replacement starts."""
        selector = _matcher("pod", names) if names else _matcher("uid", members)
        rows = self.client.query(
            name="kubernetes_pod_created",
            query=self.samples(f"kube_pod_created{{{self.scope},{selector}}}"),
            timestamp=self.timestamp,
            raise_on_status=True,
        )
        births: dict[str, float] = {}
        for row in rows:
            labels = row.get("metric") or {}
            uid, name = labels.get("uid"), labels.get("pod")
            if not self.in_scope(labels) or (names and name not in names):
                continue
            if not names and uid not in members:
                continue
            created = _creation_time(row.get("value"))
            # A creation second straddling the recovery is ambiguous.
            if created is None or created < boundary < created + 1:
                return {}
            # A current UID seen only in creation data also makes the name ambiguous.
            if uid not in members:
                if created >= boundary:
                    return {}
                continue
            if members[uid] != name or births.setdefault(uid, created) != created:
                return {}
        if births.keys() != members.keys():
            return {}
        return {uid: members[uid] for uid, created in births.items() if created >= boundary}

    def _pods(self, names: Set[str], members: Mapping[str, str]) -> dict[str, PlacedPod]:
        """Require one UID and one node for each expected name inside the attempt."""
        selector = _matcher("uid", members) if members else _matcher("pod", names)
        rows = self.client.query(
            name="kubernetes_pod_info",
            query=self.samples(f'kube_pod_info{{{self.scope},{selector},node!=""}}'),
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
        if pods and not members and self.created_since is not None:
            # A service name can span multiple UIDs. Discover them from pod
            # info first so missing creation samples cannot hide a replacement.
            candidates = {uid: pod["pod_name"] for uid, pod in pods.items()}
            current = self._created_since(candidates, self.created_since, names=names)
            pods = {uid: pods[uid] for uid in current}
        if len(pods) != len(names) or {pod["pod_name"] for pod in pods.values()} != names:
            return {}
        return pods

    def _add_gpu_requests(self, pods: dict[str, PlacedPod]) -> None:
        """Sum stable requests once per container. A missing request stays unknown."""
        selector = f'{self.scope},{_matcher("uid", pods)},resource="nvidia_com_gpu",node!=""'
        samples = f"kube_pod_container_resource_requests{{{selector}}}"
        group = "by (cluster,namespace,uid,pod,node,container)"
        # Keep both extrema so a changing request or disagreement between
        # exporters invalidates the whole pod, even with other containers.
        rows = self.client.query(
            name="kubernetes_pod_gpu_requests",
            query=(
                f"max {group} ({self.samples(samples, 'max_over_time')}) or "
                f'label_replace(min {group} ({self.samples(samples, "min_over_time")}), "bound", "min", "uid", ".+")'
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


def _creation_time(value: object) -> float | None:
    """kube-state-metrics reports creation time at whole-second precision."""
    if (
        not isinstance(value, list)
        or len(value) != 2
        or not isinstance(value[0], (int, float))
        or not isinstance(value[1], str)
    ):
        return None
    try:
        created = float(value[1])
    except ValueError:
        return None
    return created if created.is_integer() and 0 < created <= value[0] else None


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
