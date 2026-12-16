# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The observer that the orchestrator tells about each pass, and the one that does nothing.

The orchestrator defines this interface; reporting implements it.
"""

from collections.abc import Mapping
from typing import Protocol

from attribution_blueprint.operations import Stage


class PassObserver(Protocol):
    """Told about a pass while the orchestrator runs it, and how it ends. It must not change the pass, or raise."""

    def pass_started(self) -> None:
        """The pass started; it discovers its work next."""
        ...

    def entered(self, stage: Stage) -> None:
        """The execution context being processed entered ``stage``."""
        ...

    def pass_finished(
        self, stats: Mapping[str, int], *, discovery_complete: bool, error: BaseException | None = None
    ) -> None:
        """The pass ended, stopped by ``error`` when one is given.

        ``stats`` and ``discovery_complete`` are the orchestrator's ``last_run_stats`` and
        ``last_run_discovery_complete``.
        """
        ...


class _NoReporting:
    """The observer of a pass when reporting is off."""

    def pass_started(self) -> None:
        """Do nothing."""

    def entered(self, stage: Stage) -> None:
        """Do nothing."""

    def pass_finished(
        self, stats: Mapping[str, int], *, discovery_complete: bool, error: BaseException | None = None
    ) -> None:
        """Do nothing."""


NO_REPORTING: PassObserver = _NoReporting()
