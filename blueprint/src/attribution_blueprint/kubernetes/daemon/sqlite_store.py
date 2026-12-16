# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime
from pathlib import Path

from attribution_blueprint.kubernetes.daemon.models import (
    CoverageGap,
    CoverageGapReason,
    OwnerReference,
    PlacementRecord,
    ResourceSnapshot,
    WatchCoverage,
)
from attribution_blueprint.kubernetes.daemon.store import (
    CaptureResult,
    CreateResult,
    PlacementConflictError,
    SnapshotAppendResult,
    SnapshotConflictError,
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS placement_record (
    pod_uid TEXT PRIMARY KEY,
    namespace TEXT NOT NULL,
    pod_name TEXT NOT NULL,
    node_name TEXT NOT NULL,
    node_failure_reason TEXT,
    raw_json TEXT NOT NULL,
    observed_at TEXT NOT NULL,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS placement_resource (
    pod_uid TEXT NOT NULL,
    namespace TEXT NOT NULL,
    resource_uid TEXT NOT NULL,
    PRIMARY KEY(pod_uid, resource_uid),
    FOREIGN KEY(pod_uid) REFERENCES placement_record(pod_uid) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS placement_resource_identity
    ON placement_resource(namespace, resource_uid);
CREATE TABLE IF NOT EXISTS placement_deletion (
    pod_uid TEXT PRIMARY KEY,
    deleted_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY(pod_uid) REFERENCES placement_record(pod_uid) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS placement_deletion_expiration
    ON placement_deletion(deleted_at);
CREATE TABLE IF NOT EXISTS resource_snapshot (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    cluster_id TEXT NOT NULL,
    api_version TEXT NOT NULL,
    kind TEXT NOT NULL,
    namespace TEXT NOT NULL,
    name TEXT NOT NULL,
    uid TEXT NOT NULL,
    resource_version TEXT NOT NULL,
    event_type TEXT NOT NULL,
    observed_at TEXT NOT NULL,
    source_timestamp TEXT,
    owner_references_json TEXT NOT NULL,
    selected_metadata_json TEXT,
    status_json TEXT,
    UNIQUE(cluster_id, api_version, kind, uid, resource_version)
);
CREATE INDEX IF NOT EXISTS resource_snapshot_identity
    ON resource_snapshot(cluster_id, namespace, uid, id);
CREATE INDEX IF NOT EXISTS resource_snapshot_kind
    ON resource_snapshot(cluster_id, namespace, kind, id);
CREATE TABLE IF NOT EXISTS snapshot_owner_reference (
    snapshot_id INTEGER NOT NULL,
    owner_uid TEXT NOT NULL,
    controller INTEGER NOT NULL,
    PRIMARY KEY(snapshot_id, owner_uid),
    FOREIGN KEY(snapshot_id) REFERENCES resource_snapshot(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS snapshot_owner_identity
    ON snapshot_owner_reference(owner_uid, snapshot_id);
CREATE TABLE IF NOT EXISTS watch_coverage (
    cluster_id TEXT NOT NULL,
    namespace TEXT NOT NULL,
    source_name TEXT NOT NULL,
    api_version TEXT NOT NULL,
    kind TEXT NOT NULL,
    coverage_started_at TEXT NOT NULL,
    resource_version TEXT NOT NULL,
    checkpointed_at TEXT NOT NULL,
    PRIMARY KEY(cluster_id, namespace, source_name)
);
CREATE TABLE IF NOT EXISTS coverage_gap (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    cluster_id TEXT NOT NULL,
    namespace TEXT NOT NULL,
    source_name TEXT NOT NULL,
    api_version TEXT NOT NULL,
    kind TEXT NOT NULL,
    reason TEXT NOT NULL,
    start_resource_version TEXT NOT NULL,
    started_at TEXT NOT NULL,
    detected_at TEXT NOT NULL,
    end_resource_version TEXT,
    recovered_at TEXT
);
CREATE INDEX IF NOT EXISTS coverage_gap_scope
    ON coverage_gap(cluster_id, namespace, detected_at);
"""


def _failure_evidence_rank(reason: str | None) -> int:
    if not reason:
        return 0
    if reason.startswith("ExitCode:"):
        return 1
    return 2


class SQLitePlacementStore:
    """Scheduler-neutral placement view backed by a persistent SQLite file."""

    def __init__(self, path: str, *, timeout_seconds: float = 30.0, retention_days: int = 30):
        if not path:
            raise ValueError("SQLite placement path must not be empty")
        if timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive")
        if isinstance(retention_days, bool) or not isinstance(retention_days, int) or retention_days <= 0:
            raise ValueError("retention_days must be a positive integer")
        self.path = path
        self.timeout_seconds = timeout_seconds
        self.retention_days = retention_days
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        with self._connection() as connection:
            self._reject_legacy_schema(connection)
            connection.executescript(_SCHEMA)
            self._migrate_coverage_gap_schema(connection)
            connection.execute("PRAGMA user_version = 5")
            self._prune_expired(connection)

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=self.timeout_seconds)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute(f"PRAGMA busy_timeout = {int(self.timeout_seconds * 1000)}")
        connection.execute("PRAGMA journal_mode = WAL")
        connection.execute("PRAGMA synchronous = FULL")
        return connection

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        connection = self._connect()
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def create(self, record: PlacementRecord) -> CreateResult:
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            return self._create(connection, record)

    def get_by_pod_uid(self, pod_uid: str) -> PlacementRecord | None:
        with self._connection() as connection:
            row = connection.execute(
                "SELECT raw_json FROM placement_record WHERE pod_uid = ?",
                (pod_uid,),
            ).fetchone()
        return PlacementRecord.from_resource(json.loads(row["raw_json"])) if row else None

    def list_for_resource(self, namespace: str, resource_uid: str) -> list[PlacementRecord]:
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT record.raw_json
                FROM placement_record AS record
                JOIN placement_resource AS resource USING (pod_uid)
                WHERE resource.namespace = ?
                  AND resource.resource_uid = ?
                ORDER BY record.pod_uid
                """,
                (namespace, resource_uid),
            ).fetchall()
        return [PlacementRecord.from_resource(json.loads(row["raw_json"])) for row in rows]

    def mark_deleted(self, pod_uid: str) -> None:
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """
                INSERT INTO placement_deletion(pod_uid)
                SELECT pod_uid FROM placement_record WHERE pod_uid = ?
                ON CONFLICT(pod_uid) DO NOTHING
                """,
                (pod_uid,),
            )

    def reconcile_active_pods(
        self,
        namespace: str,
        active_pod_uids: set[str],
    ) -> None:
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "CREATE TEMP TABLE active_pod_uid(pod_uid TEXT PRIMARY KEY) WITHOUT ROWID"
            )
            connection.executemany(
                "INSERT INTO active_pod_uid(pod_uid) VALUES (?)",
                [(pod_uid,) for pod_uid in active_pod_uids],
            )
            connection.execute(
                """
                INSERT INTO placement_deletion(pod_uid)
                SELECT record.pod_uid
                FROM placement_record AS record
                LEFT JOIN active_pod_uid AS active USING (pod_uid)
                WHERE record.namespace = ? AND active.pod_uid IS NULL
                ON CONFLICT(pod_uid) DO NOTHING
                """,
                (namespace,),
            )

    def capture_snapshot(
        self,
        snapshot: ResourceSnapshot,
        *,
        source_name: str,
        placement: PlacementRecord | None,
        advance_checkpoint: bool,
        mark_deleted: bool = False,
    ) -> CaptureResult:
        if mark_deleted and placement is None:
            raise ValueError("mark_deleted requires a placement")
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            snapshot_result = self._append_snapshot(connection, snapshot)
            placement_result = self._create(connection, placement) if placement is not None else None
            if mark_deleted:
                connection.execute(
                    """
                    INSERT INTO placement_deletion(pod_uid)
                    VALUES (?)
                    ON CONFLICT(pod_uid) DO NOTHING
                    """,
                    (placement.pod_uid,),
                )
            if advance_checkpoint:
                self._mark_watch_checkpoint(
                    connection,
                    cluster_id=snapshot.cluster_id,
                    namespace=snapshot.namespace,
                    source_name=source_name,
                    resource_version=snapshot.resource_version,
                    checkpointed_at=snapshot.observed_at,
                )
            return CaptureResult(snapshot_result, placement_result)

    def list_snapshots_for_uid(
        self,
        cluster_id: str,
        namespace: str,
        uid: str,
    ) -> list[ResourceSnapshot]:
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT *
                FROM resource_snapshot
                WHERE cluster_id = ? AND namespace = ? AND uid = ?
                ORDER BY id
                """,
                (cluster_id, namespace, uid),
            ).fetchall()
        return [_snapshot_from_row(row) for row in rows]

    def list_snapshots_for_owner(
        self,
        cluster_id: str,
        namespace: str,
        owner_uid: str,
    ) -> list[ResourceSnapshot]:
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT snapshot.*
                FROM resource_snapshot AS snapshot
                JOIN snapshot_owner_reference AS owner
                  ON owner.snapshot_id = snapshot.id
                WHERE snapshot.cluster_id = ?
                  AND snapshot.namespace = ?
                  AND owner.owner_uid = ?
                ORDER BY snapshot.id
                """,
                (cluster_id, namespace, owner_uid),
            ).fetchall()
        return [_snapshot_from_row(row) for row in rows]

    def list_latest_snapshots_for_kind(
        self,
        cluster_id: str,
        namespace: str,
        kind: str,
    ) -> list[ResourceSnapshot]:
        with self._connection() as connection:
            rows = connection.execute(
                """
                WITH latest AS (
                    SELECT uid, MAX(id) AS snapshot_id
                    FROM resource_snapshot
                    WHERE cluster_id = ? AND namespace = ? AND kind = ?
                    GROUP BY uid
                )
                SELECT snapshot.*
                FROM resource_snapshot AS snapshot
                JOIN latest ON latest.snapshot_id = snapshot.id
                ORDER BY snapshot.id
                """,
                (cluster_id, namespace, kind),
            ).fetchall()
        return [_snapshot_from_row(row) for row in rows]

    def list_history_controller_uids(
        self,
        cluster_id: str,
        namespace: str,
        kind: str,
        *,
        name: str | None = None,
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> list[str]:
        """Select conservative controller candidates for complete histories.

        ``end`` is intentionally not used to exclude candidates because the
        latest retained projection cannot prove an execution began after it.
        Exact overlap remains the reconstruction layer's responsibility.
        """
        del end
        grouped: dict[str, list[ResourceSnapshot]] = {}
        for candidate in self.list_latest_snapshots_for_kind(
            cluster_id,
            namespace,
            kind,
        ):
            if name is not None and candidate.name != name:
                continue
            controllers = [
                owner.uid
                for owner in candidate.owner_references
                if owner.controller
            ]
            owners = [
                owner.uid
                for owner in candidate.owner_references
            ]
            controller_uid = (
                controllers[0]
                if len(controllers) == 1
                else owners[0]
                if len(owners) == 1
                else candidate.uid
            )
            grouped.setdefault(controller_uid, []).append(candidate)
        return [
            controller_uid
            for controller_uid in sorted(grouped)
            if any(
                _history_candidate_may_overlap(candidate, start)
                for candidate in grouped[controller_uid]
            )
        ]

    def list_snapshots_for_controller(
        self,
        cluster_id: str,
        namespace: str,
        controller_uid: str,
    ) -> list[ResourceSnapshot]:
        with self._connection() as connection:
            # A Workload owned by two Pods, neither a controller, is reached from one Pod: also add its other owner.
            rows = connection.execute(
                """
                WITH RECURSIVE related(uid) AS (
                    SELECT ?
                    UNION
                    SELECT snapshot.uid
                    FROM resource_snapshot AS snapshot
                    JOIN snapshot_owner_reference AS owner
                      ON owner.snapshot_id = snapshot.id
                    JOIN related
                      ON related.uid = owner.owner_uid
                    WHERE snapshot.cluster_id = ?
                      AND snapshot.namespace = ?
                ),
                related_with_owners(uid) AS (
                    SELECT uid
                    FROM related
                    UNION
                    SELECT owner.owner_uid
                    FROM resource_snapshot AS snapshot
                    JOIN snapshot_owner_reference AS owner
                      ON owner.snapshot_id = snapshot.id
                    JOIN related USING (uid)
                    WHERE snapshot.cluster_id = ?
                      AND snapshot.namespace = ?
                      AND owner.controller = 0
                )
                SELECT snapshot.*
                FROM resource_snapshot AS snapshot
                JOIN related_with_owners USING (uid)
                WHERE snapshot.cluster_id = ?
                  AND snapshot.namespace = ?
                ORDER BY snapshot.id
                """,
                (
                    controller_uid,
                    cluster_id,
                    namespace,
                    cluster_id,
                    namespace,
                    cluster_id,
                    namespace,
                ),
            ).fetchall()
        return [_snapshot_from_row(row) for row in rows]

    def get_watch_coverage(
        self,
        cluster_id: str,
        namespace: str,
        source_name: str,
    ) -> WatchCoverage | None:
        with self._connection() as connection:
            row = connection.execute(
                """
                SELECT *
                FROM watch_coverage
                WHERE cluster_id = ? AND namespace = ? AND source_name = ?
                """,
                (cluster_id, namespace, source_name),
            ).fetchone()
        return _watch_coverage_from_row(row) if row else None

    def list_watch_coverages(
        self,
        cluster_id: str,
        namespace: str,
    ) -> list[WatchCoverage]:
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT *
                FROM watch_coverage
                WHERE cluster_id = ? AND namespace = ?
                ORDER BY source_name
                """,
                (cluster_id, namespace),
            ).fetchall()
        return [_watch_coverage_from_row(row) for row in rows]

    def begin_coverage_gap(
        self,
        *,
        cluster_id: str,
        namespace: str,
        source_name: str,
        api_version: str,
        kind: str,
        reason: CoverageGapReason,
        start_resource_version: str,
        started_at: str,
        detected_at: str,
    ) -> int:
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            existing = connection.execute(
                """
                SELECT id
                FROM coverage_gap
                WHERE cluster_id = ? AND namespace = ? AND source_name = ?
                  AND recovered_at IS NULL
                ORDER BY id DESC
                LIMIT 1
                """,
                (cluster_id, namespace, source_name),
            ).fetchone()
            if existing:
                return int(existing["id"])
            cursor = connection.execute(
                """
                INSERT INTO coverage_gap(
                    cluster_id, namespace, source_name, api_version, kind,
                    reason, start_resource_version, started_at, detected_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    cluster_id,
                    namespace,
                    source_name,
                    api_version,
                    kind,
                    reason,
                    start_resource_version,
                    started_at,
                    detected_at,
                ),
            )
            return int(cursor.lastrowid)

    def complete_watch_list(
        self,
        *,
        cluster_id: str,
        namespace: str,
        source_name: str,
        api_version: str,
        kind: str,
        resource_version: str,
        completed_at: str,
        gap_id: int | None,
        active_resource_uids: set[str] | None = None,
    ) -> None:
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if active_resource_uids is not None:
                self._mark_absent_resources(
                    connection,
                    cluster_id=cluster_id,
                    namespace=namespace,
                    api_version=api_version,
                    kind=kind,
                    active_resource_uids=active_resource_uids,
                    resource_version=resource_version,
                    observed_at=completed_at,
                )
            connection.execute(
                """
                INSERT INTO watch_coverage(
                    cluster_id, namespace, source_name, api_version, kind,
                    coverage_started_at, resource_version, checkpointed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(cluster_id, namespace, source_name) DO UPDATE SET
                    api_version = excluded.api_version,
                    kind = excluded.kind,
                    resource_version = excluded.resource_version,
                    checkpointed_at = excluded.checkpointed_at
                """,
                (
                    cluster_id,
                    namespace,
                    source_name,
                    api_version,
                    kind,
                    completed_at,
                    resource_version,
                    completed_at,
                ),
            )
            if gap_id is not None:
                cursor = connection.execute(
                    """
                    UPDATE coverage_gap
                    SET end_resource_version = ?, recovered_at = ?
                    WHERE id = ? AND cluster_id = ? AND namespace = ?
                      AND source_name = ? AND recovered_at IS NULL
                    """,
                    (
                        resource_version,
                        completed_at,
                        gap_id,
                        cluster_id,
                        namespace,
                        source_name,
                    ),
                )
                if cursor.rowcount != 1:
                    raise RuntimeError(f"coverage gap {gap_id} is missing or already completed")

    def _mark_absent_resources(
        self,
        connection: sqlite3.Connection,
        *,
        cluster_id: str,
        namespace: str,
        api_version: str,
        kind: str,
        active_resource_uids: set[str],
        resource_version: str,
        observed_at: str,
    ) -> None:
        rows = connection.execute(
            """
            WITH latest AS (
                SELECT uid, MAX(id) AS snapshot_id
                FROM resource_snapshot
                WHERE cluster_id = ? AND namespace = ?
                  AND api_version = ? AND kind = ?
                GROUP BY uid
            )
            SELECT snapshot.*
            FROM resource_snapshot AS snapshot
            JOIN latest ON latest.snapshot_id = snapshot.id
            """,
            (cluster_id, namespace, api_version, kind),
        ).fetchall()
        for row in rows:
            latest = _snapshot_from_row(row)
            if latest.uid in active_resource_uids or latest.event_type == "DELETED":
                continue
            # Relist absence proves retirement, but not the exact deletion time.
            # Preserve source metadata so consumers only use a real deletionTimestamp.
            self._append_snapshot(
                connection,
                replace(
                    latest,
                    resource_version=f"{resource_version}:relist-absence",
                    event_type="DELETED",
                    observed_at=observed_at,
                ),
            )

    def mark_watch_checkpoint(
        self,
        *,
        cluster_id: str,
        namespace: str,
        source_name: str,
        resource_version: str,
        checkpointed_at: str,
    ) -> None:
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._mark_watch_checkpoint(
                connection,
                cluster_id=cluster_id,
                namespace=namespace,
                source_name=source_name,
                resource_version=resource_version,
                checkpointed_at=checkpointed_at,
            )

    def list_coverage_gaps(
        self,
        cluster_id: str,
        namespace: str,
    ) -> list[CoverageGap]:
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT *
                FROM coverage_gap
                WHERE cluster_id = ? AND namespace = ?
                ORDER BY id
                """,
                (cluster_id, namespace),
            ).fetchall()
        return [_coverage_gap_from_row(row) for row in rows]

    def count_unrecovered_coverage_gaps(self, cluster_id: str, namespace: str, *, timeout_seconds: float) -> int:
        """Count the coverage gaps not yet recovered, waiting at most ``timeout_seconds`` for a lock.

        For a metrics scrape: one COUNT query on its own connection, so a large history or a busy
        store cannot hold the scrape for the store's own 30-second lock wait.

        Raises:
            sqlite3.Error: The store could not be read within the timeout.
        """
        connection = sqlite3.connect(self.path, timeout=timeout_seconds)
        try:
            connection.execute(f"PRAGMA busy_timeout = {int(timeout_seconds * 1000)}")
            (count,) = connection.execute(
                """
                SELECT COUNT(*)
                FROM coverage_gap
                WHERE cluster_id = ? AND namespace = ? AND recovered_at IS NULL
                """,
                (cluster_id, namespace),
            ).fetchone()
        finally:
            connection.close()
        return count

    @staticmethod
    def _mark_watch_checkpoint(
        connection: sqlite3.Connection,
        *,
        cluster_id: str,
        namespace: str,
        source_name: str,
        resource_version: str,
        checkpointed_at: str,
    ) -> None:
        cursor = connection.execute(
            """
            UPDATE watch_coverage
            SET resource_version = ?, checkpointed_at = ?
            WHERE cluster_id = ? AND namespace = ? AND source_name = ?
            """,
            (
                resource_version,
                checkpointed_at,
                cluster_id,
                namespace,
                source_name,
            ),
        )
        if cursor.rowcount != 1:
            raise RuntimeError(f"watch coverage for source {source_name!r} is not initialized")

    def _create(
        self,
        connection: sqlite3.Connection,
        record: PlacementRecord,
    ) -> CreateResult:
        row = connection.execute(
            "SELECT raw_json FROM placement_record WHERE pod_uid = ?",
            (record.pod_uid,),
        ).fetchone()
        if row is None:
            self._insert(connection, record)
            return CreateResult.CREATED

        existing = PlacementRecord.from_resource(json.loads(row["raw_json"]))
        if _placement_identity(existing) != _placement_identity(record):
            raise PlacementConflictError(
                f"placement for Pod UID {record.pod_uid} already exists with different immutable data"
            )
        if (
            existing.scheduled_at
            and record.scheduled_at
            and existing.scheduled_at != record.scheduled_at
        ):
            raise PlacementConflictError(
                f"placement for Pod UID {record.pod_uid} has conflicting scheduling timestamps"
            )
        failure_reason = existing.node_failure_reason
        if _failure_evidence_rank(record.node_failure_reason) > _failure_evidence_rank(
            failure_reason
        ):
            failure_reason = record.node_failure_reason
        merge_base = existing
        if record.owner is not None and record.owner != existing.owner:
            merge_base = replace(existing, associated_resources=())
        merged = merge_base.enriched(
            scheduled_at=record.scheduled_at,
            owner_references=record.owner_references if record.owner is not None else None,
            owner=record.owner,
            associated_resources=record.associated_resources,
            node_failure_reason=failure_reason,
        )
        if merged == existing:
            return CreateResult.DUPLICATE
        self._update(connection, merged)
        return CreateResult.UPDATED

    def _append_snapshot(
        self,
        connection: sqlite3.Connection,
        snapshot: ResourceSnapshot,
    ) -> SnapshotAppendResult:
        owner_references_json = _owner_references_json(snapshot.owner_references)
        selected_metadata_json = _optional_json(snapshot.selected_metadata)
        status_json = _optional_json(snapshot.status)
        row = connection.execute(
            """
            SELECT *
            FROM resource_snapshot
            WHERE cluster_id = ? AND api_version = ? AND kind = ?
              AND uid = ? AND resource_version = ?
            """,
            (
                snapshot.cluster_id,
                snapshot.api_version,
                snapshot.kind,
                snapshot.uid,
                snapshot.resource_version,
            ),
        ).fetchone()
        if row is not None:
            existing = _snapshot_from_row(row)
            merged = _merge_snapshots(existing, snapshot)
            if merged == existing:
                return SnapshotAppendResult.DUPLICATE
            self._update_snapshot(connection, row["id"], merged)
            return SnapshotAppendResult.UPDATED

        cursor = connection.execute(
            """
            INSERT INTO resource_snapshot(
                cluster_id, api_version, kind, namespace, name, uid,
                resource_version, event_type, observed_at, source_timestamp,
                owner_references_json, selected_metadata_json, status_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                snapshot.cluster_id,
                snapshot.api_version,
                snapshot.kind,
                snapshot.namespace,
                snapshot.name,
                snapshot.uid,
                snapshot.resource_version,
                snapshot.event_type,
                snapshot.observed_at,
                snapshot.source_timestamp,
                owner_references_json,
                selected_metadata_json,
                status_json,
            ),
        )
        connection.executemany(
            """
            INSERT INTO snapshot_owner_reference(snapshot_id, owner_uid, controller)
            VALUES (?, ?, ?)
            """,
            [
                (cursor.lastrowid, owner.uid, int(owner.controller))
                for owner in snapshot.owner_references
            ],
        )
        return SnapshotAppendResult.APPENDED

    @staticmethod
    def _update_snapshot(
        connection: sqlite3.Connection,
        snapshot_id: int,
        snapshot: ResourceSnapshot,
    ) -> None:
        connection.execute(
            """
            UPDATE resource_snapshot
            SET source_timestamp = ?,
                selected_metadata_json = ?,
                status_json = ?
            WHERE id = ?
            """,
            (
                snapshot.source_timestamp,
                _optional_json(snapshot.selected_metadata),
                _optional_json(snapshot.status),
                snapshot_id,
            ),
        )

    def _insert(self, connection: sqlite3.Connection, record: PlacementRecord) -> None:
        raw_json = json.dumps(record.to_resource(), separators=(",", ":"), sort_keys=True)
        connection.execute(
            """
            INSERT INTO placement_record(
                pod_uid, namespace, pod_name, node_name,
                node_failure_reason, raw_json, observed_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                record.pod_uid,
                record.namespace,
                record.pod_name,
                record.node_name,
                record.node_failure_reason,
                raw_json,
                record.observed_at,
            ),
        )
        self._replace_resources(connection, record)

    def _update(self, connection: sqlite3.Connection, record: PlacementRecord) -> None:
        raw_json = json.dumps(record.to_resource(), separators=(",", ":"), sort_keys=True)
        connection.execute(
            """
            UPDATE placement_record
            SET node_failure_reason = ?, raw_json = ?,
                updated_at = CURRENT_TIMESTAMP
            WHERE pod_uid = ?
            """,
            (
                record.node_failure_reason,
                raw_json,
                record.pod_uid,
            ),
        )
        self._replace_resources(connection, record)

    @staticmethod
    def _replace_resources(connection: sqlite3.Connection, record: PlacementRecord) -> None:
        connection.execute("DELETE FROM placement_resource WHERE pod_uid = ?", (record.pod_uid,))
        connection.executemany(
            """
            INSERT INTO placement_resource(
                pod_uid, namespace, resource_uid
            ) VALUES (?, ?, ?)
            """,
            [
                (record.pod_uid, record.namespace, resource.uid)
                for resource in record.associated_resources
            ],
        )

    def _reject_legacy_schema(self, connection: sqlite3.Connection) -> None:
        legacy = connection.execute(
            """
            SELECT name
            FROM sqlite_master
            WHERE type = 'table'
              AND name IN ('resource_observation', 'observation_owner_reference')
            LIMIT 1
            """
        ).fetchone()
        if legacy is not None:
            raise RuntimeError(
                "legacy KubernetesDaemon observation schema detected in "
                f"{self.path!r}; delete and recreate the database"
            )

    @staticmethod
    def _migrate_coverage_gap_schema(connection: sqlite3.Connection) -> None:
        columns = {
            row["name"]
            for row in connection.execute(
                "PRAGMA table_info(coverage_gap)"
            ).fetchall()
        }
        if "started_at" not in columns:
            connection.execute(
                "ALTER TABLE coverage_gap ADD COLUMN started_at TEXT"
            )
            connection.execute(
                """
                UPDATE coverage_gap
                SET started_at = detected_at
                WHERE started_at IS NULL
                """
            )

    def prune_expired(self) -> None:
        """Run the retention sweep once, in its own transaction."""
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._prune_expired(connection)

    def _prune_expired(self, connection: sqlite3.Connection) -> None:
        connection.execute(
            """
            DELETE FROM placement_record
            WHERE pod_uid IN (
                SELECT pod_uid
                FROM placement_deletion
                WHERE deleted_at < datetime('now', ?)
            )
            """,
            (f"-{self.retention_days} days",),
        )
        rows = connection.execute(
            """
            WITH latest AS (
                SELECT cluster_id, namespace, uid, MAX(id) AS snapshot_id
                FROM resource_snapshot
                GROUP BY cluster_id, namespace, uid
            )
            SELECT snapshot.*
            FROM resource_snapshot AS snapshot
            JOIN latest ON latest.snapshot_id = snapshot.id
            """
        ).fetchall()
        latest_by_uid = {
            (row["cluster_id"], row["namespace"], row["uid"]): row
            for row in rows
        }
        observed = set(latest_by_uid)
        current_children: dict[tuple[str, str, str], set[str]] = {}
        for row in rows:
            if controller_uid := _controller_uid(row):
                key = (row["cluster_id"], row["namespace"], controller_uid)
                current_children.setdefault(key, set()).add(row["uid"])

        def root_is_retained(key: tuple[str, str, str]) -> bool:
            root = latest_by_uid.get(key)
            return root is not None and not _expired_terminal_resource(
                connection,
                root,
                self.retention_days,
            )

        scheduler_groups: dict[
            tuple[str, str, str],
            list[sqlite3.Row],
        ] = {}
        orphan_candidates: dict[
            tuple[str, str, str],
            sqlite3.Row,
        ] = {}
        for row in rows:
            controller_uid = _controller_uid(row)
            if row["kind"] in {"Workload", "PodGroup"}:
                root_uid = controller_uid or row["uid"]
                key = (row["cluster_id"], row["namespace"], root_uid)
                scheduler_groups.setdefault(key, []).append(row)
            elif controller_uid is None or (
                row["cluster_id"],
                row["namespace"],
                controller_uid,
            ) not in observed:
                key = (row["cluster_id"], row["namespace"], row["uid"])
                orphan_candidates.setdefault(key, row)
        expired_roots = {
            key
            for key, scheduler_rows in scheduler_groups.items()
            if not root_is_retained(key)
            and all(
                _expired_terminal_resource(
                    connection,
                    row,
                    self.retention_days,
                )
                for row in scheduler_rows
            )
        }
        expired_roots.update(
            key
            for key, candidate in orphan_candidates.items()
            if key not in scheduler_groups
            and not root_is_retained(key)
            and _expired_terminal_resource(
                connection,
                candidate,
                self.retention_days,
            )
        )
        for cluster_id, namespace, controller_uid in expired_roots:
            related = {controller_uid}
            pending = [controller_uid]
            while pending:
                owner_uid = pending.pop()
                children = current_children.get(
                    (cluster_id, namespace, owner_uid),
                    set(),
                )
                pending.extend(children - related)
                related.update(children)
            connection.executemany(
                """
                DELETE FROM resource_snapshot
                WHERE cluster_id = ? AND namespace = ? AND uid = ?
                """,
                [(cluster_id, namespace, uid) for uid in related],
            )
        cutoff = f"-{self.retention_days} days"
        connection.execute(
            """
            UPDATE watch_coverage
            SET coverage_started_at = datetime('now', ?)
            WHERE datetime(coverage_started_at) < datetime('now', ?)
            """,
            (cutoff, cutoff),
        )
        connection.execute(
            """
            DELETE FROM coverage_gap
            WHERE recovered_at IS NOT NULL
              AND datetime(recovered_at) < datetime('now', ?)
            """,
            (cutoff,),
        )


def _history_candidate_may_overlap(
    candidate: ResourceSnapshot,
    start: datetime | None,
) -> bool:
    if start is None:
        return True
    status = candidate.status or {}
    terminal_values = [
        condition.get("lastTransitionTime")
        for condition in status.get("conditions") or []
        if condition.get("status") == "True"
        and condition.get("type")
        in {"Complete", "Completed", "Failed", "Finished"}
        and condition.get("lastTransitionTime")
    ]
    if status.get("completionTime"):
        terminal_values.append(status["completionTime"])
    if not terminal_values and not (
        status.get("terminalState")
        or status.get("phase") in {"Failed", "Succeeded"}
    ):
        return True
    timestamps = [
        *terminal_values,
        candidate.observed_at,
    ]
    if candidate.source_timestamp is not None:
        timestamps.append(candidate.source_timestamp)
    try:
        for value in timestamps:
            parsed = datetime.fromisoformat(value)
            if parsed.tzinfo is None:
                return True
            if parsed >= start:
                return True
        return False
    except (TypeError, ValueError):
        return True


def _controller_uid(row: sqlite3.Row) -> str | None:
    controllers = [
        owner.get("uid")
        for owner in json.loads(row["owner_references_json"])
        if owner.get("controller") is True and owner.get("uid")
    ]
    return controllers[0] if len(controllers) == 1 else None


def _expired_terminal_resource(
    connection: sqlite3.Connection,
    row: sqlite3.Row,
    retention_days: int,
) -> bool:
    terminal_at = _terminal_at(row)
    if terminal_at is None:
        return False
    return bool(
        connection.execute(
            "SELECT datetime(?) < datetime('now', ?)",
            (terminal_at, f"-{retention_days} days"),
        ).fetchone()[0]
    )


def _terminal_at(row: sqlite3.Row) -> str | None:
    if row["event_type"] == "DELETED":
        return row["observed_at"]
    status = json.loads(row["status_json"]) if row["status_json"] else {}
    transitions = [
        condition.get("lastTransitionTime")
        for condition in status.get("conditions") or []
        if condition.get("type") in {
            "Complete",
            "Completed",
            "Failed",
            "Finished",
        }
        and condition.get("status") == "True"
        and condition.get("lastTransitionTime")
    ]
    if transitions:
        return max(transitions)
    if status.get("completionTime"):
        return status["completionTime"]
    if status.get("phase") in {"Failed", "Succeeded"} or status.get(
        "terminalState"
    ):
        return row["observed_at"]
    return None


def _placement_identity(record: PlacementRecord) -> tuple:
    return (
        record.namespace,
        record.pod_name,
        record.pod_uid,
        record.node_name,
    )


def _owner_references_json(owner_references: tuple[OwnerReference, ...]) -> str:
    return json.dumps(
        [
            {
                "apiVersion": owner.api_version,
                "kind": owner.kind,
                "name": owner.name,
                "uid": owner.uid,
                "controller": owner.controller,
            }
            for owner in owner_references
        ],
        separators=(",", ":"),
        sort_keys=True,
    )


def _optional_json(value: dict | None) -> str | None:
    return json.dumps(value, separators=(",", ":"), sort_keys=True) if value is not None else None


def _snapshot_from_row(row: sqlite3.Row) -> ResourceSnapshot:
    return ResourceSnapshot(
        cluster_id=row["cluster_id"],
        api_version=row["api_version"],
        kind=row["kind"],
        namespace=row["namespace"],
        name=row["name"],
        uid=row["uid"],
        resource_version=row["resource_version"],
        event_type=row["event_type"],
        observed_at=row["observed_at"],
        source_timestamp=row["source_timestamp"],
        owner_references=tuple(
            OwnerReference(
                api_version=owner.get("apiVersion") or "",
                kind=owner["kind"],
                name=owner["name"],
                uid=owner["uid"],
                controller=bool(owner["controller"]),
            )
            for owner in json.loads(row["owner_references_json"])
        ),
        selected_metadata=(
            json.loads(row["selected_metadata_json"])
            if row["selected_metadata_json"] is not None
            else None
        ),
        status=json.loads(row["status_json"]) if row["status_json"] is not None else None,
    )


def _merge_snapshots(
    existing: ResourceSnapshot,
    replayed: ResourceSnapshot,
) -> ResourceSnapshot:
    immutable_existing = (
        existing.cluster_id,
        existing.api_version,
        existing.kind,
        existing.namespace,
        existing.name,
        existing.uid,
        existing.resource_version,
        existing.owner_references,
    )
    immutable_replayed = (
        replayed.cluster_id,
        replayed.api_version,
        replayed.kind,
        replayed.namespace,
        replayed.name,
        replayed.uid,
        replayed.resource_version,
        replayed.owner_references,
    )
    try:
        if immutable_existing != immutable_replayed:
            raise ValueError("immutable resource identity changed")
        selected_metadata = _merge_projection(
            existing.selected_metadata,
            replayed.selected_metadata,
        )
        status = _merge_projection(existing.status, replayed.status)
        source_timestamp = _merge_source_timestamp(
            existing.source_timestamp,
            replayed.source_timestamp,
        )
    except ValueError as error:
        raise SnapshotConflictError(
            f"resource {replayed.kind} {replayed.namespace}/{replayed.name} "
            f"UID {replayed.uid} version {replayed.resource_version} changed during replay: {error}"
        ) from error
    return replace(
        existing,
        selected_metadata=selected_metadata,
        source_timestamp=source_timestamp,
        status=status,
    )


def _merge_projection(existing, replayed):
    if existing is None:
        return replayed
    if replayed is None:
        return existing
    if isinstance(existing, dict) and isinstance(replayed, dict):
        merged = dict(existing)
        for key, value in replayed.items():
            merged[key] = (
                _merge_projection(merged[key], value)
                if key in merged
                else value
            )
        return merged
    if isinstance(existing, list) and isinstance(replayed, list):
        if len(existing) != len(replayed):
            raise ValueError("projected list shape changed")
        return [
            _merge_projection(old_item, new_item)
            for old_item, new_item in zip(existing, replayed, strict=True)
        ]
    if type(existing) is not type(replayed) or existing != replayed:
        raise ValueError("projected value changed")
    return existing


def _merge_source_timestamp(
    existing: str | None,
    replayed: str | None,
) -> str | None:
    if existing is None:
        return replayed
    if replayed is None or replayed == existing:
        return existing
    try:
        return max(
            (existing, replayed),
            key=lambda value: datetime.fromisoformat(value),
        )
    except ValueError as error:
        raise ValueError("source timestamp is not ISO-8601") from error


def _watch_coverage_from_row(row: sqlite3.Row) -> WatchCoverage:
    return WatchCoverage(
        cluster_id=row["cluster_id"],
        source_name=row["source_name"],
        api_version=row["api_version"],
        kind=row["kind"],
        namespace=row["namespace"],
        coverage_started_at=row["coverage_started_at"],
        resource_version=row["resource_version"],
        checkpointed_at=row["checkpointed_at"],
    )


def _coverage_gap_from_row(row: sqlite3.Row) -> CoverageGap:
    return CoverageGap(
        id=row["id"],
        cluster_id=row["cluster_id"],
        source_name=row["source_name"],
        api_version=row["api_version"],
        kind=row["kind"],
        namespace=row["namespace"],
        reason=row["reason"],
        start_resource_version=row["start_resource_version"],
        started_at=row["started_at"],
        detected_at=row["detected_at"],
        end_resource_version=row["end_resource_version"],
        recovered_at=row["recovered_at"],
    )
