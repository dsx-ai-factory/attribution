# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Kafka input with bounded discovery and explicit processing acknowledgements.

Kafka owns connection retries and group assignment. This adapter owns payload
validation and the discovery boundary. On failure it closes the consumer;
callers create a new adapter to resume from the group's committed offsets.
Bounded discovery is best effort: attribution happens after its commits.
Long-lived callers use poll/ack and decide when processing is complete.
"""

from __future__ import annotations

import math
import time
import weakref
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any, Literal, TypeVar

from loguru import logger

from attribution_blueprint.connectors.execution_contexts import InvalidReceiptError
from attribution_blueprint.connectors.execution_contexts.kafka.events import (
    EventError,
    KafkaExecutionContext,
    _context_from_data,
    _read_cloudevent,
)
from attribution_blueprint.connectors.execution_contexts.kafka.receipts import (
    KafkaRawReceipt,
    KafkaReceipt,
    PartitionKey,
    _Acknowledgements,
)
from attribution_blueprint.connectors.execution_contexts.kafka.telemetry import (
    ConsumerMetrics,
    PartitionChange,
    SkipReason,
)

if TYPE_CHECKING:
    from confluent_kafka import Consumer, Message

CommittedContext = tuple[PartitionKey, KafkaExecutionContext]
_Delivery = TypeVar("_Delivery", KafkaReceipt, KafkaRawReceipt)
_MAX_POLL_TIMEOUT_SECONDS = 2_147_483.647  # Native timeouts use signed 32-bit milliseconds.
_MAX_UNMATCHED_EVENT_TYPES = 100
# Lag gauges read client-side state; refreshing it on every poll adds overhead without fresher data.
_OFFSET_REFRESH_SECONDS = 5.0
# Bounds the broker lookup of a new assignment's committed offsets, which blocks the polling thread.
_COMMITTED_LOOKUP_TIMEOUT_SECONDS = 1.0


def _validate_poll_timeout(timeout: float) -> None:
    """Reject invalid or overflowing timeouts before calling the native client."""
    if (
        isinstance(timeout, bool)
        or not isinstance(timeout, (int, float))
        or not math.isfinite(timeout)
        or not 0 <= timeout <= _MAX_POLL_TIMEOUT_SECONDS
    ):
        raise ValueError("kafka ECA: poll timeout must be finite and in 0..2147483.647 seconds")


class KafkaConsumerError(RuntimeError):
    """Discovery failed or a partition's commit outcome is uncertain."""


@dataclass
class _PartitionBatch:
    """Handled records for one currently owned partition; offset is next to read."""

    offset: int
    contexts: list[KafkaExecutionContext] = field(default_factory=list)


