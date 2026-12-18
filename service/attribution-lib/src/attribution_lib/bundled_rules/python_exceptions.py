# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Capture traceback summaries without assigning a new failure category."""

from typing import NamedTuple

from attribution_lib.bundled_rules.common.python_tracebacks import (
    CUSTOM_EXCEPTION_SUMMARY,
    EXCEPTION_SUMMARY,
    PYTHON_EXCEPTION_EVENT,
    PYTHON_TRACEBACK_FRAME_EVENT,
    TRACEBACK_FRAME,
    TRACEBACK_RAISE,
)
from attribution_lib.job_info import JobInfo
from attribution_lib.observation.inbound import Source as ObservationSource
from attribution_lib.observation.processing import EntryBase
from attribution_lib.resources import AllJobResources, Node, Replica, ResourceSet
from attribution_lib.rules import (
    AccumulatorOnly,
    EventTriple,
    ExtractorAccumulator,
    PreFilterSpec,
    extractor_accumulator_def,
    register_pre_filter,
)
from attribution_lib.sources import Source


def _exclude_escaped_output(entry: EntryBase, job_info: JobInfo) -> bool | AccumulatorOnly:
    """Keep traceback-shaped lines when excluding escaped log output."""
    body = entry.body()
    if "\\n" not in body and "\\'" not in body:
        return False
    if TRACEBACK_FRAME.match(body) is not None or EXCEPTION_SUMMARY.match(body) is not None:
        return False
    if TRACEBACK_RAISE.match(body) is not None or CUSTOM_EXCEPTION_SUMMARY.match(body) is not None:
        return AccumulatorOnly(frozenset({"PythonExceptionSummary"}))
    return True


register_pre_filter(ObservationSource.APPLOG, PreFilterSpec(callables=[_exclude_escaped_output]))


class _Producer(NamedTuple):
    declared_node: str | None
    replicas: frozenset[str]
    slurm_rank: str | None
    local_rank: str | None
    rank: str | None


@extractor_accumulator_def(
    name="PythonExceptionSummary",
    author="Ethan Wang",
    match_re=TRACEBACK_FRAME.pattern,
    source_filters={ObservationSource.APPLOG},
    derived_event_types=[PYTHON_EXCEPTION_EVENT, PYTHON_TRACEBACK_FRAME_EVENT],
)
class PythonExceptionSummary(ExtractorAccumulator):
    """Collect summaries until every pending producer has completed its traceback."""

    def __init__(self) -> None:
        self._pending: set[_Producer] = set()
        self._frames: dict[_Producer, Source] = {}
        self._raised_types: dict[_Producer, str] = {}
        self._summaries: dict[_Producer, Source] = {}

    @property
    def is_consuming(self) -> bool:
        """Stop after completed tracebacks; a later frame starts a fresh accumulator."""
        return bool(self._pending)

    def process_line(self, source: Source) -> None:
        """Match summaries only after a traceback frame from the same producer."""
        frame = TRACEBACK_FRAME.match(source.datum)
        raised = TRACEBACK_RAISE.match(source.datum)
        summary = EXCEPTION_SUMMARY.match(source.datum)
        custom = CUSTOM_EXCEPTION_SUMMARY.match(source.datum)
        match = frame or raised or summary or custom
        if match is None:
            return
        # Body fallback parsing can invent different nodes for an unlabelled
        # frame and summary. Only declared nodes and explicit labels identify
        # their producer; local torchrun ranks also need the outer srun label.
        producer = _Producer(
            source.declared_node,
            frozenset(resource.name for resource in source.resources if isinstance(resource, Replica)),
            match.group("slurm_rank"),
            match.group("local_rank"),
            match.group("rank"),
        )
        if frame is not None:
            self._pending.add(producer)
            self._raised_types.pop(producer, None)
            self._summaries.pop(producer, None)
            # Persist verified producer metadata for the refiner. Inferred body
            # resources can differ between an unlabelled frame and its summary.
            resources = [
                resource
                for resource in source.resources
                if isinstance(resource, Replica) or (source.declared_node is not None and isinstance(resource, Node))
            ]
            self._frames[producer] = source.derived(resources=ResourceSet(resources) if resources else AllJobResources)
        elif raised is not None and producer in self._pending:
            self._raised_types[producer] = raised.group("exception_type")
        elif producer in self._pending and (
            summary is not None
            or (custom is not None and custom.group("exception_type") == self._raised_types.get(producer))
        ):
            self._pending.remove(producer)
            # A later traceback in an exception chain replaces its earlier cause.
            self._summaries[producer] = source

    def finalize(self) -> list[EventTriple]:
        """Emit summary evidence without introducing a bad-node symptom."""
        summaries = {
            producer: source.derived(rule="PythonExceptionSummary") for producer, source in self._summaries.items()
        }
        # Carry the exact association through storage, including a null summary
        # for an incomplete frame. Missing producer labels are not wildcards.
        frames = [
            EventTriple(
                PYTHON_TRACEBACK_FRAME_EVENT,
                {"summary": summaries.get(producer)},
                source.derived(rule="PythonExceptionSummary"),
            )
            for producer, source in sorted(self._frames.items(), key=lambda item: item[1].line_num or 0)
        ]
        return frames + [
            EventTriple(PYTHON_EXCEPTION_EVENT, {}, source)
            for source in sorted(summaries.values(), key=lambda source: source.line_num or 0)
        ]
