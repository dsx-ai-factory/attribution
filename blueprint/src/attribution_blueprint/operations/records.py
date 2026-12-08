# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Operational status records: the values of their format, their timestamps and their validation.

Field reference: ``blueprint/docs/operational_status.md``.
"""

import re
import uuid
from collections.abc import Collection
from datetime import UTC, datetime
from enum import StrEnum
from typing import NamedTuple, NotRequired, TypedDict, TypeGuard, cast

from attribution_blueprint.exceptions import BlueprintComponentError
from attribution_blueprint.operations.credentials import contains_credential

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

    ``kind``, ``component`` and ``source`` hold values of ``Kind``,
    ``Component`` and ``SignalSource``; a member is a ``str``, so it can
    stand for its value.
    """

    schema_version: str
    record_id: str
    kind: str
    installation_id: str
    component: str
    source: str
    status: str
    observed_at: str
    path: NotRequired[str]
    pass_id: NotRequired[str]
    seq: NotRequired[int]
    config: NotRequired[str]


class InvalidRecordError(BlueprintComponentError):
    """Raised by ``new_record`` for a record that breaks the format, or for a generated field that it is given."""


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


class _KindFields(NamedTuple):
    """The fields that the records of one kind require and can also have, beyond the fields of every record."""

    required: tuple[str, ...] = ()
    optional: tuple[str, ...] = ()


# In the order that OperationalRecord declares them, which is the order of the problems about missing fields.
_REQUIRED = tuple(key for key in OperationalRecord.__annotations__ if key in OperationalRecord.__required_keys__)
_OPTIONAL = ("path",)  # the fields that every record can also have
# A pass_started record identifies its pass.
_FIELDS_BY_KIND: dict[str, _KindFields] = {
    **{kind.value: _KindFields() for kind in Kind},
    Kind.PASS_STARTED.value: _KindFields(required=("pass_id", "seq"), optional=("config",)),
}
_REQUIRED_BY_KIND = {kind: _REQUIRED + fields.required for kind, fields in _FIELDS_BY_KIND.items()}
_ALLOWED_BY_KIND = {
    kind: frozenset(_REQUIRED_BY_KIND[kind] + _OPTIONAL + fields.optional) for kind, fields in _FIELDS_BY_KIND.items()
}
_COMPONENTS = frozenset(component.value for component in Component)
# Operator-chosen labels, such as installation and path names.
_LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
# What is_label accepts, in words, for messages that reject a value.
LABEL_RULE = (
    "a label of 1 to 64 ASCII letters, digits, '.', '_' and '-' that starts with a letter or digit "
    "and contains no credential-like text"
)
# Identifiers copied from producers: printable ASCII, no spaces.
_IDENTIFIER = re.compile(r"[!-~]{1,512}")
_FORMATS = (
    ("installation_id", _LABEL),
    ("path", _LABEL),
    ("config", _LABEL),
    ("record_id", _IDENTIFIER),
    ("pass_id", _IDENTIFIER),
)
_MAX_QUOTED_NAME = 64
# The top of the integer range that RFC 8259 calls interoperable: a reader that reads numbers as doubles holds every
# integer up to it exactly.
_MAX_COUNT = 2**53 - 1
# Fields that new_record sets itself, so that a caller can neither reuse a record_id nor claim another format version.
_GENERATED = ("schema_version", "record_id")


def new_record(
    kind: Kind,
    *,
    installation_id: str,
    component: Component,
    status: str,
    path: str | None = None,
    source: SignalSource = SignalSource.REPORT,
    observed_at: str | None = None,
    **fields: object,
) -> OperationalRecord:
    """Build a record and validate it. Raises InvalidRecordError if it breaks the format or sets a generated field.

    ``schema_version`` and ``record_id`` are generated, and ``observed_at`` is
    the current time unless it is given. ``path`` has no default, so an
    unlabeled run is never reported as production. ``fields`` are the fields
    of the record's kind, and cannot set a generated field.
    """
    generated = [key for key in _GENERATED if key in fields]
    if generated:
        raise InvalidRecordError("; ".join(f"field {key!r} is set by new_record" for key in generated))
    record: dict[str, object] = {
        "schema_version": SCHEMA_VERSION,
        "record_id": uuid.uuid4().hex,
        "kind": kind,
        "installation_id": installation_id,
        "component": component,
        "source": source,
        "status": status,
        "observed_at": utc_timestamp(datetime.now(UTC)) if observed_at is None else observed_at,
    }
    if path is not None:
        record["path"] = path
    record.update(fields)
    problems = validate_record(record)
    if problems:
        raise InvalidRecordError("; ".join(problems))
    return cast(OperationalRecord, record)


