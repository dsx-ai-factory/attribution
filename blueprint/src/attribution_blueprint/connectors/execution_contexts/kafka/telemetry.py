# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Measure the Kafka execution-context consumer through the optional OpenTelemetry provider.

The owner thread records counters and publishes offset snapshots. Observable
gauges run on the metric reader's thread, so they read only those snapshots
under a lock and never call the native consumer. A closed consumer's last
partition states stay reported until a consumer with the same labels replaces
them, so a short run's final export still carries its lag.
"""

import threading
import time
import weakref
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from enum import StrEnum
from typing import NamedTuple

from opentelemetry import metrics
from opentelemetry.metrics import CallbackOptions, Observation

from attribution_blueprint.connectors.execution_contexts.kafka.receipts import Backlog, PartitionKey


class SkipReason(StrEnum):
    """Why a consumed record produced no context."""

    FILTERED = "filtered"
    MALFORMED = "malformed"


class PartitionChange(StrEnum):
    """Ownership change reported by a rebalance callback."""

    ASSIGNED = "assigned"
    REVOKED = "revoked"
    LOST = "lost"


# The same meter as the connector request metrics in attribution_blueprint.telemetry.
_meter = metrics.get_meter("attribution_blueprint")
_consumed = _meter.create_counter(
    "attribution.kafka.consumer.consumed", unit="{record}", description="Records read from the broker."
)
_accepted = _meter.create_counter(
    "attribution.kafka.consumer.accepted",
    unit="{record}",
    description="Valid records delivered by poll() or added to a discovery batch.",
)
_raw_delivered = _meter.create_counter(
    "attribution.kafka.consumer.raw.delivered",
    unit="{record}",
    description="Undecoded records delivered by poll_raw(), including tombstones and malformed payloads.",
)
_skipped = _meter.create_counter(
    "attribution.kafka.consumer.skipped", unit="{record}", description="Records skipped as filtered or malformed."
)
_acknowledged = _meter.create_counter(
    "attribution.kafka.consumer.acknowledged", unit="{record}", description="Receipts acknowledged for the first time."
)
_commits = _meter.create_counter(
    "attribution.kafka.consumer.commits", unit="{commit}", description="Partition offset commits the broker confirmed."
)
_commit_errors = _meter.create_counter(
    "attribution.kafka.consumer.commit.errors", unit="{commit}", description="Partition offset commits that failed."
)
_errors = _meter.create_counter(
    "attribution.kafka.consumer.errors", unit="{error}", description="Errors returned or raised by consumer polls."
)
_rebalances = _meter.create_counter(
    "attribution.kafka.consumer.rebalances",
    unit="{partition}",
    description="Partitions assigned, revoked, or lost in rebalance callbacks.",
)


class _LastErrors:
    """When each consumer group last saw a poll or commit error on a topic, kept for the life of the process.

    A counter needs two samples in a window before ``increase()`` sees an error, which a short run that fails once
    never gives; one sample of this gauge is enough. It reports nothing for a topic until its first error.
    """

    def __init__(self) -> None:
        self._at: dict[frozenset[tuple[str, str | int]], tuple[dict[str, str | int], float]] = {}
        self._lock = threading.Lock()
        _meter.create_observable_gauge(
            "attribution.kafka.consumer.last_error.timestamp",
            callbacks=[self._observe],
            unit="s",
            description="Unix time of the last poll or commit error on a topic.",
        )

    def mark(self, labels: dict[str, str | int]) -> None:
        """Record an error now for one topic and consumer."""
        with self._lock:
            self._at[frozenset(labels.items())] = (labels, time.time())

    def _observe(self, _options: CallbackOptions) -> list[Observation]:
        with self._lock:
            return [Observation(at, labels) for labels, at in self._at.values()]


_last_error = _LastErrors()


@dataclass
class _Offsets:
    """Latest offsets for one owned partition; None until known."""

    committed: int | None = None
    position: int | None = None
    high: int | None = None
    group_offset_read: bool = False


class PartitionState(NamedTuple):
    """Gauge values for one owned partition at collection time."""

    labels: dict[str, str | int]
    lag: int | None
    position_lag: int | None
    unacknowledged: int
    oldest_unacknowledged_age: float


class ConsumerMetrics:
    """Counters and gauge snapshots for one adapter's consumer.

    The committed offset starts at the group's committed offset, read from the
    broker once after assignment, and then follows this adapter's confirmed
    commits. It stays unknown while neither is available.
    """

    def __init__(
        self,
        *,
        topic: str,
        group_id: str,
        backlog: Callable[[], dict[PartitionKey, Backlog]],
        installation: str | None = None,
    ) -> None:
        """Register for gauge collection until close().

        Args:
            topic: Subscribed topic, used to label errors without a partition.
            group_id: Consumer group used as the `consumer_group` label.
            backlog: Thread-safe view of unacknowledged deliveries.
            installation: ``[reporting] installation_id``, used as the `installation` label when reporting is on,
                so two installations that share a consumer group name stay apart.
        """
        self._topic = topic
        self._group_id = group_id
        self._owner: dict[str, str] = {"consumer_group": group_id}
        if installation:
            self._owner["installation"] = installation
        self._backlog = backlog
        self._lock = threading.Lock()
        self._offsets: dict[PartitionKey, _Offsets] = {}
        with _registry_lock:
            _registry.add(self)

    def _labels(self, key: PartitionKey) -> dict[str, str | int]:
        """Return the fixed labels for one partition."""
        return {"topic": key[0], "partition": key[1], **self._owner}

    def consumed(self, key: PartitionKey) -> None:
        """Count one record."""
        _consumed.add(1, self._labels(key))

    def accepted(self, key: PartitionKey) -> None:
        """Count one valid record."""
        _accepted.add(1, self._labels(key))

    def raw_delivered(self, key: PartitionKey) -> None:
        """Count one undecoded record, without asserting execution-context validity."""
        _raw_delivered.add(1, self._labels(key))

    def skipped(self, key: PartitionKey, reason: SkipReason) -> None:
        """Count one record that produced no context."""
        _skipped.add(1, {**self._labels(key), "reason": reason})

    def acknowledged(self, key: PartitionKey) -> None:
        """Count one first-time acknowledgement."""
        _acknowledged.add(1, self._labels(key))

    def committed(self, key: PartitionKey, offset: int) -> None:
        """Count a confirmed commit and use its offset for the committed lag."""
        _commits.add(1, self._labels(key))
        with self._lock:
            offsets = self._offsets.setdefault(key, _Offsets())
            offsets.committed = offset
            offsets.group_offset_read = True

    def group_offsets_unread(self) -> list[PartitionKey]:
        """Return owned partitions whose group committed offset has not been read."""
        with self._lock:
            return [key for key, offsets in self._offsets.items() if not offsets.group_offset_read]

    def group_offset(self, key: PartitionKey, offset: int | None) -> None:
        """Start the committed offset at the group's offset; None means the group has not committed."""
        with self._lock:
            offsets = self._offsets.get(key)
            if offsets is None or offsets.group_offset_read:
                return
            offsets.committed = offset
            offsets.group_offset_read = True

    def commit_failed(self, key: PartitionKey, error_type: str) -> None:
        """Count a failed or uncertain commit."""
        _commit_errors.add(1, {**self._labels(key), "error.type": error_type})
        _last_error.mark({"topic": key[0], **self._owner})

    def consumer_error(self, error_type: str) -> None:
        """Count a poll error that is not a partition end-of-file event."""
        _errors.add(1, {"topic": self._topic, **self._owner, "error.type": error_type})
        _last_error.mark({"topic": self._topic, **self._owner})

    def partitions_changed(self, change: PartitionChange, keys: Iterable[PartitionKey]) -> None:
        """Count ownership changes and start or stop reporting those partitions."""
        with self._lock:
            for key in keys:
                _rebalances.add(1, {**self._labels(key), "change": change})
                if change is PartitionChange.ASSIGNED:
                    self._offsets.setdefault(key, _Offsets())
                else:
                    self._offsets.pop(key, None)

    def positions(self, key: PartitionKey, *, position: int | None, high: int | None) -> None:
        """Publish the local fetch position and cached high watermark; None leaves a value unchanged."""
        with self._lock:
            offsets = self._offsets.setdefault(key, _Offsets())
            if position is not None:
                offsets.position = position
            if high is not None:
                offsets.high = high

    def close(self) -> None:
        """Stop measuring this consumer; its owned partitions keep their last lag, with nothing unacknowledged."""
        final = [state._replace(unacknowledged=0, oldest_unacknowledged_age=0.0) for state in self.partition_states()]
        with _registry_lock:
            _registry.discard(self)
            _retained.update((_state_key(state), state) for state in final)
        with self._lock:
            self._offsets.clear()

    def partition_states(self) -> list[PartitionState]:
        """Compute gauge values for owned partitions; safe to call from any thread."""
        backlog = self._backlog()
        now = time.monotonic()
        with self._lock:
            offsets = {
                key: _Offsets(value.committed, value.position, value.high) for key, value in self._offsets.items()
            }
        states = []
        for key in sorted(offsets.keys() | backlog.keys()):
            value = offsets.get(key, _Offsets())
            waiting = backlog.get(key, Backlog(0, None))
            age = 0.0 if waiting.oldest_delivered_at is None else max(now - waiting.oldest_delivered_at, 0.0)
            states.append(
                PartitionState(
                    self._labels(key),
                    _lag(value.high, value.committed),
                    _lag(value.high, value.position),
                    waiting.unacknowledged,
                    age,
                )
            )
        return states


