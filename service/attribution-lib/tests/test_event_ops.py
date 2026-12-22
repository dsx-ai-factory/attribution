# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Operations: the supported way for rules to retire, replace, and add events during an `attribute()` call."""

from datetime import datetime

import pytest

from attribution_lib.event_ops import operation
from attribution_lib.exceptions import EventOperationError
from attribution_lib.resources.resource_set import AllJobResources
from attribution_lib.sources import Source
from test_support.provenance import operate


@pytest.fixture
def stream(event_manager, dummy_ctx):
    event_manager.preload_event_types({"T.a", "T.b"})
    event_manager.preload_rule_names({"r1", "r2"})
    stream = event_manager.create_stream("job")
    stream.register_observation_context(dummy_ctx)
    return stream


@pytest.fixture
def source(dummy_ctx):
    def make(line, rule="r1"):
        return Source(dummy_ctx, line, f"line {line}", datetime(2026, 1, 1), AllJobResources, rule)

    return make


def rows(stream):
    return stream.query_raw(
        "SELECT e.id, t.name, e.status, e.line_num FROM events e JOIN event_types t ON t.id = e.event_type "
        "WHERE e.context_id = ? ORDER BY e.id",
        [stream.ctx_id],
    )


def test_operation_requires_an_executing_rule(stream) -> None:
    with pytest.raises(EventOperationError, match="no executing rule"), operation(stream, "retire"):
        pass


def test_executing_restores_the_previous_rule(stream) -> None:
    with stream.executing("a"):
        with stream.executing("b"):
            assert stream.executing_rule == "b"
        assert stream.executing_rule == "a"
    assert stream.executing_rule is None


def test_retire_deactivates_only_matching_active_rows(stream, source) -> None:
    for line, kind in ((1, "T.a"), (2, "T.b"), (3, "T.b")):
        stream.add_event(kind, {}, source(line))
    a_type = stream.mgr.types.get_id("T.a")
    with operate(stream, "demote") as op:
        assert op.retire("event_type = ?", [a_type]) == 1
        assert op.retire("event_type = ?", [a_type]) == 0
    assert [status for _, _, status, _ in rows(stream)] == [0, 1, 1]


def test_retire_leaves_other_streams_rows_with_the_same_id(event_manager, stream, source) -> None:
    stream.add_event("T.a", {}, source(1))
    stream.flush()
    (event_id,) = (row[0] for row in rows(stream))
    other = event_manager.create_stream("other")
    stream.conn.execute(
        "INSERT INTO events (id, context_id, event_type) VALUES (?, ?, ?)",
        [event_id, other.ctx_id, stream.mgr.types.get_id("T.a")],
    )
    with operate(stream, "demote") as op:
        assert op.retire("TRUE") == 1
    assert [row[2] for row in rows(other)] == [1]


def test_operations_do_not_nest(stream, source) -> None:
    stream.add_event("T.a", {}, source(1))
    with pytest.raises(EventOperationError, match="inside another"), operate(stream, "demote") as outer:
        outer.retire("TRUE")
        with operate(stream, "demote"):
            pass
    assert stream.query_raw("SELECT status FROM events") == [(1,)]  # the outer operation rolled back
