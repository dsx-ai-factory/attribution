# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Provenance of the latest ``attribute()`` call on each event stream, stored beside its events.

Tables live on the EventManager's connection and are keyed by the stream's context id. Like the manager, they
are used by one thread at a time.

Each call records the stream's highest event id when it starts and ends (its watermarks), the rows that were
already inactive when it started, and a digest of the extracted rows. Extracted rows, at or below the start,
never change except that the call may retire them; the call's own rows lie between the watermarks. So undoing
the call is exact: delete its rows and reactivate the extracted rows that it retired. A call that deletes,
edits or reactivates an extracted row breaks that; ``end`` counts it as unexplained, since undo cannot repair it.
Extraction lineage is not stored: the graph derives it from the extracted rows when read.
"""

from typing import Optional

import duckdb

from attribution_lib.events import EventStream, _translate_out_of_memory, atomic
from attribution_lib.provenance.models import Artifact, Edge, Operation, ProvenanceGraph, RunStatus

# Every column of an extracted row but its status, which the call may change; used over the stream's events.
_DIGEST = (
    "bit_xor(hash(id, event_type, timestamp, line_num, source_datum, source_rule, resources, obs_context_id, payload))"
)


class Journal:
    """Records the operations of one ``attribute()`` call on one stream."""

    def __init__(self, stream: EventStream):
        self._conn = stream.conn
        self._ctx = stream.ctx_id
        self._next_op = 1

    def retired(self, action: str, rule: str, ids_sql: str) -> None:
        """Record one operation retiring the events ``ids_sql`` selects (column ``id``)."""
        op, self._next_op = self._next_op, self._next_op + 1
        self._conn.execute("INSERT INTO provenance_operations VALUES (?, ?, ?, ?)", [self._ctx, op, action, rule])
        self._conn.execute(f"INSERT INTO provenance_inputs SELECT ?, ?, id, 'target' FROM ({ids_sql})", [self._ctx, op])


def begin(stream: EventStream) -> Journal:
    """Undo the stream's previous call and start recording a new one from the stream's events now."""
    stream.flush()
    with _translate_out_of_memory(), atomic(stream.conn):
        _undo(stream.conn, stream.ctx_id)
        stream.conn.execute(
            f"INSERT INTO provenance_runs SELECT ?, ?, NULL, coalesce(max(id), 0), NULL, NULL, {_DIGEST} "
            "FROM events WHERE context_id = ?",
            [stream.ctx_id, RunStatus.RUNNING.value, stream.ctx_id],
        )
        stream.conn.execute(
            "INSERT INTO provenance_inactive SELECT context_id, id FROM events WHERE context_id = ? AND status = 0",
            [stream.ctx_id],
        )
    return Journal(stream)


@_translate_out_of_memory()
def end(stream: EventStream, error: Optional[BaseException] = None) -> None:
    """End the stream's running call: record its last row, its outcome, and the changes it left unexplained.

    An unexplained change is a row the call added, an extracted row it retired that no operation targeted, or
    an extracted row it reactivated. Deleting or editing extracted rows counts as one more, since the digest
    shows only that they changed. A row already inactive when the call started is not a change.
    """
    stream.flush()
    stream.conn.execute(
        f"""
        UPDATE provenance_runs r SET status = $status, error = $error, end_watermark = w.last,
            unexplained_changes = w.unexplained
        FROM (SELECT coalesce(max(e.id), 0) AS last, count(*) FILTER (
                  e.id > run.start_watermark
                  OR e.status = 0
                      AND e.id NOT IN (SELECT event_id FROM provenance_inputs WHERE context_id = $ctx)
                      AND e.id NOT IN (SELECT event_id FROM provenance_inactive WHERE context_id = $ctx)
                  OR e.status = 1 AND e.id IN (SELECT event_id FROM provenance_inactive WHERE context_id = $ctx)
              ) + ({_DIGEST} FILTER (e.id <= run.start_watermark)
                   IS DISTINCT FROM any_value(run.extraction_digest))::INT AS unexplained
              FROM events e, provenance_runs run WHERE e.context_id = $ctx AND run.context_id = $ctx) w
        WHERE r.context_id = $ctx
        """,
        {
            "ctx": stream.ctx_id,
            "status": (RunStatus.COMPLETED if error is None else RunStatus.FAILED).value,
            "error": None if error is None else repr(error),
        },
    )


@_translate_out_of_memory()
def pin_end(conn: duckdb.DuckDBPyConnection, context_id: int) -> None:
    """Give a call that never recorded its end the rows the stream has now, so rows ingested later stay outside it."""
    conn.execute(
        "UPDATE provenance_runs SET end_watermark = (SELECT coalesce(max(id), 0) FROM events WHERE context_id = $ctx) "
        "WHERE context_id = $ctx AND end_watermark IS NULL",
        {"ctx": context_id},
    )


def undo(conn: duckdb.DuckDBPyConnection, context_id: int) -> None:
    """Undo the latest call on stream ``context_id`` and drop its records; a no-op without one."""
    with _translate_out_of_memory(), atomic(conn):
        _undo(conn, context_id)


def forget(conn: duckdb.DuckDBPyConnection, context_id: int) -> None:
    """Drop the records of the latest call on stream ``context_id`` but leave its events as they are."""
    with _translate_out_of_memory(), atomic(conn):
        _forget(conn, context_id)


def _undo(conn: duckdb.DuckDBPyConnection, context_id: int) -> None:
    # A call with no recorded end owns every row above its start: ingest() pins the end before it adds rows.
    conn.execute(
        "DELETE FROM events USING provenance_runs r WHERE r.context_id = $ctx AND events.context_id = $ctx "
        "AND events.id > r.start_watermark AND events.id <= coalesce(r.end_watermark, events.id)",
        {"ctx": context_id},
    )
    conn.execute(
        "UPDATE events SET status = 1 FROM provenance_runs r WHERE r.context_id = $ctx "
        "AND events.context_id = $ctx AND events.id <= r.start_watermark AND events.status = 0 "
        "AND events.id NOT IN (SELECT event_id FROM provenance_inactive WHERE context_id = $ctx)",
        {"ctx": context_id},
    )
    _forget(conn, context_id)


def _forget(conn: duckdb.DuckDBPyConnection, context_id: int) -> None:
    for table in ("provenance_inactive", "provenance_inputs", "provenance_operations", "provenance_runs"):
        conn.execute(f"DELETE FROM {table} WHERE context_id = ?", [context_id])


@_translate_out_of_memory()
def graph(conn: duckdb.DuckDBPyConnection, context_id: int) -> Optional[ProvenanceGraph]:
    """The graph of the latest call on stream ``context_id``, or None if there is none."""
    run = conn.execute(
        "SELECT status, error, unexplained_changes, start_watermark, end_watermark FROM provenance_runs "
        "WHERE context_id = ?",
        [context_id],
    ).fetchone()
    if run is None:
        return None
    status, error, unexplained, start, end_watermark = run
    artifacts: dict[str, Artifact] = {}
    operations: dict[str, Operation] = {}
    edges: list[Edge] = []
    events = conn.execute(
        "SELECT e.id, t.name, r.name, e.obs_context_id, e.line_num FROM events e "
        "LEFT JOIN event_types t ON t.id = e.event_type LEFT JOIN rules r ON r.id = e.source_rule "
        "WHERE e.context_id = ? AND e.id <= coalesce(?, e.id) ORDER BY e.id",
        [context_id, end_watermark],
    ).fetchall()
    for event_id, event_type, rule, obs, line in events:
        event = f"event:{event_id}"
        artifacts[event] = Artifact(event, event_type, obs, line)
        if event_id > start:
            continue  # written by the call itself: its operations link it
        # Extraction lineage: a line is one evidence however many events and rules it produced.
        origin = f"{obs}:{'' if line is None else line}"
        evidence, extract = f"evidence:{origin}", f"extract:{origin}:{rule or ''}"
        if evidence not in artifacts:
            artifacts[evidence] = Artifact(evidence, None, obs, line)
        if extract not in operations:
            operations[extract] = Operation(extract, "extract", rule)
            edges.append(Edge(evidence, extract, "evidence"))
        edges.append(Edge(extract, event, "output"))
    for op, action, rule in conn.execute(
        "SELECT id, action, rule FROM provenance_operations WHERE context_id = ? ORDER BY id", [context_id]
    ).fetchall():
        operations[f"op:{op}"] = Operation(f"op:{op}", action, rule)
    edges += [
        Edge(*row)
        for row in conn.execute(
            "SELECT 'event:' || event_id, 'op:' || operation_id, role FROM provenance_inputs WHERE context_id = ? "
            "ORDER BY 1, 2, 3",
            [context_id],
        ).fetchall()
    ]
    return ProvenanceGraph(
        RunStatus(status), error, unexplained, tuple(artifacts.values()), tuple(operations.values()), tuple(edges)
    )
