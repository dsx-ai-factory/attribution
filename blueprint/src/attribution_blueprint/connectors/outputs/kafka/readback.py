# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Find a result that the Kafka output wrote by reading its topic from the time of the write.

A lookup never produces and never commits. Each one uses a new consumer with its
own group ID and automatic commits off, assigns every partition of the topic at
the first offset written at or after the start of the lookup window, reads to
the end of each partition within a bounded number of messages and a bounded
time, and closes the consumer before it returns.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, NamedTuple, Protocol

from attribution_blueprint.connectors.outputs.kafka.connector import KafkaOutputError

CLOCK_SKEW = timedelta(minutes=1)
DEFAULT_READ_BACK_MAX_MESSAGES = 10_000
DEFAULT_READ_BACK_TIMEOUT_SECONDS = 30.0
MS_PER_S = 10**3
_POLL_SECONDS = 1.0
_PARTITION_EOF = "_PARTITION_EOF"
# The output writes a missing attempt as "0".
_NO_ATTEMPT = "0"


class KafkaConsumer(Protocol):
    """The native consumer operations a lookup needs."""

    def list_topics(self, topic: str, timeout: float) -> Any: ...

    def offsets_for_times(self, partitions: list, timeout: float) -> list: ...

    def assign(self, partitions: list) -> None: ...

    def poll(self, timeout: float) -> Any: ...

    def close(self) -> None: ...


class KafkaReadBackError(KafkaOutputError):
    """The topic could not be read far enough to find a result or to rule it out."""


@dataclass(frozen=True)
class ResultIdentity:
    """The attempt that a result names, as the read-back is asked for it."""

    job_id: str
    attempt_id: str
    scheduler: str

    def named_by(self, data: Mapping[str, object]) -> bool:
        """Whether the result event ``data`` is for this attempt.

        The output writes a missing attempt as ``"0"`` and a missing scheduler as null.
        """
        return (
            str(data.get("job_id")) == self.job_id
            and str(data.get("attempt_id") or _NO_ATTEMPT) == (self.attempt_id or _NO_ATTEMPT)
            and str(data.get("scheduler") or "") == self.scheduler
        )


class _Result(NamedTuple):
    data: Mapping[str, object]
    time: datetime


class _Deadline:
    """The time left for one lookup."""

    def __init__(self, seconds: float) -> None:
        self._end = time.monotonic() + seconds
        self._seconds = seconds

    def remaining(self) -> float:
        """Seconds left; raise once none are."""
        left = self._end - time.monotonic()
        if left <= 0:
            raise KafkaReadBackError(f"output.kafka read-back did not reach the end of the topic in {self._seconds}s")
        return left


class _TopicScan:
    """One bounded read of a topic, from a point in time to the end of each partition."""

    def __init__(
        self,
        consumer: KafkaConsumer,
        *,
        topic: str,
        topic_partition: Callable[[str, int, int], Any],
        max_messages: int,
        deadline: _Deadline,
    ) -> None:
        self._consumer = consumer
        self._topic = topic
        self._topic_partition = topic_partition
        self._max_messages = max_messages
        self._deadline = deadline

    def values(self, since: datetime) -> Iterator[bytes | None]:
        """Yield the value of each message written at or after ``since``, until every partition ends."""
        pending = self._assign(since)
        read = 0
        while pending:
            message = self._consumer.poll(min(_POLL_SECONDS, self._deadline.remaining()))
            if message is None:
                continue
            error = message.error()
            if error is not None and error.name() == _PARTITION_EOF:
                pending.discard(message.partition())
                continue
            if error is not None:
                raise KafkaReadBackError(f"output.kafka read-back consumer error: {error}")
            if read == self._max_messages:
                raise KafkaReadBackError(f"output.kafka read-back read {read} messages without reaching the end")
            read += 1
            yield message.value()

    def _assign(self, since: datetime) -> set[int]:
        """Assign each partition at its first offset written at or after ``since``; return those with one."""
        at = int(since.timestamp() * MS_PER_S)
        wanted = [self._topic_partition(self._topic, partition, at) for partition in self._partitions()]
        starts = list(self._consumer.offsets_for_times(wanted, timeout=self._deadline.remaining()))
        for found in starts:
            if found.error is not None:
                raise KafkaReadBackError(f"output.kafka read-back offset lookup failed: {found.error}")
        # A negative offset means that no message was written at or after the time.
        starts = [found for found in starts if found.offset >= 0]
        if starts:
            self._consumer.assign(starts)
        return {found.partition for found in starts}

    def _partitions(self) -> list[int]:
        topics = self._consumer.list_topics(self._topic, timeout=self._deadline.remaining()).topics
        metadata = topics.get(self._topic)
        if metadata is None or metadata.error is not None:
            reason = "not found" if metadata is None else metadata.error
            raise KafkaReadBackError(f"output.kafka read-back cannot read topic {self._topic}: {reason}")
        return sorted(metadata.partitions)


