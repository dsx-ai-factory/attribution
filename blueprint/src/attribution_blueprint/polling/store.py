# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Persist polling progress and delivery work together on a local SQLite volume."""

import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Generic, TypeVar

from pydantic import TypeAdapter

from attribution_blueprint.exceptions import BlueprintComponentError
from attribution_blueprint.types import assert_aware

from .runner import DiscoveryBatch

_Attempt = TypeVar("_Attempt")
_Observation = TypeVar("_Observation")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS poll_checkpoint (
    scope TEXT PRIMARY KEY,
    through_utc TEXT NOT NULL,
    incomplete INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS poll_observation (
    scope TEXT NOT NULL,
    workload TEXT NOT NULL CHECK(length(trim(workload)) > 0),
    snapshot BLOB NOT NULL,
    PRIMARY KEY (scope, workload, snapshot)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS poll_outbox (
    sequence INTEGER PRIMARY KEY,
    scope TEXT NOT NULL,
    execution_id TEXT NOT NULL CHECK(length(trim(execution_id)) > 0),
    attempt BLOB NOT NULL,
    event BLOB,
    delivered INTEGER NOT NULL DEFAULT 0,
    UNIQUE (scope, execution_id)
);
CREATE INDEX IF NOT EXISTS poll_pending ON poll_outbox(scope, sequence) WHERE delivered = 0;
"""


class PollingStateError(BlueprintComponentError):
    """The polling store rejected its configuration or a state operation."""


@dataclass(frozen=True)
class PendingAttempt(Generic[_Attempt]):
    """A closed attempt, with frozen event bytes once ready for delivery."""

    sequence: int
    execution_id: str
    run: _Attempt
    event: bytes | None


class SQLitePollingStore(Generic[_Attempt, _Observation]):
    """Durable state for one serial poller and publisher per source scope.

    Use a dedicated database on a persistent local volume. Supply checkpoint()
    and commit to Poller. Observations and delivered IDs survive restarts and
    overlapping reads. A pending attempt can wait for placement independently
    of discovery. No scheduler or network calls run inside the transaction.
    """

    def __init__(
        self,
        path: Path,
        *,
        scope: str,
        attempt_type: type[_Attempt],
        observation_type: type[_Observation],
        execution_id: Callable[[_Attempt], str],
        observation_key: Callable[[_Observation], str],
    ) -> None:
        """Open or create the SQLite database and initialize polling tables for the given scope."""
        if not scope.strip() or str(path) in ("", ":memory:"):
            raise PollingStateError("A polling scope and persistent SQLite path are required")
        self._scope = scope
        self._path = Path(path).absolute()
        self._attempt = TypeAdapter(attempt_type)
        self._observation = TypeAdapter(observation_type)
        self._execution_id = execution_id
        self._observation_key = observation_key
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with self._connection() as db:
            db.execute("PRAGMA journal_mode = WAL")
            db.executescript(_SCHEMA)

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self._path)
        try:
            db.execute("PRAGMA synchronous = FULL")
            with db:
                yield db
        finally:
            db.close()

    def checkpoint(self) -> datetime | None:
        """Return the exclusive UTC resume boundary for this scope."""
        with self._connection() as db:
            row = db.execute("SELECT through_utc FROM poll_checkpoint WHERE scope = ?", (self._scope,)).fetchone()
        return datetime.fromisoformat(row[0]) if row else None

    def discovery_incomplete(self) -> bool:
        """Expose a held checkpoint across restarts without skipping unresolved history."""
        with self._connection() as db:
            row = db.execute("SELECT incomplete FROM poll_checkpoint WHERE scope = ?", (self._scope,)).fetchone()
        return bool(row and row[0])

    def commit(self, batch: DiscoveryBatch[_Attempt, _Observation], checkpoint: datetime) -> None:
        """Save the whole scan or roll it back. The first snapshot of each execution wins."""
        boundary = assert_aware(checkpoint, "checkpoint").astimezone(UTC).isoformat(timespec="microseconds")
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            # On a first partial scan the poller supplies its initial lower bound.
            updated = db.execute(
                """INSERT INTO poll_checkpoint(scope, through_utc, incomplete) VALUES (?, ?, ?)
                   ON CONFLICT(scope) DO UPDATE SET through_utc = excluded.through_utc, incomplete = excluded.incomplete
                   WHERE excluded.through_utc = through_utc
                      OR (excluded.incomplete = 0 AND excluded.through_utc > through_utc)""",
                (self._scope, boundary, not batch.complete),
            )
            if not updated.rowcount:
                raise PollingStateError("Cannot regress a checkpoint or advance it on an incomplete scan")
            db.executemany(
                """INSERT INTO poll_observation(scope, workload, snapshot) VALUES (?, ?, ?)
                   ON CONFLICT(scope, workload, snapshot) DO NOTHING""",
                ((self._scope, self._observation_key(o), self._observation.dump_json(o)) for o in batch.observations),
            )
            db.executemany(
                """INSERT INTO poll_outbox(scope, execution_id, attempt) VALUES (?, ?, ?)
                   ON CONFLICT(scope, execution_id) DO NOTHING""",
                ((self._scope, self._execution_id(a), self._attempt.dump_json(a)) for a in batch.attempts),
            )

    def observations(self, workload: str) -> tuple[_Observation, ...]:
        """Load retained samples for one workload. The source selects the matching attempt."""
        with self._connection() as db:
            rows = db.execute(
                "SELECT snapshot FROM poll_observation WHERE scope = ? AND workload = ?", (self._scope, workload)
            )
            return tuple(self._observation.validate_json(row[0], strict=True) for row in rows)

    def pending(self, *, limit: int = 100, after: int = 0) -> list[PendingAttempt[_Attempt]]:
        """Page past unresolved attempts without acknowledging them. Restart each pass at zero."""
        if limit <= 0:
            raise PollingStateError("limit must be positive")
        with self._connection() as db:
            rows = db.execute(
                """SELECT sequence, execution_id, attempt, event FROM poll_outbox
                   WHERE scope = ? AND delivered = 0 AND sequence > ? ORDER BY sequence LIMIT ?""",
                (self._scope, after, limit),
            )
            return [
                PendingAttempt(seq, key, self._attempt.validate_json(raw, strict=True), event)
                for seq, key, raw, event in rows
            ]

    def prepare(self, execution_id: str, event: bytes) -> None:
        """Persist the exact event before sending. A retry must use identical bytes."""
        if not isinstance(event, bytes) or not event:
            raise PollingStateError("Expected nonempty event bytes")
        with self._connection() as db:
            updated = db.execute(
                """UPDATE poll_outbox SET event = ? WHERE scope = ? AND execution_id = ?
                   AND delivered = 0 AND (event IS NULL OR event = ?)""",
                (event, self._scope, execution_id, event),
            )
            if not updated.rowcount:
                raise PollingStateError("Expected a pending execution with no event or the same event")

    def acknowledge(self, execution_id: str, event: bytes) -> None:
        """Mark only the confirmed event delivered. Keep its ID to suppress rediscovery."""
        with self._connection() as db:
            updated = db.execute(
                "UPDATE poll_outbox SET delivered = 1 WHERE scope = ? AND execution_id = ? AND event = ?",
                (self._scope, execution_id, event),
            )
            if not updated.rowcount:
                raise PollingStateError("Acknowledgement does not match a prepared event")
