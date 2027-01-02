# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Shared traceback syntax and the event carrying exception evidence."""

import re

from attribution_lib.resources import Node, Replica
from attribution_lib.sources import Source


PYTHON_EXCEPTION_EVENT = "Application.python.exception"
PYTHON_TRACEBACK_FRAME_EVENT = "Application.python.traceback"

# Consume only the separator space after a label: indentation belongs to the
# traceback body and distinguishes displayed source code from the summary.
_PREFIX = (
    r"^(?:[ \t]*(?P<slurm_rank>\d+):[ \t]?)?"
    r"(?:\[default(?P<local_rank>\d+)\]:[ \t]?)?"
    r"(?:\[rank[ \t]*:?[ \t]*(?P<rank>\d+)\]:[ \t]?)?"
)
TRACEBACK_FRAME = re.compile(_PREFIX + r'[ \t]*File "[^"]+", line \d+(?:, in .*)?\s*$')
# Capitalization alone also admits metrics such as "Loss: 0.5". Accept qualified
# names and conventional exception suffixes; other custom names need a matching
# raise statement from the pending traceback.
_IDENTIFIER = r"[^\W\d]\w*"
EXCEPTION_SUMMARY = re.compile(
    _PREFIX
    + rf"(?:(?:{_IDENTIFIER}\.)+{_IDENTIFIER}|(?:[A-Z]\w*)?(?:Error|Exception|Warning|Exit|Interrupt)"
    + r"|StopIteration|StopAsyncIteration|ExceptionGroup|BaseExceptionGroup)(?::[^\r\n]*)?[ \t]*$"
)
TRACEBACK_RAISE = re.compile(
    _PREFIX + rf"[ \t]+raise[ \t]+(?P<exception_type>{_IDENTIFIER}(?:\.{_IDENTIFIER})*)(?=[( \t]|$)"
)
CUSTOM_EXCEPTION_SUMMARY = re.compile(_PREFIX + rf"(?P<exception_type>{_IDENTIFIER})(?::[^\r\n]*)?[ \t]*$")
_PRODUCER_PREFIX = re.compile(_PREFIX)


def summary_matches_keyword(summary: Source, keyword: Source) -> bool:
    """Respect producer and position information available on keyword evidence."""
    nodes = {resource for resource in keyword.resources if isinstance(resource, Node)}
    if nodes and not nodes.intersection(summary.resources):
        return False
    replicas = {resource for resource in keyword.resources if isinstance(resource, Replica)}
    if replicas and not replicas.intersection(summary.resources):
        return False
    keyword_labels = _PRODUCER_PREFIX.match(keyword.datum).groupdict()
    summary_labels = _PRODUCER_PREFIX.match(summary.datum).groupdict()
    if any(label is not None and label != summary_labels[name] for name, label in keyword_labels.items()):
        return False
    if keyword.time is not None and summary.time is not None and summary.time.timestamp() < keyword.time.timestamp():
        return False
    if (
        keyword.source_context.id == summary.source_context.id
        and keyword.line_num is not None
        and summary.line_num is not None
        and summary.line_num < keyword.line_num
    ):
        return False
    return True