class KafkaReadBack:
    """Look results up in the output's topic, with a new read-only consumer for each lookup."""

    def __init__(
        self,
        *,
        consumer_factory: Callable[[], KafkaConsumer],
        topic_partition: Callable[[str, int, int], Any],
        topic: str,
        event_type: str,
        delivery_timeout_seconds: float,
        max_messages: int = DEFAULT_READ_BACK_MAX_MESSAGES,
        timeout_seconds: float = DEFAULT_READ_BACK_TIMEOUT_SECONDS,
    ) -> None:
        """Keep how to open a consumer and the limits of each lookup.

        Args:
            consumer_factory: Opens a new consumer with its own group ID and automatic commits off.
            topic_partition: Builds a native ``TopicPartition`` from a topic, partition and offset.
            topic: The output's topic.
            event_type: The CloudEvent type of the output's results; other messages are skipped.
            delivery_timeout_seconds: The output's delivery timeout. A result is produced before it is
                acknowledged, by up to this time.
            max_messages: The most messages one lookup reads.
            timeout_seconds: The longest one lookup takes.
        """
        self._consumer_factory = consumer_factory
        self._topic_partition = topic_partition
        self._topic = topic
        self._event_type = event_type
        self._allowance = CLOCK_SKEW + timedelta(seconds=delivery_timeout_seconds)
        self._max_messages = max_messages
        self._timeout = timeout_seconds

    def read_back(self, job_id: str, attempt_id: str, scheduler: str, written_at: datetime) -> str:
        """Check that a result this output acknowledged is in its topic, without producing or committing.

        Args:
            job_id: Job ID, as the result names it.
            attempt_id: Attempt ID, empty when the context has none.
            scheduler: Scheduler type, empty when the context has none.
            written_at: When the write was acknowledged.

        Returns:
            ``verified`` when a result for the attempt was produced at or after ``written_at``, less the
            delivery timeout and a minute for clock differences; ``mismatch`` when the messages read hold only
            older results for it; ``not_found`` when they hold none.

        Raises:
            KafkaReadBackError: The topic could not be read to its end within the lookup's limits.
        """
        since = written_at - self._allowance
        consumer = self._consumer_factory()
        try:
            scan = _TopicScan(
                consumer,
                topic=self._topic,
                topic_partition=self._topic_partition,
                max_messages=self._max_messages,
                deadline=_Deadline(self._timeout),
            )
            return self._result(ResultIdentity(job_id, attempt_id, scheduler), since, scan.values(since))
        finally:
            consumer.close()

    def _result(self, identity: ResultIdentity, since: datetime, values: Iterator[bytes | None]) -> str:
        older = False
        for value in values:
            result = self._parse(value)
            if result is None or not identity.named_by(result.data):
                continue
            if result.time >= since:
                return "verified"
            older = True
        return "mismatch" if older else "not_found"

    def _parse(self, value: bytes | None) -> _Result | None:
        """The result event in a message value, or None for a message that is not one of this output's results."""
        if value is None:
            return None
        try:
            event = json.loads(value)
            if not isinstance(event, dict) or event.get("type") != self._event_type:
                return None
            data, produced = event.get("data"), datetime.fromisoformat(str(event.get("time")))
        except ValueError:
            return None
        if not isinstance(data, dict) or produced.tzinfo is None:
            return None
        return _Result(data, produced)
