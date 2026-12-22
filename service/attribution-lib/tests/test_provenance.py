# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""What the provenance of one ``attribute()`` call records: its operations, and the extraction they start from."""

import contextlib
from datetime import datetime

import duckdb
import pytest

from attribution_lib.attr_types import JobNodeAttributions
from attribution_lib.exceptions import EventStorageOutOfMemoryError
from attribution_lib.provenance import store
from attribution_lib.resources.resource_set import AllJobResources
from attribution_lib.sources import Source
from test_support.provenance import graph, inputs, operate, recording


@pytest.fixture
def stream(event_manager, dummy_ctx):
    event_manager.preload_event_types({"T.a", "T.b", "Attribution.node.bad"})
    event_manager.preload_rule_names({"r1", "r2"})
    stream = event_manager.create_stream("job")
    stream.register_observation_context(dummy_ctx)
    return stream


@pytest.fixture
def add(stream, dummy_ctx):
    """Add an event to ``target`` (the stream by default); returns its id."""

    def add_event(event_type, line, rule="r1", payload=None, target=None):
        target = target or stream
        target.add_event(
            event_type,
            payload or {},
            Source(dummy_ctx, line, f"line {line}", datetime(2026, 1, 1), AllJobResources, rule),
        )
        target.flush()
        return target.query_raw("SELECT max(id) FROM events")[0][0]

    return add_event


def recorded(graph):
    return [op for op in graph.operations if op.action != "extract"]


def test_retire_records_one_operation_naming_its_targets_and_rule(stream, add) -> None:
    a, b = add("T.a", 1), add("T.a", 2)
    with recording(stream), operate(stream, "retire") as o:
        o.retire("TRUE")
    g = graph(stream)
    (op,) = recorded(g)
    assert (op.action, op.rule, inputs(g, op.id, "target")) == ("retire", "r2", {f"event:{a}", f"event:{b}"})


@pytest.mark.parametrize("fail", [False, True], ids=["empty selection", "failed operation"])
def test_an_operation_that_changes_nothing_records_nothing(stream, add, fail) -> None:
    add("T.a", 1)
    before = stream.query_raw("SELECT * FROM events ORDER BY id")
    with recording(stream), pytest.raises(RuntimeError) if fail else contextlib.nullcontext():
        with operate(stream, "demote") as o:
            o.retire("TRUE" if fail else "FALSE")
            if fail:
                raise RuntimeError
    assert stream.query_raw("SELECT * FROM events ORDER BY id") == before
    assert stream.query_raw("SELECT count(*) FROM provenance_operations")[0][0] == 0


def test_extracted_events_trace_back_to_their_origin(event_manager, stream, add, dummy_ctx) -> None:
    """A line is one evidence whatever it yields; each rule extracting from it is one operation; no line means
    the observation itself. Other streams on the manager are not part of the graph."""
    for event_type, line, rule in (("T.a", 1, "r1"), ("T.b", 1, "r2"), ("T.b", 1, "r1"), ("T.a", None, "r1")):
        add(event_type, line, rule)
    add("T.a", 7, target=event_manager.create_stream("other"))
    with recording(stream):
        pass
    g = graph(stream)
    assert {(a.observation_id, a.line_num) for a in g.artifacts if a.id.startswith("evidence:")} == {
        (dummy_ctx.id, 1),
        (dummy_ctx.id, None),
    }
    assert sorted((op.action, op.rule) for op in g.operations) == [("extract", "r1")] * 2 + [("extract", "r2")]
    assert len([a for a in g.artifacts if a.id.startswith("event:")]) == 4
    assert recorded(g) == [] and g.unexplained_changes == 0


def test_changes_without_an_operation_are_counted(stream, add) -> None:
    """Rows written outside an operation, and extracted rows retired outside one, are unexplained."""
    a = add("T.a", 1)
    add("T.a", 2)
    with recording(stream):
        add("T.b", 3)
        stream.execute("UPDATE events SET status = 0 WHERE id = ?", [a])
    g = graph(stream)
    assert g.unexplained_changes == 2
    (written,) = (art.id for art in g.artifacts if art.event_type == "T.b")
    assert not any(e.target == written for e in g.edges)


@pytest.mark.parametrize(
    "change",
    [
        "DELETE FROM events WHERE id = $a",
        "UPDATE events SET source_rule = (SELECT id FROM rules WHERE name = 'r2') WHERE id = $a",
        "UPDATE events SET status = 1 WHERE id = $retired",
    ],
    ids=["deleted", "edited in place", "reactivated"],
)
def test_extracted_rows_deleted_edited_or_reactivated_are_unexplained(stream, add, change) -> None:
    """Undo cannot restore these changes, so the call counts them even though no row was added or retired."""
    a, retired = add("T.a", 1), add("T.a", 2)
    stream.execute("UPDATE events SET status = 0 WHERE id = ?", [retired])
    with recording(stream):
        stream.conn.execute(change, {k: v for k, v in {"a": a, "retired": retired}.items() if f"${k}" in change})
    assert graph(stream).unexplained_changes == 1


@pytest.mark.parametrize("extracted", [1, 0], ids=["last row deleted", "always empty"])
def test_a_stream_left_empty_still_compares_its_digest(stream, add, extracted) -> None:
    for line in range(extracted):
        add("T.a", line)
    with recording(stream):
        stream.execute("DELETE FROM events")
    assert graph(stream).unexplained_changes == extracted


def test_consumed_node_attributions_stay_as_inactive_rows(stream, add, simple_job_factory) -> None:
    consumed = add("Attribution.node.bad", 1, payload={"node": "n1", "symptom": "S"})
    kept = add("Attribution.node.bad", 2, payload={"node": "n1"})
    with recording(stream):
        JobNodeAttributions.from_event_stream(stream, simple_job_factory())
    assert stream.query_raw("SELECT id, status FROM events ORDER BY id") == [(consumed, 0), (kept, 1)]
    g = graph(stream)
    (op,) = recorded(g)
    assert (op.action, op.rule, inputs(g, op.id, "target")) == ("consume", "node-attributions", {f"event:{consumed}"})


def retire_all(stream) -> None:
    with operate(stream, "retire") as op:
        op.retire("TRUE")


@pytest.mark.parametrize(
    "call",
    [
        store.begin,
        store.end,
        lambda s: store.pin_end(s.conn, s.ctx_id),
        lambda s: store.undo(s.conn, s.ctx_id),
        lambda s: store.graph(s.conn, s.ctx_id),
        retire_all,
    ],
    ids=["begin", "end", "pin_end", "undo", "graph", "retire"],
)
def test_out_of_memory_is_translated(stream, add, monkeypatch, call) -> None:
    """Every statement the provenance code runs raises the library's error, as the event writers do."""
    add("T.a", 1)

    def out_of_memory(*_, **__):
        raise duckdb.OutOfMemoryException("synthetic")

    with monkeypatch.context() as patched, pytest.raises(EventStorageOutOfMemoryError):
        patched.setattr(duckdb.DuckDBPyConnection, "execute", out_of_memory)
        call(stream)