def _lag(high: int | None, offset: int | None) -> int | None:
    """Return records between an offset and the high watermark, if both are known."""
    if high is None or offset is None:
        return None
    return max(high - offset, 0)


_registry: weakref.WeakSet[ConsumerMetrics] = weakref.WeakSet()
_registry_lock = threading.Lock()
# The last states of closed consumers by their labels; a live consumer with the same labels takes precedence.
_retained: dict[frozenset[tuple[str, str | int]], PartitionState] = {}


def _state_key(state: PartitionState) -> frozenset[tuple[str, str | int]]:
    return frozenset(state.labels.items())


def _states() -> list[PartitionState]:
    """Snapshot every live consumer's partitions, and the last states of closed ones that no live consumer reports."""
    with _registry_lock:
        consumers = list(_registry)
        states = dict(_retained)
    states.update((_state_key(state), state) for consumer in consumers for state in consumer.partition_states())
    return list(states.values())


def _observe_lag(_options: CallbackOptions) -> list[Observation]:
    return [Observation(state.lag, state.labels) for state in _states() if state.lag is not None]


def _observe_position_lag(_options: CallbackOptions) -> list[Observation]:
    return [Observation(state.position_lag, state.labels) for state in _states() if state.position_lag is not None]


def _observe_unacknowledged(_options: CallbackOptions) -> list[Observation]:
    return [Observation(state.unacknowledged, state.labels) for state in _states()]


def _observe_oldest_unacknowledged_age(_options: CallbackOptions) -> list[Observation]:
    return [Observation(state.oldest_unacknowledged_age, state.labels) for state in _states()]


_meter.create_observable_gauge(
    "attribution.kafka.consumer.lag",
    callbacks=[_observe_lag],
    unit="{record}",
    description="High watermark minus the committed offset for each owned partition.",
)
_meter.create_observable_gauge(
    "attribution.kafka.consumer.position.lag",
    callbacks=[_observe_position_lag],
    unit="{record}",
    description="High watermark minus the consumer's fetch position for each owned partition.",
)
_meter.create_observable_gauge(
    "attribution.kafka.consumer.unacknowledged",
    callbacks=[_observe_unacknowledged],
    unit="{record}",
    description="Records delivered by poll() or poll_raw() that the caller has not acknowledged.",
)
_meter.create_observable_gauge(
    "attribution.kafka.consumer.oldest_unacknowledged.age",
    callbacks=[_observe_oldest_unacknowledged_age],
    unit="s",
    description="Time since the earliest unacknowledged record in each partition was delivered.",
)
