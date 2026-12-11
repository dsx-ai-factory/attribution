# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The observer that the orchestrator tells about each pass, and the one that does nothing.

The orchestrator defines this interface; reporting implements it.
"""

from collections.abc import Mapping
from typing import Protocol

from attribution_blueprint.connectors import EvidenceCollector
from attribution_blueprint.operations import Count, Stage
from attribution_blueprint.result import ConnectorReport, IngestionReport
from attribution_blueprint.types import ExecutionContext


class PassObserver(Protocol):
    """Told about a pass while the orchestrator runs it, and how it ends. It must not change the pass, or raise."""

    def pass_started(self) -> None:
        """The pass started; it discovers its work next."""
        ...

    def discovered(self, stats: Mapping[str, int], *, incomplete: bool) -> None:
        """Discovery returned ``stats["attempted"]`` contexts; ``stats`` is the orchestrator's ``last_run_stats``.

        ``incomplete`` is True when the discovery of any adapter did not complete. The orchestrator keeps updating
        ``stats`` in place until the pass ends, so an observer can read the counts again at later events.
        """
        ...

    def context_started(self, ctx: ExecutionContext) -> None:
        """Processing of ``ctx`` began; it begins by collecting evidence."""
        ...

    def collected(self, collector: EvidenceCollector, report: ConnectorReport, error: Exception | None) -> None:
        """``collector`` finished collecting evidence for the execution context being processed.

        ``report`` is its connector report, and ``error`` the error that its collection raised, or None when it returned
        or raised ``PartialCollectionError``.
        """
        ...

    def entered(self, stage: Stage) -> None:
        """The execution context being processed entered ``stage``."""
        ...

    def ingested(self, report: IngestionReport) -> None:
        """The orchestrator finished sending one collector's observations for the execution context being processed.

        ``report`` is their ingestion report; its ``attempted`` is 0 when the collector collected none, so none were sent.
        """
        ...

    def context_finished(self, outcome: Count, error: Exception | None = None) -> None:
        """Processing of the execution context ended, once it is counted in ``last_run_stats``.

        ``outcome`` is the count that it is counted in: ``Count.ATTRIBUTED``, ``Count.FAILED`` or ``Count.CONFLICTED``.
        A ``FAILED`` outcome has the ``error`` that processing raised, or None when processing returned no verdict.
        """
        ...

    def closing_outputs(self) -> None:
        """The orchestrator starts to close the outputs of the pass, which can flush them."""
        ...

    def pass_finished(self, stats: Mapping[str, int], *, error: BaseException | None = None) -> None:
        """The pass ended, stopped by ``error`` when one is given; ``stats`` is the orchestrator's ``last_run_stats``."""
        ...


class _NoReporting:
    """The observer of a pass when reporting is off."""

    def pass_started(self) -> None:
        """Do nothing."""

    def discovered(self, stats: Mapping[str, int], *, incomplete: bool) -> None:
        """Do nothing."""

    def context_started(self, ctx: ExecutionContext) -> None:
        """Do nothing."""

    def collected(self, collector: EvidenceCollector, report: ConnectorReport, error: Exception | None) -> None:
        """Do nothing."""

    def entered(self, stage: Stage) -> None:
        """Do nothing."""

    def ingested(self, report: IngestionReport) -> None:
        """Do nothing."""

    def context_finished(self, outcome: Count, error: Exception | None = None) -> None:
        """Do nothing."""

    def closing_outputs(self) -> None:
        """Do nothing."""

    def pass_finished(self, stats: Mapping[str, int], *, error: BaseException | None = None) -> None:
        """Do nothing."""


NO_REPORTING: PassObserver = _NoReporting()
