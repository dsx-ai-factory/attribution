# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Resolve SkyPilot task placement from retained Kubernetes metrics."""

from collections.abc import Iterable
from dataclasses import dataclass

from attribution_blueprint.connectors.execution_contexts.skypilot.client import SkyPilotError
from attribution_blueprint.connectors.metrics.promql.client import PrometheusClient, promql_string
from attribution_blueprint.kubernetes.placement import PlacedPod, PlacementError, PodPlacementLookup

from .source import DiscoveredAttempt, PodObservation


@dataclass(frozen=True)
class AttemptPlacement:
    """Keep the observed pods tied to their execution and telemetry scope."""

    execution_id: str
    cluster: str
    namespace: str
    pods: tuple[PlacedPod, ...]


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
        lookup = PodPlacementLookup(
            client=self.client,
            cluster=self.cluster,
            namespace=self.namespace,
            start=run.attempt.start,
            end=run.attempt.end,
            created_since=run.attempt.recovery_at,
        )
        if lookup.window is None:
            return None
        snapshots = [item.placement for item in observations if item.belongs_to(run)]
        maps = {item.services for item in snapshots if item.services}
        clusters = {item.cluster_name for item in snapshots if item.cluster_name}
        if len(maps) > 1 or len(clusters) > 1:
            return None
        try:
            if maps:
                services = maps.pop()
                if not all(host.startswith(f"{pod}.{self.namespace}.svc.") for pod, host in services):
                    return None
                pods = lookup.by_name({pod for pod, _ in services})
            else:
                pods = lookup.by_uid(self._members(run, next(iter(clusters), None), lookup))
        except PlacementError as error:
            raise SkyPilotError(str(error)) from error
        if not pods:
            return None
        return AttemptPlacement(run.execution_id, self.cluster, self.namespace, pods)

    def _members(self, run: DiscoveredAttempt, cluster_name: str | None, lookup: PodPlacementLookup) -> dict[str, str]:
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
                query=lookup.samples(f"{metric}{{{lookup.scope},{matchers}}}"),
                timestamp=lookup.timestamp,
                raise_on_status=True,
            )
            members: dict[str, str] = {}
            for row in rows:
                labels = row.get("metric") or {}
                if not lookup.in_scope(labels) or not identity.items() <= labels.items():
                    continue
                uid, pod = labels.get("uid"), labels.get("pod")
                if not all(isinstance(s, str) and s.strip() for s in (uid, pod)):
                    return {}
                if members.setdefault(uid, pod) != pod:
                    return {}
            if members:
                return members
        return {}
