# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Encode structured completion events for the Kafka execution context adapter."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, NotRequired, TypedDict

if TYPE_CHECKING:
    from collections.abc import Sequence

    from attribution_blueprint.connectors.execution_contexts.kafka.events import NodeAllocation
    from attribution_blueprint.kubernetes.placement import PlacedPod


class CompletionData(TypedDict):
    """Common v2 fields for one ended execution with per-node resource placement."""

    id: str
    job_id: str
    attempt_id: str
    scheduler: str
    state: str
    start_time: str
    end_time: str
    allocations: list[NodeAllocation]
    namespace: NotRequired[str]
    name: NotRequired[str]
    reason: NotRequired[str]


def encode_completion(*, source: str, event_type: str, data: CompletionData) -> bytes:
    """Return stable CloudEvents 1.0 JSON bytes for the outbox, using the execution ID and end time."""
    event = {
        "specversion": "1.0",
        "id": data["id"],
        "source": source,
        "type": event_type,
        "subject": f"jobs/{data['job_id']}",
        "time": data["end_time"],
        "datacontenttype": "application/json",
        "data": data,
    }
    return json.dumps(event, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def pod_allocations(cluster: str, pods: Sequence[PlacedPod]) -> list[NodeAllocation] | None:
    """Group resolved pods by node. Never turn unknown GPU requests into CPU-only allocations."""
    nodes: dict[str, NodeAllocation] = {}
    names: set[str] = set()
    uids: set[str] = set()
    for pod in sorted(pods, key=lambda item: item["pod_name"]):
        name, uid, node, gpus = pod["pod_name"], pod["pod_uid"], pod["node_name"], pod["gpus"]
        if not name.strip() or not uid.strip() or not node.strip() or name in names or uid in uids:
            return None
        if type(gpus) is not int or gpus < 0:
            return None
        names.add(name)
        uids.add(uid)
        allocation = nodes.setdefault(node, {"node": node, "cluster": cluster, "gpus": 0, "replicas": []})
        allocation["gpus"] += gpus
        allocation["replicas"].append({"name": name})
    return [nodes[node] for node in sorted(nodes)] or None
