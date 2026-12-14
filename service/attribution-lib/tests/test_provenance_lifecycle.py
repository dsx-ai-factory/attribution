# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""How ``Attributor.attribute()`` keeps its latest call's changes and provenance, and undoes them."""

import itertools
from datetime import datetime

import pytest

from attribution_lib.attributor import Attributor
from attribution_lib.core import AttributionResult, CalcBadNodesAttributionResult
from attribution_lib.provenance import RunStatus, store
from attribution_lib.resources.resource_set import AllJobResources
from attribution_lib.sources import Source
from test_support.provenance import operate


@pytest.fixture
def add(dummy_ctx):
    """Add (buffer) an event to an attributor's stream."""

    def add_event(attributor, line, event_type="T.a"):
        attributor.event_stream.add_event(
            event_type, {}, Source(dummy_ctx, line, "x", datetime(2026, 1, 1), AllJobResources, "r")
        )

    return add_event


@pytest.fixture
def make_demoting(event_manager, simple_job_factory, monkeypatch, dummy_ctx, add):
    """Build an attributor whose ``attribute()`` call retires each T.a event.

    Each of its first ``failures`` calls then buffers one more T.b event and fails.
    """
    event_manager.preload_event_types({"T.a", "T.b"})
    event_manager.preload_rule_names({"r"})
    names = (f"demoting-{i}" for i in itertools.count())

    def make(*, failures: int = 0) -> Attributor:
        stream = event_manager.create_stream(next(names))
        stream.register_observation_context(dummy_ctx)
        attributor = Attributor.new(stream, simple_job_factory())
        add(attributor, 3)
        fails = iter([True] * failures)

        def run(**_):
            with operate(stream, "demote") as op:
                op.retire("TRUE")
            if next(fails, False):
                add(attributor, 4, "T.b")
                raise RuntimeError("boom")
            return AttributionResult(bad_nodes_attr=CalcBadNodesAttributionResult(), event_stream=stream)

        monkeypatch.setattr(attributor, "_run_attribution", run)
        return attributor

    return make


def events(attributor) -> list[tuple[str, int, int]]:
    """The stream's events as (type, line, status)."""
    stream = attributor.event_stream
    stream.flush()
    return stream.query_raw(
        "SELECT t.name, e.line_num, e.status FROM events e JOIN event_types t ON t.id = e.event_type "
        "WHERE e.context_id = ? ORDER BY e.id",
        [stream.ctx_id],
    )


def test_a_failed_call_is_kept_and_the_next_call_starts_from_the_extraction(make_demoting) -> None:
    attributor = make_demoting(failures=1)
    assert attributor.provenance() is None
    with pytest.raises(RuntimeError, match="boom"):
        attributor.attribute()
    graph = attributor.provenance()
    assert (graph.status, graph.error, graph.unexplained_changes) == (RunStatus.FAILED, "RuntimeError('boom')", 0)
    assert attributor.event_stream.journal is None
    assert events(attributor) == [("T.a", 3, 0)]  # the buffered T.b was discarded
    attributor.attribute()
    assert events(attributor) == [("T.a", 3, 0)]
    assert attributor.provenance().status is RunStatus.COMPLETED
    assert attributor.event_stream.journal is None


def test_a_failure_that_cannot_be_recorded_is_undone_at_once(make_demoting, monkeypatch) -> None:
    end, undo = store.end, store.undo
    monkeypatch.setattr(store, "end", lambda stream, error=None: end(stream) if error is None else 1 / 0)
    attributor = make_demoting(failures=2)
    end_note = "recording the failed attribute() call also failed: ZeroDivisionError('division by zero')"
    with pytest.raises(RuntimeError, match="boom") as raised:
        attributor.attribute()
    assert (events(attributor), attributor.provenance()) == ([("T.a", 3, 1)], None)
    assert raised.value.__notes__ == [end_note]

    monkeypatch.setattr(store, "undo", lambda *_: 1 / 0)
    with pytest.raises(RuntimeError, match="boom") as raised:
        attributor.attribute()
    assert raised.value.__notes__ == [
        end_note,
        "undoing the failed attribute() call also failed: ZeroDivisionError('division by zero')",
    ]
    monkeypatch.setattr(store, "undo", undo)


def test_the_extraction_cache_saves_the_extraction_not_the_previous_call(make_demoting, monkeypatch) -> None:
    attributor = make_demoting()
    attributor.attribute()
    saved = []
    monkeypatch.setattr(
        "attribution_lib.attributor.save_extraction_cache", lambda *_, **__: saved.append(events(attributor))
    )
    attributor.attribute()
    assert saved == [[("T.a", 3, 1)]]


def test_events_still_buffered_when_the_call_ends_are_part_of_it(make_demoting, add, monkeypatch) -> None:
    attributor = make_demoting()
    run = attributor._run_attribution
    monkeypatch.setattr(attributor, "_run_attribution", lambda **kw: (run(**kw), add(attributor, 9))[0])
    attributor.attribute()
    assert attributor.provenance().unexplained_changes == 1
    attributor.attribute()
    assert events(attributor).count(("T.a", 9, 1)) == 1  # undone with the call that wrote it


def test_undoing_a_call_keeps_the_rows_that_were_inactive_before_it(make_demoting, add) -> None:
    attributor = make_demoting()
    add(attributor, 5, "T.b")
    stream = attributor.event_stream
    stream.flush()
    stream.conn.execute("UPDATE events SET status = 0 WHERE context_id = ? AND line_num = 5", [stream.ctx_id])
    attributor.attribute()
    assert attributor.provenance().unexplained_changes == 0
    store.undo(stream.conn, stream.ctx_id)
    assert events(attributor) == [("T.a", 3, 1), ("T.b", 5, 0)]
