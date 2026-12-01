# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Capture traceback summaries without assigning a new failure category."""

import re
from typing import NamedTuple

from attribution_lib.observation.inbound import Source as ObservationSource
from attribution_lib.resources.resource_set import ResourceSet
from attribution_lib.rules import EventTriple, ExtractorAccumulator, extractor_accumulator_def
from attribution_lib.sources import Source


_PREFIX = r"^\s*(?:(?P<slurm_rank>\d+):\s*)?(?:\[default\d+\]:\s*)?(?:\[rank\s*:?\s*(?P<rank>\d+)\]:\s*)?"
_FRAME = re.compile(_PREFIX + r'File "[^"]+", line \d+(?:, in .*)?\s*$')
_SUMMARY = re.compile(
    _PREFIX
    + r"(?:\w+\.)*(?:\w*(?:Error|Exception)|KeyboardInterrupt|SystemExit|StopIteration|StopAsyncIteration|GeneratorExit)"
    + r"(?::[^\r\n]*)?\s*$"
)
_SUMMARY_EVENT = "Application.python.exception"


class _Producer(NamedTuple):
    resources: ResourceSet
    rank: str | None


@extractor_accumulator_def(
    name="PythonExceptionSummary",
    author="Ethan Wang",
    match_re=_FRAME.pattern,
    source_filters={ObservationSource.APPLOG},
    derived_event_types=[_SUMMARY_EVENT],
)
class PythonExceptionSummary(ExtractorAccumulator):
    """Retain the last complete exception summary for each producer in an observation."""

    def __init__(self) -> None:
        self._pending: set[_Producer] = set()
        self._summaries: dict[_Producer, Source] = {}

    @property
    def is_consuming(self) -> bool:
        """Consume through the observation to handle interleaved and chained tracebacks."""
        return True

    def process_line(self, source: Source) -> None:
        """Match summaries only after a traceback frame from the same producer."""
        frame = _FRAME.match(source.datum)
        match = frame or _SUMMARY.match(source.datum)
        if match is None:
            return
        producer = _Producer(source.resources, match.group("rank") or match.group("slurm_rank"))
        if frame is not None:
            self._pending.add(producer)
        elif producer in self._pending:
            self._pending.remove(producer)
            # A later traceback in an exception chain replaces its earlier cause.
            self._summaries[producer] = source

    def finalize(self) -> list[EventTriple]:
        """Emit summary evidence without introducing a bad-node symptom."""
        return [
            EventTriple(_SUMMARY_EVENT, {}, source.derived(rule="PythonExceptionSummary"))
            for source in self._summaries.values()
        ]
