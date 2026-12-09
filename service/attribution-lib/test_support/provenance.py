# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Record a stream's operations as an ``attribute()`` call would, outside an attributor."""

import contextlib
from collections.abc import Iterator

from attribution_lib.event_ops import EventOperation, operation
from attribution_lib.events import EventStream
from attribution_lib.provenance import ProvenanceGraph, store


@contextlib.contextmanager
def recording(stream: EventStream) -> Iterator[None]:
    """Journal the stream's operations over its current events; end the call on a clean exit."""
    stream.journal = store.begin(stream)
    try:
        yield
        store.end(stream)
    finally:
        stream.journal = None


def graph(stream: EventStream) -> ProvenanceGraph:
    return store.graph(stream.conn, stream.ctx_id)


@contextlib.contextmanager
def operate(stream: EventStream, action: str, **kwargs) -> Iterator[EventOperation]:
    """An operation by rule ``r2``."""
    with stream.executing("r2"), operation(stream, action, **kwargs) as op:
        yield op


def inputs(graph: ProvenanceGraph, op: str, role: str) -> set[str]:
    return {e.source for e in graph.edges if e.target == op and e.role == role}