def is_label(value: object) -> TypeGuard[str]:
    """Return True if records accept ``value`` as a label: the label format, and no credential-like text."""
    return isinstance(value, str) and _LABEL.fullmatch(value) is not None and not contains_credential(value)


def validate_record(record: object) -> list[str]:
    """Return the problems of ``record``. An empty list means that it is valid.

    A value that is not a dict, or a record of an undocumented kind, gets that
    one problem only. A label or identifier that contains credential-like
    text is rejected. Problems never quote a value, and quote a field name only
    when it has at most 64 printable ASCII characters and no credential-like
    text.
    """
    if not isinstance(record, dict):
        return ["record must be a JSON object"]
    kind = _as_choice(record.get("kind"), STATUSES_BY_KIND)
    if kind is None:
        return [f"kind must be one of {sorted(STATUSES_BY_KIND)}"]
    allowed = _ALLOWED_BY_KIND[kind]
    problems = [f"field {_shown(name)} is not allowed for {kind} records" for name in record if name not in allowed]
    problems += [
        f"field {key!r} is required for {kind} records" for key in _REQUIRED_BY_KIND[kind] if key not in record
    ]
    if "schema_version" in record and _as_choice(record["schema_version"], (SCHEMA_VERSION,)) is None:
        problems.append(f"schema_version must be {SCHEMA_VERSION!r}")
    for key, choices, suffix in (
        ("status", STATUSES_BY_KIND[kind], f" for {kind} records"),
        ("source", SOURCES_BY_KIND[kind], f" for {kind} records"),
        ("component", _COMPONENTS, ""),
    ):
        if key in record and _as_choice(record[key], choices) is None:
            problems.append(f"{key} must be one of {sorted(choices)}{suffix}")
    return problems + _format_problems(record)


def _format_problems(record: dict[str, object]) -> list[str]:
    """Return the problems of the labels, identifiers, ``seq`` and ``observed_at`` of ``record``."""
    problems: list[str] = []
    for key, pattern in _FORMATS:
        if key not in record:
            continue
        value = record[key]
        if not (isinstance(value, str) and pattern.fullmatch(value)):
            problems.append(f"{key} must match {pattern.pattern}")
        elif contains_credential(value):  # after the format check, so it reads at most 512 characters
            problems.append(f"{key} contains credential-like text")
    if "seq" in record and not _is_count(record["seq"]):
        problems.append(f"seq must be an integer from 0 to {_MAX_COUNT}")
    if "observed_at" in record and not _is_timestamp(record["observed_at"]):
        problems.append("observed_at must be a YYYY-MM-DDTHH:MM:SS.mmmZ timestamp")
    return problems


def _is_count(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= _MAX_COUNT


def _as_choice(value: object, choices: Collection[str]) -> str | None:
    """Return ``value`` as a plain ``str`` if it is one of ``choices``, and None otherwise.

    Only a ``str`` is looked up, and by its plain value, so the lookup cannot raise for a value of another JSON type,
    such as a list, or for a ``str`` subclass that cannot be hashed.
    """
    if not isinstance(value, str):
        return None
    text = str.__str__(value)  # unlike str(value), never calls a subclass's own __str__
    return text if text in choices else None


def _shown(name: object) -> str:
    if (
        isinstance(name, str)
        and len(name) <= _MAX_QUOTED_NAME
        and name.isascii()
        and name.isprintable()
        and not contains_credential(name)
    ):
        return repr(name)
    return "<redacted name>"


def _is_timestamp(value: object) -> bool:
    """Return True if ``value`` is a timestamp exactly as ``utc_timestamp`` formats it."""
    if not isinstance(value, str):
        return False
    try:
        return utc_timestamp(datetime.fromisoformat(value)) == value
    except (ValueError, InvalidTimestampError):
        return False
