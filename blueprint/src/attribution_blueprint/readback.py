# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Read back acknowledged results from their outputs, as an independent check of delivery.

An acknowledgement says that an output accepted a write; a read-back says that
the result can be found there afterwards. The read-back reads the operational
records of earlier passes, finds each ``acknowledged`` delivery to an output
that supports reading back, looks the result up, and reports a ``delivery``
record with ``source`` ``probe``: ``verified``, or ``failed`` with reason
``not_found`` or ``mismatch``, or with ``missing_file`` or ``permission_denied``
when the output's file cannot be read. It never writes to an output.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping
from datetime import datetime
from pathlib import Path
from typing import Any

from loguru import logger
from opentelemetry import metrics

from attribution_blueprint.operations import (
    Component,
    InvalidRecordError,
    Kind,
    Operation,
    Reason,
    ReasonCode,
    SignalSource,
    is_label,
    new_record,
    safe_reason,
)
from attribution_blueprint.reporting import RecordLog, ReportingSettings, error_code

_read_backs = metrics.get_meter("attribution_blueprint").create_counter(
    "attribution.output.read_backs",
    unit="{result}",
    description="Acknowledged results looked up in their output, by result.",
)
_REASONS = {"not_found": ReasonCode.NOT_FOUND, "mismatch": ReasonCode.MISMATCH}


class ReadBack:
    """Verify the acknowledged deliveries of one configuration's outputs."""

    def __init__(
        self, settings: ReportingSettings, outputs: Mapping[str, object], log: RecordLog, config: str | None = None
    ) -> None:
        """Keep the outputs by name and where the probe records go.

        Args:
            settings: The configuration's ``[reporting]`` settings, which label the probe records.
            outputs: Each configured output by its ``[output.<name>]`` name.
            log: Where the probe records go.
            config: The configuration's name, as its passes label their records with ``config``.
        """
        self._settings = settings
        # A pass leaves out a name that is not a label, so the read-back compares with what the records hold.
        self._config = config if is_label(config) else None
        self._outputs = {name: sink for name, sink in outputs.items() if callable(getattr(sink, "read_back", None))}
        self._log = log

    def run(self, records: Iterable[Mapping[str, Any]]) -> Counter[str]:
        """Check every acknowledged delivery among ``records`` to an output that supports reading back.

        Returns:
            How many deliveries were ``verified``, ``not_found`` or ``mismatch``, and ``error`` for lookups that
            could not run.
        """
        results: Counter[str] = Counter()
        for delivery in self._deliveries(records):
            result = self._check(delivery)
            results[result] += 1
            _read_backs.add(1, {"output": delivery["destination"], "result": result})
        return results

    def _deliveries(self, records: Iterable[Mapping[str, Any]]) -> Iterator[Mapping[str, Any]]:
        return (record for record in records if self._selects(record))

    def _selects(self, record: Mapping[str, Any]) -> bool:
        """Whether ``record`` is an acknowledged delivery of this configuration to an output that can be read back.

        A delivery labelled with another path came from another configuration, whose output of the same name can be
        a different database; an unlabelled one is kept. The ``config`` label must match exactly: every pass of a
        named configuration labels its deliveries, so a delivery without the label came from an unnamed one.
        """
        destination = record.get("destination")
        return (
            record.get("kind") == Kind.DELIVERY
            and record.get("source") == SignalSource.REPORT
            and record.get("status") == "acknowledged"
            and record.get("installation_id") == self._settings.installation_id
            and record.get("path") in (None, self._settings.path)
            and record.get("config") == self._config
            and isinstance(destination, str)
            and destination in self._outputs
            and isinstance(record.get("execution"), Mapping)
        )

    def _check(self, delivery: Mapping[str, Any]) -> str:
        """Look the delivery up, report what was found, and return the result.

        An output whose store cannot be opened, such as a deleted or unreadable SQLite file, raises ``OSError``: the
        result cannot be found there, so a failed probe names why. Any other error is a lookup that could not run,
        such as a Kafka scan that reached its bound, and writes no record.
        """
        execution = delivery["execution"]
        try:
            result = self._outputs[delivery["destination"]].read_back(  # type: ignore[attr-defined]
                str(execution.get("job_id") or execution["context_id"]),
                str(execution.get("attempt_id") or ""),
                str(execution.get("scheduler") or ""),
                datetime.fromisoformat(delivery["observed_at"].replace("Z", "+00:00")),
            )
        except Exception as error:
            logger.warning(f"read-back of {delivery['destination']} failed: {type(error).__name__}")
            if isinstance(error, OSError):
                self._report(delivery, "failed", safe_reason(error_code(error), error, operation=Operation.READ_BACK))
            return "error"
        code = _REASONS.get(result)
        reason = None if code is None else safe_reason(code, operation=Operation.READ_BACK)
        self._report(delivery, "verified" if result == "verified" else "failed", reason)
        return result

    def _report(self, delivery: Mapping[str, Any], status: str, reason: Reason | None) -> None:
        fields: dict[str, Any] = {"destination": delivery["destination"], "execution": delivery["execution"]}
        if reason is not None:
            fields["reason"] = reason
        try:
            record = new_record(
                Kind.DELIVERY,
                installation_id=self._settings.installation_id,
                component=Component.BLUEPRINT,
                status=status,
                path=self._settings.path,
                source=SignalSource.PROBE,
                **({} if self._settings.environment is None else {"environment": self._settings.environment}),
                **({} if self._config is None else {"config": self._config}),
                **fields,
            )
        except InvalidRecordError as error:
            self._log.drop(error)
        else:
            self._log.write(record)


def read_records(path: str | Path) -> Iterator[Mapping[str, Any]]:
    """Yield the operational records in a JSON-lines file, skipping lines that are not records."""
    with open(path, encoding="utf-8") as lines:
        for line in lines:
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if isinstance(record, dict):
                yield record
