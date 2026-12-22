# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Poll one scheduler scope and hand each scan to its commit function."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from threading import TIMEOUT_MAX, Event
from typing import Generic, Protocol, TypeVar

from loguru import logger

from attribution_blueprint.types import assert_aware

_Attempt = TypeVar("_Attempt")
_Observation = TypeVar("_Observation")


@dataclass(frozen=True)
class DiscoveryBatch(Generic[_Attempt, _Observation]):
    """A scan can observe active workloads before any attempts have ended."""

    attempts: tuple[_Attempt, ...]
    observations: tuple[_Observation, ...]
    complete: bool


class PollingSource(Protocol[_Attempt, _Observation]):
    """A single scheduler scope with exclusive access to its discovery state."""

    def scan(self, start: datetime, end: datetime) -> DiscoveryBatch[_Attempt, _Observation]:
        """Return attempts ending in [start, end) and observations made during the read."""
        ...


class Poller(Generic[_Attempt, _Observation]):
    """Run serial scans with an optional overlap for late scheduler events.

    The caller supplies the earliest allowed start and, on restart, the last
    committed checkpoint for this source. The commit function must atomically
    save the batch and supplied checkpoint, even on observation-only scans.
    It must tolerate repeated attempts from overlap, partial scans and retries.
    """

    def __init__(
        self,
        *,
        source: PollingSource[_Attempt, _Observation],
        commit: Callable[[DiscoveryBatch[_Attempt, _Observation], datetime], None],
        start: datetime,
        interval: timedelta,
        overlap: timedelta = timedelta(0),
        checkpoint: datetime | None = None,
    ) -> None:
        if not 0 < interval.total_seconds() <= TIMEOUT_MAX:
            raise ValueError("interval must be positive and within the platform wait limit")
        if overlap < timedelta(0):
            raise ValueError("overlap must be nonnegative")
        self._start = assert_aware(start, "start").astimezone(UTC)
        self._checkpoint = self._start if checkpoint is None else assert_aware(checkpoint, "checkpoint").astimezone(UTC)
        if self._checkpoint < self._start:
            raise ValueError("checkpoint precedes start")
        self._source = source
        self._commit = commit
        self._interval = interval.total_seconds()
        self._overlap = overlap
        self._pending: tuple[DiscoveryBatch[_Attempt, _Observation], datetime] | None = None

    @property
    def checkpoint(self) -> datetime:
        """Exclusive UTC end of the latest complete, committed window."""
        return self._checkpoint

    def _write(self, batch: DiscoveryBatch[_Attempt, _Observation], checkpoint: datetime) -> None:
        # A failed write must retain the original snapshot. Live observations
        # may disappear from the scheduler before the next scan.
        self._pending = batch, checkpoint
        self._commit(batch, checkpoint)
        self._checkpoint = checkpoint
        self._pending = None

    def poll_once(self, end: datetime, *, stop: Event | None = None) -> None:
        """Retry a pending write, then scan up to the caller's fixed cutoff."""
        self._poll(end=assert_aware(end, "end").astimezone(UTC), stop=stop)

    def _poll(self, *, end: datetime | None, stop: Event | None) -> None:
        if self._pending is not None:
            self._write(*self._pending)
        if stop is not None and stop.is_set():
            return
        # Live discovery must include jobs submitted while the write was retrying.
        if end is None:
            end = datetime.now(UTC)
        if end <= self._checkpoint:
            return
        start = self._checkpoint - min(self._overlap, self._checkpoint - self._start)
        batch = self._source.scan(start, end)
        self._write(batch, end if batch.complete else self._checkpoint)

    def run(self, stop: Event, *, retry_on: tuple[type[Exception], ...] = ()) -> None:
        """Poll immediately, then wait between scans. Only retry explicitly selected errors."""
        while not stop.is_set():
            try:
                self._poll(end=None, stop=stop)
            except retry_on as error:
                # Exception messages and traceback locals may contain workload data.
                stage = "write" if self._pending is not None else "scan"
                logger.warning(
                    "Polling {} failed at checkpoint {} ({}), retrying", stage, self._checkpoint, type(error).__name__
                )
            if stop.wait(self._interval):
                break
