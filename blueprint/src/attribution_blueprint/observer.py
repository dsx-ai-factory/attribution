# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The observer that the orchestrator tells about each pass, and the one that does nothing.

The orchestrator defines this interface; reporting implements it.
"""

from typing import Protocol


class PassObserver(Protocol):
    """Told about a pass while the orchestrator runs it. It must not change the pass, or raise."""

    def pass_started(self) -> None:
        """The pass started; it discovers its work next."""
        ...


class _NoReporting:
    """The observer of a pass when reporting is off."""

    def pass_started(self) -> None:
        """Do nothing."""


NO_REPORTING: PassObserver = _NoReporting()
