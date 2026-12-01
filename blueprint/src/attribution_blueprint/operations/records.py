# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Operational status records: the values of their format, and their timestamps.

Field reference: ``blueprint/docs/operational_status.md``.
"""

from datetime import UTC, datetime
from enum import StrEnum
from typing import NotRequired, TypedDict

from attribution_blueprint.exceptions import BlueprintComponentError

SCHEMA_VERSION = "1"


class Component(StrEnum):
    """The component a record describes."""

    BLUEPRINT = "blueprint"
    ATTRIBUTION_SERVICE = "attribution_service"
    KUBERNETES_DAEMON = "kubernetes_daemon"


class Kind(StrEnum):
    """What a record observed. Each kind allows its own statuses."""

    PASS_STARTED = "pass_started"
    HEARTBEAT = "heartbeat"
    CONTEXT_STARTED = "context_started"
    CONTEXT_FINISHED = "context_finished"
    EVIDENCE = "evidence"
    DELIVERY = "delivery"
    PASS_FINISHED = "pass_finished"
    PROBE = "probe"


class SignalSource(StrEnum):
    """How an observation was made."""

    REPORT = "report"
    PROBE = "probe"
    SCRAPE = "scrape"


# Each kind has its own values, so these tables are written out; tests check their kinds against Kind and their
# sources against SignalSource. They hold plain strings, as a record read from JSON does.
STATUSES_BY_KIND: dict[str, frozenset[str]] = {
    Kind.PASS_STARTED.value: frozenset({"started"}),
    Kind.HEARTBEAT.value: frozenset({"running"}),
    Kind.CONTEXT_STARTED.value: frozenset({"started"}),
    Kind.CONTEXT_FINISHED.value: frozenset({"attributed", "failed", "conflicted"}),
    Kind.EVIDENCE.value: frozenset(
        {"ok", "partial", "empty", "collection_failed", "not_sent", "rejected", "unavailable", "truncated"}
    ),
    Kind.DELIVERY.value: frozenset({"acknowledged", "verified", "failed", "uncertain"}),
    Kind.PASS_FINISHED.value: frozenset({"succeeded", "partial", "failed", "no_work", "skipped"}),
    Kind.PROBE.value: frozenset({"ok", "failed", "unreachable"}),
}
SOURCES_BY_KIND: dict[str, frozenset[str]] = {
    **{kind: frozenset({SignalSource.REPORT.value}) for kind in STATUSES_BY_KIND},
    Kind.DELIVERY.value: frozenset({SignalSource.REPORT.value, SignalSource.PROBE.value}),
    Kind.PROBE.value: frozenset({SignalSource.PROBE.value, SignalSource.SCRAPE.value}),
}


class OperationalRecord(TypedDict):
    """One timestamped fact about operation: the fields of a record.

    A field typed with an enum, such as ``kind``, holds a member or its plain
    value, and in a record read from JSON it holds the plain value. Both dump
    to the same JSON. Compare such a field with a member or a string, never
    through ``.name``, ``.value`` or ``is``.
    """

    schema_version: str
    record_id: str
    kind: Kind
    installation_id: str
    component: Component
    source: SignalSource
    status: str
    observed_at: str
    path: NotRequired[str]


class InvalidTimestampError(BlueprintComponentError):
    """Raised by ``utc_timestamp`` for a moment that it cannot format as a record timestamp."""


def utc_timestamp(moment: datetime) -> str:
    """Format a moment as an RFC 3339 UTC timestamp with exactly millisecond precision.

    Raises InvalidTimestampError for a moment without a UTC offset, or one
    outside the years 1 to 9999 in UTC.
    """
    # A time zone that gives no UTC offset leaves the moment naive, so it would be read as local time.
    if moment.utcoffset() is None:
        raise InvalidTimestampError("timestamps must be timezone-aware")
    try:
        utc = moment.astimezone(UTC)
    except OverflowError as error:  # such as the first moment of year 1 at a positive UTC offset
        raise InvalidTimestampError("the moment is outside the years 1 to 9999 in UTC") from error
    # The milliseconds are cut, not rounded, so a timestamp never names a moment after the one it formats.
    return utc.isoformat(timespec="milliseconds").replace("+00:00", "Z")
