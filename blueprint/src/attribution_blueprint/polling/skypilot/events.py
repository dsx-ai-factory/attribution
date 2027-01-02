# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Map a closed SkyPilot task attempt to one v2 job completion event."""

from attribution_blueprint.connectors.execution_contexts.skypilot.client import SkyPilotError, utc_time
from attribution_blueprint.polling.events import CompletionData, encode_completion, pod_allocations

from .placement import AttemptPlacement
from .source import DiscoveredAttempt

EVENT_TYPE = "com.nvidia.skypilot.job.completed.v2"
EVENT_SOURCE = "/attribution/skypilot-broker"


class _SkyPilotData(CompletionData):
    task_id: str
    skypilot_state: str


def _service_state(state: str) -> str:
    if state == "SUCCEEDED":
        return "COMPLETED"
    if state == "CANCELLED":
        return "CANCELLED"
    if state == "RECOVERING":
        # Recovery ends this attempt but does not establish the cause of the interruption.
        return "REQUEUED"
    if state == "FAILED" or state.startswith("FAILED_"):
        return "FAILED"
    raise SkyPilotError("Expected a closed SkyPilot attempt state")


def build_completion_event(run: DiscoveredAttempt, placement: AttemptPlacement | None) -> bytes | None:
    """Encode an attempt for the outbox, or leave it pending until placement is complete.

    The resolver establishes membership. GPU counts are Kubernetes requests summed
    across pods on each node. Retries after preparation must reuse the stored bytes.
    """
    if placement is None:
        return None
    if placement.execution_id != run.execution_id:
        raise SkyPilotError("Placement belongs to a different SkyPilot attempt")
    if not placement.cluster.strip() or not placement.namespace.strip():
        raise SkyPilotError("Expected a cluster and namespace for SkyPilot placement")
    attempt = run.attempt
    start, end = utc_time(attempt.start), utc_time(attempt.end)
    if end <= start:
        raise SkyPilotError("Expected SkyPilot end time after start time")
    allocations = pod_allocations(placement.cluster, placement.pods)
    if allocations is None:
        return None
    data = _SkyPilotData(
        id=run.execution_id,
        job_id=str(run.job_id),
        task_id=str(attempt.task_id),
        attempt_id=attempt.attempt_id,
        scheduler="skypilot",
        state=_service_state(attempt.state),
        skypilot_state=attempt.state,
        start_time=start.isoformat().replace("+00:00", "Z"),
        end_time=end.isoformat().replace("+00:00", "Z"),
        namespace=placement.namespace,
        allocations=allocations,
    )
    if run.task_name:
        data["name"] = run.task_name
    if attempt.code:
        data["reason"] = attempt.code
    return encode_completion(source=EVENT_SOURCE, event_type=EVENT_TYPE, data=data)
