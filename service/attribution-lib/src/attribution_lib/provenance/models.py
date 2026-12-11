# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The provenance graph of one ``attribute()`` call.

Vertices are artifacts (evidence lines and events) and operations. Edges run input -> operation -> output,
so walking them backwards answers "why does this exist" and forwards "what did it affect". Vertex ids:

- ``evidence:<observation id>:<line>``: an origin line; ``<line>`` is empty for a whole observation.
- ``event:<event id>``: an event row.
- ``extract:<observation id>:<line>:<rule>``: the extraction of one evidence by one rule.
- ``op:<n>``: an operation recorded during the call.
"""

from dataclasses import dataclass
from enum import Enum
from typing import Optional


class RunStatus(str, Enum):
    """Where an ``attribute()`` call (a *run* in identifiers) is in its lifecycle."""

    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"


@dataclass(frozen=True)
class Artifact:
    """An evidence line or an event; ``event_type`` is None for evidence."""

    id: str
    event_type: Optional[str]
    observation_id: Optional[int]
    line_num: Optional[int]


@dataclass(frozen=True)
class Operation:
    """A change: what was done (``action``) by which rule or stage (``rule``)."""

    id: str
    action: str
    rule: Optional[str]


@dataclass(frozen=True)
class Edge:
    """Input artifact -> operation, with the input's ``role``; or operation -> output, with role ``output``."""

    source: str
    target: str
    role: str


@dataclass(frozen=True)
class ProvenanceGraph:
    """The whole graph of one call.

    ``unexplained_changes`` counts event rows the call added or retired outside any operation (None while
    it runs); above zero, absence from the graph proves nothing.
    """

    status: RunStatus
    error: Optional[str]
    unexplained_changes: Optional[int]
    artifacts: tuple[Artifact, ...]
    operations: tuple[Operation, ...]
    edges: tuple[Edge, ...]
