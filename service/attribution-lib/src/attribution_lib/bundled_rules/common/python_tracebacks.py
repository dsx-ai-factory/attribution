# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Shared traceback syntax and the event carrying exception evidence."""

import re


PYTHON_EXCEPTION_EVENT = "Application.python.exception"

# Consume only the separator space after a label: indentation belongs to the
# traceback body and distinguishes displayed source code from the summary.
_PREFIX = (
    r"^(?:[ \t]*(?P<slurm_rank>\d+):[ \t]?)?"
    r"(?:\[default(?P<local_rank>\d+)\]:[ \t]?)?"
    r"(?:\[rank[ \t]*:?[ \t]*(?P<rank>\d+)\]:[ \t]?)?"
)
TRACEBACK_FRAME = re.compile(_PREFIX + r'[ \t]*File "[^"]+", line \d+(?:, in .*)?\s*$')
# Python exception subclasses may have any identifier, with an optional module.
EXCEPTION_SUMMARY = re.compile(_PREFIX + r"(?:[^\W\d]\w*\.)*[^\W\d]\w*(?::[^\r\n]*)?[ \t]*$")
