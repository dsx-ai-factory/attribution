# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Operational status records: their format and validation."""

from attribution_blueprint.operations.records import (
    LABEL_RULE,
    SCHEMA_VERSION,
    STATUSES_BY_KIND,
    Component,
    Count,
    ExecutionIdentity,
    InvalidRecordError,
    InvalidTimestampError,
    Kind,
    OperationalRecord,
    Reason,
    ReasonCode,
    SignalSource,
    SkippedEventReason,
    Stage,
    error_reason,
    is_count,
    is_identifier,
    is_label,
    new_record,
    utc_timestamp,
    validate_record,
)

__all__ = [
    "LABEL_RULE",
    "SCHEMA_VERSION",
    "STATUSES_BY_KIND",
    "Component",
    "Count",
    "ExecutionIdentity",
    "InvalidRecordError",
    "InvalidTimestampError",
    "Kind",
    "OperationalRecord",
    "Reason",
    "ReasonCode",
    "SignalSource",
    "SkippedEventReason",
    "Stage",
    "error_reason",
    "is_count",
    "is_identifier",
    "is_label",
    "new_record",
    "utc_timestamp",
    "validate_record",
]
