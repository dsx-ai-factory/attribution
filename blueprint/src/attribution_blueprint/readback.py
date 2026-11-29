# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Read back acknowledged results from their outputs, as an independent check of delivery.

An acknowledgement says that an output accepted a write; a read-back says that
the result can be found there afterwards. The read-back reads the operational
records of earlier passes, finds each ``acknowledged`` delivery to an output
that supports reading back, looks the result up, and reports a ``delivery``
record with ``source`` ``probe``: ``verified``, or ``failed`` with reason
``not_found`` or ``mismatch``. It never writes to an output.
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
    ReasonCode,
    SignalSource,
    new_record,
    safe_reason,
)
from attribution_blueprint.reporting import RecordLog, ReportingSettings

_read_backs = metrics.get_meter("attribution_blueprint").create_counter(
    "attribution.output.read_backs",
    unit="{result}",
    description="Acknowledged results looked up in their output, by result.",
)
_REASONS = {"not_found": ReasonCode.NOT_FOUND, "mismatch": ReasonCode.MISMATCH}


class ReadBack:
    """Verify the acknowledged deliveries of one configuration's outputs."""

    def __init__(self, settings: ReportingSettings, outputs: Mapping[str, object], log: RecordLog) -> None:
        """Keep the outputs by name and where the probe records go.

        Args:
            settings: The configuration's ``[reporting]`` settings, which label the probe records.
            outputs: Each configured output by its ``[output.<name>]`` name.
            log: Where the probe records go.
        """
        self._settings = settings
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
        a different database; an unlabelled one is kept.
        """
        destination = record.get("destination")
        return (
            record.get("kind") == Kind.DELIVERY
            and record.get("source") == SignalSource.REPORT
            and record.get("status") == "acknowledged"
            and record.get("installation_id") == self._settings.installation_id
            and record.get("path") in (None, self._settings.path)
            and isinstance(destination, str)
            and destination in self._outputs
            and isinstance(record.get("execution"), Mapping)
        )

    def _check(self, delivery: Mapping[str, Any]) -> str:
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
            return "error"
        self._report(delivery, result)
        return result

    def _report(self, delivery: Mapping[str, Any], result: str) -> None:
        fields: dict[str, Any] = {"destination": delivery["destination"], "execution": delivery["execution"]}
        if result in _REASONS:
            fields["reason"] = safe_reason(_REASONS[result], operation=Operation.READ_BACK)
        try:
            record = new_record(
                Kind.DELIVERY,
                installation_id=self._settings.installation_id,
                component=Component.BLUEPRINT,
                status="verified" if result == "verified" else "failed",
                path=self._settings.path,
                source=SignalSource.PROBE,
                **({} if self._settings.environment is None else {"environment": self._settings.environment}),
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
