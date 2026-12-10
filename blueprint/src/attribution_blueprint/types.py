# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from collections.abc import Mapping
from datetime import datetime
from enum import Enum
from typing import Literal, NotRequired, TypedDict


class ExecutionContext(TypedDict):
    """Wire-format shape adapters produce and the orchestrator consumes.

    Required fields are present on every context; NotRequired fields are
    populated when the adapter has them (Slurm pulls most from sacct; the
    static adapter takes them from user-supplied config). The orchestrator
    treats unset NotRequired fields as ""/None at the attributor boundary.
    """

    id: str
    # Caller-supplied provider run identity when id is a distinct processing key.
    # Log selectors and Kafka result keys use this value, falling back to id.
    run_id: NotRequired[str]
    nodes: list[str]
    start_time: datetime
    end_time: datetime
    # Optional IANA zone used to interpret offsetless evidence timestamps.
    # This preserves regional/DST identity that a numeric UTC offset cannot.
    timezone: NotRequired[str]
    # Wire-format scheduler identity sent to the attribution service as
    # `workload.type`.
    workload_type: NotRequired[str]
    # Connector/scheduler identity ("slurm", "kueue", "static", ...).
    # SQLiteOutput stores it as `scheduler_type` for connector provenance.
    # The orchestrator forwards only supported scheduler identities as V2
    # `workload.scheduler`; connector-only values such as "static" stay local.
    scheduler: NotRequired[str]
    # Deterministic per-attempt key. Slurm uses SLUID; Kueue derives a
    # `kueue:v1:...` ID from Workload UID, admission, and restart generation.
    # SQLite uses it in the (job_id, attempt_id, scheduler_type) unique key.
    attempt_id: NotRequired[str]

    # Fields adapters write into the context dict in addition to the spine.
    # Kept here so static analysis (and humans) see the full contract.
    job_id: NotRequired[str]
    state: NotRequired[str]
    name: NotRequired[str]
    user_name: NotRequired[str]
    workload_framework: NotRequired[str]
    std_out: NotRequired[str]
    std_err: NotRequired[str]
    failed_node: NotRequired[str]
    cancelled_by: NotRequired[str]
    time_limit: NotRequired[int]
    gpu_count: NotRequired[int]
    # Per-Pod scheduler placement with source provenance. Kueue populates
    # this from live Pods and durable PlacementRecords when available.
    pod_placements: NotRequired[list[dict]]
    # True only when every scheduler-required Kubernetes watch continuously
    # covered this reconstructed attempt's full time interval.
    history_complete: NotRequired[bool]


# Wire-format enums. Values mirror the service observation API contract.
class Source(str, Enum):
    EMPTY = ""
    SLURM_INFO = "slurm_info"
    JOB_KEYWORDS = "job_keywords"
    APPLOG = "applog"
    SYSLOG = "syslog"
    HEALTH_CHECK = "health_check"
    NODE_METRICS = "node_metrics"
    NVLINK_METRICS = "nvlink_metrics"
    IB_METRICS = "ib_metrics"
    ETH_METRICS = "eth_metrics"
    NETWORK_SYSLOG = "network_syslog"
    UFMLOG = "ufmlog"
    CSP_EVENT = "csp_event"


class TimeInterval(TypedDict):
    # A None bound is unbounded on that side.
    start: datetime | None
    end: datetime | None


class ObservationContext(TypedDict):
    time_interval: TimeInterval
    source: Source


class NodeResource(TypedDict):
    kind: Literal["node"]
    hostname: str


class ReplicaResource(TypedDict):
    kind: Literal["replica"]
    name: str


ResourceSet = Literal["AllJobResources"] | list[NodeResource | ReplicaResource]


class TimeseriesEntry(TypedDict):
    """One element of an observation body. The service rejects any other key."""

    body: str
    # Nanoseconds since the epoch. Omit when the producer has no timestamp for the line.
    ts: NotRequired[int]
    # Omit when the producer has no resource identity for the line.
    resources: NotRequired[ResourceSet]


class Observation(TypedDict):
    context: ObservationContext
    # JSON-encoded list of `TimeseriesEntry`.
    body: str


def context_run_id(context: ExecutionContext) -> str:
    """Return the provider run identity independently of a processing key.

    Args:
        context: Execution context, optionally carrying its original run ID.

    Returns:
        A non-empty string run_id, or id when run_id is absent or unusable.
    """
    run_id = context.get("run_id")
    return run_id if isinstance(run_id, str) and run_id != "" else context["id"]


def assert_aware(dt: datetime, field: str) -> datetime:
    """Reject naive datetimes at the boundary into the attribution service.

    The service requires AwareDatetime; the upstream attribution_lib also has
    code paths that crash on naive datetimes. Use this anywhere a connector
    pulls a datetime out of an ExecutionContext to put on the wire.
    """
    if dt.tzinfo is None:
        raise ValueError(f"{field}: datetime must be tz-aware, got naive {dt!r}")
    return dt


class SkipCountingAdapter:
    """Base class of an execution context adapter that counts the events that its last discovery skipped on purpose.

    Once a discovery returns, ``last_discovery_stats`` counts the events of each
    ``attribution_blueprint.operations.SkippedEventReason`` that it read and did not return. A subclass sets it;
    operational reporting gives these counts as ``skipped_events`` in the pass's ``pass_finished`` record.
    """

    last_discovery_stats: Mapping[str, int]


__all__ = [
    "ExecutionContext",
    "NodeResource",
    "Observation",
    "ObservationContext",
    "ReplicaResource",
    "SkipCountingAdapter",
    "Source",
    "TimeInterval",
    "TimeseriesEntry",
    "assert_aware",
    "context_run_id",
]
