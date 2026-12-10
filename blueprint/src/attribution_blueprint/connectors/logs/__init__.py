# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import json
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from typing import Callable, Optional, Protocol

from attribution_blueprint import mca_registry as _registry
from attribution_blueprint.connectors import EvidenceCollector
from attribution_blueprint.types import (
    ExecutionContext,
    Observation,
    Source,
    TimeInterval,
    TimeseriesEntry,
)


class LogConnector(EvidenceCollector, Protocol):
    @property
    def source(self) -> Source: ...

    def collect(self, context: ExecutionContext) -> list[Observation]: ...


_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def unix_ns(value: datetime) -> int:
    """Return nanoseconds since the Unix epoch, exactly; ``timestamp() * 1e9`` loses the last few hundred.

    Args:
        value: An aware moment.

    Returns:
        Whole nanoseconds since 1970-01-01T00:00:00Z.
    """
    return (value - _EPOCH) // timedelta(microseconds=1) * 1000


def entries_from_text(text: str, node: Optional[str] = None) -> list[TimeseriesEntry]:
    """One `entry_timeseries` entry per newline-separated line.

    Emits only the body unless `node` is given, in which case every entry declares
    it. Timestamp and any remaining resource parsing is handled by the service.
    """
    entries = [TimeseriesEntry(body=line) for line in text.split("\n")]
    if node is not None and node != "":
        for entry in entries:
            entry["resources"] = [{"kind": "node", "hostname": node}]
    return entries


def merge_address_nodes(context: ExecutionContext, found: Mapping[str, set[str]]) -> None:
    """Merge one source's address-to-node pairs into the job's map in *context*.

    The map is per job, so an address one source names resolves through pairs
    another source found. An address seen on more than one node, in one source
    or across sources, is kept as None so that no later source can name it.

    Args:
        context: The execution context whose ``address_nodes`` is updated in place.
        found: Each address the source saw, mapped to every node it was seen on.
    """
    merged = context.setdefault("address_nodes", {})
    for address, nodes in found.items():
        node = next(iter(nodes)) if len(nodes) == 1 else None
        merged[address] = node if merged.get(address, node) == node else None


def _unbounded(context: ExecutionContext) -> TimeInterval:
    return TimeInterval(start=None, end=None)


def _context_window(context: ExecutionContext) -> TimeInterval:
    return TimeInterval(start=context["start_time"], end=context["end_time"])


# A health check reports on the node after the workload on it ends, so its
# window reaches past the end of the job. The service's own HEALTH_CHECK window
# for legacy formats is the same ten minutes.
HEALTH_CHECK_GRACE = timedelta(minutes=10)


def _health_check_window(context: ExecutionContext) -> TimeInterval:
    """The context interval extended by `HEALTH_CHECK_GRACE` past its end."""
    return TimeInterval(start=context["start_time"], end=context["end_time"] + HEALTH_CHECK_GRACE)


# Per-source default for the observation context's time_interval.
DEFAULT_TIME_INTERVAL: dict[Source, Callable[[ExecutionContext], TimeInterval]] = {
    Source.APPLOG: _unbounded,
    Source.SYSLOG: _context_window,
    Source.HEALTH_CHECK: _health_check_window,
}


def log_observation(
    *,
    source: Source,
    context: ExecutionContext,
    entries: list[TimeseriesEntry],
    time_interval: Optional[TimeInterval] = None,
) -> Observation:
    """Build an `entry_timeseries` log Observation, defaulting `time_interval` to the per-source contract.

    Args:
        entries: `entry_timeseries` entries, serialized into the observation body.
        time_interval: Override for `DEFAULT_TIME_INTERVAL[source]`, e.g. a tighter
            window when the backend returned unwindowed data.
    """
    if time_interval is None:
        time_interval = DEFAULT_TIME_INTERVAL[source](context)
    return {
        "context": {
            "time_interval": time_interval,
            "source": source,
        },
        "body": json.dumps(entries),
    }


if "log" not in _registry._FRAMEWORKS:
    _registry.register_framework(name="log", aliases=("logs",), sources=("applog", "syslog", "health_check"))


__all__ = [
    "DEFAULT_TIME_INTERVAL",
    "HEALTH_CHECK_GRACE",
    "LogConnector",
    "entries_from_text",
    "log_observation",
    "unix_ns",
]
