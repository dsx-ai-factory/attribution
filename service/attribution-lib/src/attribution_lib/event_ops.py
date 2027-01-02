# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Operations: how rules retire events so that each change is explained.

A rule opens an operation naming the action. The rule or stage making the change comes from the stream
(:meth:`EventStream.executing`), which the rule engines set around each rule. Inside the operation the rule calls
:meth:`EventOperation.retire`. The event change and, during ``attribute()``, its record in the stream's journal
commit in one transaction. Without a journal the event change is the same and nothing else is written.
Operations do not nest: opening one inside another, or inside any transaction, raises and rolls back the outer one.
"""

import contextlib
from collections.abc import Iterator, Sequence
from typing import Any

import duckdb

from attribution_lib.events import EventStream, _translate_out_of_memory, atomic, execute_fetch_one
from attribution_lib.exceptions import EventOperationError

_ROWS = "_event_op_rows"


class EventOperation:
    """One rule decision's changes to a stream's events. Create with :func:`operation`."""

    def __init__(self, stream: EventStream, action: str, rule: str) -> None:
        self._stream = stream
        self._conn = stream.conn
        self._action = action
        self._rule = rule

    def retire(self, where: str, params: Sequence[Any] = ()) -> int:
        """Deactivate the stream's active events matching ``where``; returns how many."""
        count = execute_fetch_one(
            self._conn,
            f"CREATE OR REPLACE TEMP TABLE {_ROWS} AS "
            f"SELECT id FROM events WHERE context_id = {self._stream.ctx_id} AND status = 1 AND ({where})",
            list(params),
        )
        if count:
            self._conn.execute(
                f"UPDATE events SET status = 0 WHERE context_id = {self._stream.ctx_id} AND id IN (SELECT id FROM {_ROWS})"
            )
            if journal := self._stream.journal:
                journal.retired(self._action, self._rule, f"SELECT id FROM {_ROWS}")
        return count


@contextlib.contextmanager
def operation(stream: EventStream, action: str) -> Iterator[EventOperation]:
    """Open an operation on ``stream``; all its changes commit or roll back together."""
    if stream.executing_rule is None:
        raise EventOperationError("no executing rule: open operations inside EventStream.executing()")
    stream.flush()
    with contextlib.ExitStack() as stack:
        stack.enter_context(_translate_out_of_memory())
        try:
            stack.enter_context(atomic(stream.conn))
        except duckdb.TransactionException as e:
            raise EventOperationError("cannot open an operation inside another operation or transaction") from e
        yield EventOperation(stream, action, stream.executing_rule)
        stream.conn.execute(f"DROP TABLE IF EXISTS {_ROWS}")  # on failure the rollback drops it