class KafkaExecutionContextAdapter:
    """Consume CloudEvents with automatic commits disabled and earliest reset.

    Revocation/loss drops that partition's uncommitted batch; Kafka replays it
    to its next owner. Each discover() call closes the consumer before returning,
    including on failure. Construct a new adapter for each batch.
    Alternatively, poll returns deliveries without closing or committing valid
    work. Acknowledge receipts when handled, using one owner thread.
    """

    def __init__(
        self,
        *,
        consumer: Consumer | None = None,
        consumer_factory: Callable[[], Consumer] | None = None,
        topic: str,
        topic_partition: Callable[[str, int, int], Any],
        group_id: str = "",
        consumer_error: type[Exception] = KafkaConsumerError,
        event_types: list[str] | None = None,
        scheduler: str = "kafka",
        workload_type: str = "",
        max_messages: int = 500,
        poll_timeout_seconds: float = 5.0,
        discovery_timeout_seconds: float = 60.0,
        installation: str | None = None,
    ) -> None:
        """Configure a native consumer or lazy factory; do not poll yet.

        The factory supplies TopicPartition and KafkaException alongside the
        consumer. Only that specific client exception is recoverable here.
        The group_id only labels metrics; the consumer configuration sets the group.
        The installation, when reporting is on, also labels metrics.
        """
        if consumer is None and consumer_factory is None:
            raise ValueError("kafka ECA: a consumer or consumer factory is required")
        if not topic:
            raise ValueError("kafka ECA: topic is required")
        for name, value in (
            ("max_messages", max_messages),
            ("poll_timeout_seconds", poll_timeout_seconds),
            ("discovery_timeout_seconds", discovery_timeout_seconds),
        ):
            if not math.isfinite(value) or value <= 0:
                raise ValueError(f"kafka ECA: {name} must be positive and finite, got {value}")
        self._consumer_instance = None
        self._consumer_factory = consumer_factory
        self._topic, self._topic_partition = topic, topic_partition
        self._group_id = group_id
        self._installation = installation
        self._consumer_error = consumer_error
        self._consumer_errors = (consumer_error, KafkaConsumerError)
        self._event_types = frozenset(event_types or ())
        self._scheduler, self._workload_type = scheduler, workload_type
        self._max_messages = max_messages
        self._poll_timeout_seconds = poll_timeout_seconds
        self._discovery_timeout_seconds = discovery_timeout_seconds
        self._pending: dict[PartitionKey, _PartitionBatch] = {}
        self._end_offsets: dict[PartitionKey, int] = {}
        self.last_discovery_stats: dict[str, int] = {}
        self.last_unmatched_event_types: dict[str, int] = {}
        self.discovery_incomplete = False
        self._closed = False
        self._mode: str | None = None
        self._payload_mode: Literal["decoded", "raw"] | None = None
        self._paused = False
        self._acknowledgements = _Acknowledgements()
        self._metrics = ConsumerMetrics(
            topic=topic, group_id=group_id, backlog=self._acknowledgements.backlog, installation=installation
        )
        self._next_offset_refresh = 0.0
        self._close_consumer = None
        if consumer is not None:
            self._subscribe(consumer)

    def _subscribe(self, consumer: Consumer) -> None:
        """Attach ownership callbacks and guarantee native resource cleanup."""
        self._consumer_instance = consumer
        self._close_consumer = weakref.finalize(self, consumer.close)
        try:
            consumer.subscribe(
                [self._topic],
                on_assign=_weak(self._on_assign),
                on_revoke=_weak(self._on_revoke),
                on_lost=_weak(self._on_lost),
            )
        except BaseException:
            self._close_after_discovery()
            raise

    @property
    def _consumer(self) -> Consumer:
        """Open the configured native consumer only when this instance is used."""
        if self._consumer_instance is None:
            self._subscribe(self._consumer_factory())
        return self._consumer_instance

    def open_consumer(self) -> KafkaExecutionContextAdapter:
        """Open an independent long-lived consumer for the configured topic/group."""
        return self._open_consumer("decoded")

    def open_raw_consumer(self) -> KafkaExecutionContextAdapter:
        """Open an independent consumer for poll_raw(), with caller-owned decoding.

        Event-type filters and execution-context mapping do not apply to raw
        records. Use the existing ack(), pause(), resume() and close() lifecycle.
        """
        return self._open_consumer("raw")

    def _open_consumer(self, payload_mode: Literal["decoded", "raw"]) -> KafkaExecutionContextAdapter:
        """Open the configured factory through the shared streaming lifecycle."""
        if self._consumer_factory is None:
            raise KafkaConsumerError("kafka ECA: open_consumer requires a configured consumer factory")
        adapter = KafkaExecutionContextAdapter(
            consumer_factory=self._consumer_factory,
            consumer_error=self._consumer_error,
            topic=self._topic,
            topic_partition=self._topic_partition,
            group_id=self._group_id,
            event_types=list(self._event_types),
            scheduler=self._scheduler,
            workload_type=self._workload_type,
            max_messages=self._max_messages,
            poll_timeout_seconds=self._poll_timeout_seconds,
            discovery_timeout_seconds=self._discovery_timeout_seconds,
            installation=self._installation,
        )
        adapter._require_mode("streaming")
        adapter._require_payload_mode(payload_mode)
        adapter._consumer
        return adapter

    def discover(self) -> list[KafkaExecutionContext]:
        """Read and commit one batch, then close before attribution can begin.

        Invalid/filtered/duplicate events are intentional skips and commit too.
        A commit failure returns only already committed contexts and flags the
        call incomplete; with no successful contexts it raises instead.
        """
        self._require_mode("discovery")
        self._reset_stats()
        try:
            self._read_batch()
            self._record_final_offsets()
            contexts = self._dedupe(self._commit_batch())
            self.last_discovery_stats["returned"] = len(contexts)
            return contexts
        except BaseException:
            self.discovery_incomplete = True
            raise
        finally:
            self._pending.clear()
            self._end_offsets.clear()
            self._close_after_discovery()
            logger.info(f"kafka ECA: discovery summary {self.last_discovery_stats}")
            if self.last_unmatched_event_types:
                logger.warning(f"kafka ECA: filtered event types {self.last_unmatched_event_types}")

    def poll(self, max_records: int = 1, timeout_seconds: float | None = None) -> list[KafkaReceipt]:
        """Return up to max_records deliveries without committing any offsets.

        Wait for the first native record, then drain immediately available
        records. Intentional skips count toward the bound. Keep polling while
        paused so assignment callbacks and group membership remain serviced.
        """
        return self._poll_deliveries(max_records, timeout_seconds, payload_mode="decoded", delivery=self._delivery)

    def poll_raw(self, max_records: int = 1, timeout_seconds: float | None = None) -> list[KafkaRawReceipt]:
        """Return original records without decoding, filtering, or committing.

        Malformed payloads, duplicate events and tombstones all receive receipts.
        The caller owns validation, durable custody, and the acknowledgement
        boundary. Keep polling while paused to service group membership.

        Args:
            max_records: Maximum records returned by this poll.
            timeout_seconds: Wait for the first record; None uses the configured timeout.

        Returns:
            Records that remain unacknowledged until ack() is called.
        """
        return self._poll_deliveries(max_records, timeout_seconds, payload_mode="raw", delivery=self._raw_delivery)

    def _poll_deliveries(
        self,
        max_records: int,
        timeout_seconds: float | None,
        *,
        payload_mode: Literal["decoded", "raw"],
        delivery: Callable[[Message], _Delivery | None],
    ) -> list[_Delivery]:
        """Apply the same polling limits, mode guards and failure cleanup to each payload format."""
        if type(max_records) is not int or max_records <= 0:
            raise ValueError("kafka ECA: max_records must be a positive integer")
        timeout = self._poll_timeout_seconds if timeout_seconds is None else timeout_seconds
        _validate_poll_timeout(timeout)
        self._require_mode("streaming")
        self._require_payload_mode(payload_mode)
        try:
            return self._poll_records(max_records, timeout, delivery)
        except BaseException:
            # Cleanup covers cancellation too; propagate the original failure.
            self.discovery_incomplete = True
            self._close_after_discovery()
            raise

    def _poll_records(
        self, max_records: int, timeout: float, delivery: Callable[[Message], _Delivery | None]
    ) -> list[_Delivery]:
        """Drain one bounded poll, including native ownership callbacks."""
        deliveries = []
        for index in range(max_records):
            message = self._consumer.poll(timeout if index == 0 else 0)
            if message is None:
                break
            error = message.error()
            if error is not None:
                if error.name() == "_PARTITION_EOF":
                    continue
                self._metrics.consumer_error(error.name())
                raise KafkaConsumerError(f"kafka ECA: consumer error: {error}")
            if self._paused:
                raise KafkaConsumerError("kafka ECA: native consumer delivered a record while paused")
            receipt = delivery(message)
            if receipt is not None:
                deliveries.append(receipt)
        self._refresh_offsets()
        return deliveries

    def _record_final_offsets(self) -> None:
        """Publish each owned partition's offsets from the broker before discovery commits its batch.

        Each successful commit then moves the group offset without another broker round trip, and the consumer's
        metrics keep these last values after it closes, so a short run's final export carries the lag that the batch
        left. Discovery commits before attribution, so this lookup must not run between the commit and the handoff:
        an interrupt there would skip the committed batch. A failure leaves the gauges without lag, as before.
        """
        self._next_offset_refresh = 0.0
        self._refresh_offsets(cached=False)

    def _refresh_offsets(self, cached: bool = True) -> None:
        """Publish fetch positions, cached high watermarks, and group offsets for the lag gauges.

        Positions and watermarks use client-side state, so they do not wait for
        a broker, unless ``cached`` is false. The group's committed offset is
        read from the broker once per assignment. A refresh failure leaves the
        previous values, retries at the next refresh, and does not stop polling.
        """
        now = time.monotonic()
        if now < self._next_offset_refresh:
            return
        self._next_offset_refresh = now + _OFFSET_REFRESH_SECONDS
        try:
            assigned = self._consumer.assignment()
            if not assigned:
                return
            for position in self._consumer.position(assigned):
                _, high = self._watermarks(position, cached)
                self._metrics.positions(
                    (position.topic, position.partition),
                    position=_known_offset(position.offset) if position.error is None else None,
                    high=_known_offset(high),
                )
            unread = set(self._metrics.group_offsets_unread())
            lookup = [partition for partition in assigned if (partition.topic, partition.partition) in unread]
            if lookup:
                for committed in self._consumer.committed(lookup, timeout=_COMMITTED_LOOKUP_TIMEOUT_SECONDS):
                    if committed.error is None:
                        self._metrics.group_offset(
                            (committed.topic, committed.partition), _known_offset(committed.offset)
                        )
        except self._consumer_errors as exc:
            logger.warning(f"kafka ECA: consumer lag refresh failed: {exc}")

    def _watermarks(self, position: Any, cached: bool) -> tuple[int, int]:
        """The client's cached watermarks, or the broker's within the committed-offset lookup's bound."""
        if cached:
            return self._consumer.get_watermark_offsets(position, cached=True)
        return self._consumer.get_watermark_offsets(position, timeout=_COMMITTED_LOOKUP_TIMEOUT_SECONDS, cached=False)

    def ack(self, delivery: object) -> None:
        """Commit only the acknowledged prefix, even across many polls.

        The caller decides when work is handled. On commit failure, recreate
        the consumer and recover replayed work through application state.
        """
        if self._closed:
            raise InvalidReceiptError("kafka ECA: receipt belongs to a closed adapter")
        key, first = self._acknowledgements.acknowledge(delivery)
        if first:
            self._metrics.acknowledged(key)
        try:
            self._commit_acknowledged(key)
        except BaseException:
            self.discovery_incomplete = True
            self._close_after_discovery()
            raise

    def pause(self) -> None:
        """Pause owned partitions; future assignments inherit the paused state."""
        self._set_paused(True)

    def resume(self) -> None:
        """Resume owned partitions without leaving the consumer group."""
        self._set_paused(False)

    def _set_paused(self, paused: bool) -> None:
        """Apply flow control on the owner thread and propagate native errors."""
        self._require_mode("streaming")
        try:
            partitions = self._consumer.assignment()
            if partitions:
                operation = self._consumer.pause if paused else self._consumer.resume
                operation(partitions)
            self._paused = paused
        except BaseException:
            self._close_after_discovery()
            raise

    def _on_assign(self, consumer: Consumer, partitions: list[Any]) -> None:
        """Restore flow control because native pauses survive reassignment."""
        consumer.assign(partitions)
        if self._paused:
            consumer.pause(partitions)
        else:
            consumer.resume(partitions)
        self._metrics.partitions_changed(PartitionChange.ASSIGNED, _keys(partitions))
        self._next_offset_refresh = 0.0

    def _require_mode(self, mode: str) -> None:
        """Keep one-shot and streaming lifecycles exclusive on one consumer."""
        if self._closed:
            raise KafkaConsumerError("kafka ECA: consumer is closed; create a new adapter")
        if self._mode is not None and self._mode != mode:
            raise KafkaConsumerError("kafka ECA: cannot mix discover() and poll() on one adapter")
        if self._mode is None:
            self._mode = mode
            if mode == "streaming":
                self._reset_stats()

    def _require_payload_mode(self, payload_mode: Literal["decoded", "raw"]) -> None:
        """Keep decoding policies exclusive without having pause() choose one."""
        if self._payload_mode is not None and self._payload_mode != payload_mode:
            raise KafkaConsumerError("kafka ECA: cannot mix poll() and poll_raw() on one adapter")
        self._payload_mode = payload_mode

    def _reset_stats(self) -> None:
        """Initialize per-discovery counters, or cumulative streaming counters."""
        self.last_discovery_stats = dict.fromkeys(
            (
                "consumed",
                "accepted",
                "raw_delivered",
                "filtered",
                "malformed",
                "redeliveries",
                "superseded",
                "returned",
                "commit_failed_partitions",
                "dropped_partitions",
            ),
            0,
        )
        self.last_unmatched_event_types = {}
        self.discovery_incomplete = False

    def _delivery(self, message: Message) -> KafkaReceipt | None:
        """Issue receipts only for valid records; skips commit with later acknowledgements."""
        decoded = self._decode_record(message)
        if decoded is None:
            return None
        receipt = self._acknowledgements.register(message.topic(), message.partition(), message.offset())
        context, event = decoded
        self.last_discovery_stats["returned"] += 1
        return KafkaReceipt(receipt.topic, receipt.partition, receipt.offset, receipt.assignment_id, context, event)

    def _raw_delivery(self, message: Message) -> KafkaRawReceipt:
        """Retain every original payload under the existing acknowledgement tracker."""
        key, value, headers = message.key(), message.value(), message.headers()
        receipt = self._acknowledgements.register(message.topic(), message.partition(), message.offset())
        delivery = KafkaRawReceipt(
            receipt.topic, receipt.partition, receipt.offset, receipt.assignment_id, key, value, headers
        )
        partition = (receipt.topic, receipt.partition)
        self.last_discovery_stats["consumed"] += 1
        self.last_discovery_stats["raw_delivered"] += 1
        self.last_discovery_stats["returned"] += 1
        self._metrics.consumed(partition)
        self._metrics.raw_delivered(partition)
        return delivery

    def _commit_acknowledged(self, key: PartitionKey) -> None:
        """Forget receipts only after their safe prefix was broker-confirmed."""
        offset = self._acknowledgements.ready_offset(key)
        if offset is None:
            return
        try:
            self._commit_partition(key, offset)
        except self._consumer_errors as exc:
            self.last_discovery_stats["commit_failed_partitions"] += 1
            raise KafkaConsumerError(f"kafka ECA: acknowledgement commit failed: {exc}") from exc
        self._acknowledgements.committed(key, offset)

    def _read_batch(self) -> None:
        """Read until max_messages or broker end offsets, within one time budget."""
        deadline = time.monotonic() + self._discovery_timeout_seconds
        while self.last_discovery_stats["consumed"] < self._max_messages:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise KafkaConsumerError("kafka ECA: discovery timed out waiting for assignment or unread records")
            message = self._consumer.poll(min(self._poll_timeout_seconds, remaining))
            if message is None:
                if self._is_drained(deadline):
                    return
                continue
            error = message.error()
            if error is None:
                self._accept_record(message)
            elif error.name() == "_PARTITION_EOF":
                self._end_offsets[(message.topic(), message.partition())] = message.offset()
            else:
                self._metrics.consumer_error(error.name())
                raise KafkaConsumerError(f"kafka ECA: consumer error: {error}")

    def _is_drained(self, deadline: float) -> bool:
        """An empty poll is complete only when every assigned partition is at EOF."""
        assigned = self._consumer.assignment()
        if not assigned:
            return False
        positions = self._consumer.position(assigned)
        for position in positions:
            if position.error is not None:
                raise KafkaConsumerError(f"kafka ECA: position lookup failed: {position.error}")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            low, high = self._consumer.get_watermark_offsets(position, timeout=remaining, cached=False)
            key = (position.topic, position.partition)
            if low < high and max(position.offset, self._end_offsets.get(key, -1)) < high:
                return False
        return len(positions) == len(assigned)

    def _accept_record(self, message: Message) -> None:
        """Record a bounded-discovery offset and its successfully decoded context."""
        key = (message.topic(), message.partition())
        batch = self._pending.setdefault(key, _PartitionBatch(message.offset() + 1))
        batch.offset = message.offset() + 1
        decoded = self._decode_record(message)
        if decoded is not None:
            batch.contexts.append(decoded[0])

    def _decode_record(self, message: Message) -> tuple[KafkaExecutionContext, dict] | None:
        """Share payload validation and skip accounting across both lifecycles."""
        key = (message.topic(), message.partition())
        self.last_discovery_stats["consumed"] += 1
        self._metrics.consumed(key)
        try:
            event_id, event_type, data, subject, source, event = _read_cloudevent(message.value(), message.headers())
            if self._event_types and event_type not in self._event_types:
                self.last_discovery_stats["filtered"] += 1
                self._metrics.skipped(key, SkipReason.FILTERED)
                self._record_filtered_type(event_type)
                return
            context = _context_from_data(
                data,
                event_id=event_id,
                event_source=source,
                default_scheduler=self._scheduler,
                workload_type=self._workload_type,
                event_subject=subject,
            )
        except EventError as exc:
            self.last_discovery_stats["malformed"] += 1
            self._metrics.skipped(key, SkipReason.MALFORMED)
            logger.warning(f"kafka ECA: skipping {key}@{message.offset()}: {exc}")
            return
        self.last_discovery_stats["accepted"] += 1
        self._metrics.accepted(key)
        return context, event

    def _record_filtered_type(self, event_type: str) -> None:
        """Surface stream mismatches without retaining unlimited distinct types."""
        counts = self.last_unmatched_event_types
        if self._mode == "streaming" and event_type not in counts and len(counts) >= _MAX_UNMATCHED_EVENT_TYPES:
            event_type = "<other>"
        counts[event_type] = counts.get(event_type, 0) + 1
        if self._mode == "streaming" and counts[event_type] == 1:
            logger.warning(f"kafka ECA: filtered event type {event_type!r}; check event_types")

    def _commit_partition(self, key: PartitionKey, offset: int) -> None:
        """Commit one partition and require an explicit successful native result."""
        try:
            results = self._consumer.commit(offsets=[self._topic_partition(*key, offset)], asynchronous=False)
            if not results or any(tp.error is not None for tp in results):
                raise KafkaConsumerError("commit returned no successful result")
        except self._consumer_errors as exc:
            self._metrics.commit_failed(key, type(exc).__name__)
            raise
        self._metrics.committed(key, offset)

    def _commit_batch(self) -> list[CommittedContext]:
        """Commit one partition per call so earlier successes remain returnable.

        Mixed-partition commits may partially succeed and then raise. Stop at
        the first failure, close the consumer, and leave remaining work to a
        new adapter. A failed commit's broker outcome may still be uncertain.
        """
        contexts: list[CommittedContext] = []
        for key, batch in sorted(self._pending.items()):
            try:
                self._commit_partition(key, batch.offset)
            except self._consumer_errors as exc:
                return self._commit_failed(contexts, exc)
            contexts.extend((key, context) for context in batch.contexts)
        return contexts

    def _commit_failed(self, contexts: list[CommittedContext], error: Exception) -> list[CommittedContext]:
        """Report partial commits without discarding contexts already acknowledged."""
        self.discovery_incomplete = True
        self.last_discovery_stats["commit_failed_partitions"] = 1
        if not contexts:
            raise KafkaConsumerError(f"kafka ECA: offset commit failed: {error}") from error
        logger.warning(f"kafka ECA: offset commit failed: {error}; returning the committed subset")
        return contexts

    def _close_after_discovery(self) -> None:
        """Report close failures without hiding read errors or committed contexts."""
        try:
            self.close()
        except self._consumer_errors as exc:
            self.discovery_incomplete = True
            logger.warning(f"kafka ECA: consumer close failed: {exc}")

    def _on_revoke(self, consumer: Consumer, partitions: list[Any]) -> None:
        """Release partitions that the group moved to another member."""
        self._metrics.partitions_changed(PartitionChange.REVOKED, _keys(partitions))
        self._release(partitions)

    def _on_lost(self, consumer: Consumer, partitions: list[Any]) -> None:
        """Release partitions whose ownership ended without a clean revocation."""
        self._metrics.partitions_changed(PartitionChange.LOST, _keys(partitions))
        self._release(partitions)

    def _release(self, partitions: list[Any]) -> None:
        """Drop revoked/lost records without committing; their next owner replays."""
        for partition in partitions:
            key = (partition.topic, partition.partition)
            dropped = self._pending.pop(key, None) is not None
            if self._acknowledgements.release(key) or dropped:
                self.last_discovery_stats["dropped_partitions"] += 1
            self._end_offsets.pop(key, None)

    def _dedupe(self, contexts: list[CommittedContext]) -> list[KafkaExecutionContext]:
        """Drop repeated (source, id) pairs, then keep the latest event per attempt.

        Committed contexts arrive in partition order, then increasing offsets.
        Replacing a dict value preserves the attempt's first-seen output order.
        """
        seen_events: set[tuple[str, str]] = set()
        unique: dict[tuple[str, str, str], CommittedContext] = {}
        for partition, context in contexts:
            event_key = (context["event_source"], context["event_id"])
            if event_key in seen_events:
                self.last_discovery_stats["redeliveries"] += 1
                continue
            seen_events.add(event_key)
            key = (context["scheduler"], context["job_id"], context["attempt_id"])
            previous = unique.get(key)
            if previous is not None:
                self.last_discovery_stats["superseded"] += 1
                if previous[0] != partition:
                    logger.warning(
                        f"kafka ECA: attempt {key} spans partitions {previous[0]} and {partition}; "
                        "keeping the last event in commit order; check the producer's message key"
                    )
            unique[key] = (partition, context)
        return [context for _, context in unique.values()]

    def discover_by_ids(self, ids: list[str]) -> list[KafkaExecutionContext]:
        """Kafka is a completion stream, not a scheduler job index."""
        raise NotImplementedError("kafka ECA cannot look up jobs by id; consume the topic without ids")

    def discover_by_time_range(
        self, start: datetime, end: datetime, nodelist: list[str] | None = None
    ) -> list[KafkaExecutionContext]:
        """Kafka completion events do not support scheduler time-range queries."""
        raise NotImplementedError("kafka ECA does not scan time ranges; consume the topic without start_time")

    def close(self) -> None:
        """Leave the group once; a closed adapter cannot be reused."""
        self._closed = True
        self._acknowledgements.clear()
        self._metrics.close()
        if self._close_consumer is not None:
            self._close_consumer()


def _keys(partitions: list[Any]) -> list[PartitionKey]:
    """Return the topic and partition of each native TopicPartition."""
    return [(partition.topic, partition.partition) for partition in partitions]


def _known_offset(offset: int) -> int | None:
    """Treat librdkafka's negative logical offsets, such as OFFSET_INVALID, as unknown."""
    return offset if offset >= 0 else None


def _weak(method: Callable[..., None]) -> Callable[..., None]:
    """Avoid a callback reference cycle so finalization can close the consumer."""
    ref = weakref.WeakMethod(method)

    def call(*args: Any) -> None:
        """Forward the callback only while its adapter is alive."""
        target = ref()
        if target is not None:
            target(*args)

    return call
