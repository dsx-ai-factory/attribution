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
    INGESTION = "ingestion"
    DELIVERY = "delivery"
    PASS_FINISHED = "pass_finished"
    PROBE = "probe"


class SignalSource(StrEnum):
    """How an observation was made."""

    REPORT = "report"
    PROBE = "probe"
    SCRAPE = "scrape"


class Stage(StrEnum):
    """A stage of a pass, in the order a pass runs them."""

    DISCOVER = "discover"
    COLLECT = "collect"
    ATTRIBUTE = "attribute"
    OUTPUT = "output"


class Count(StrEnum):
    """A count of the executions of a pass."""

    DISCOVERED = "discovered"
    STARTED = "started"
    ATTRIBUTED = "attributed"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CONFLICTED = "conflicted"


class EvidenceCount(StrEnum):
    """A count of the observations that one evidence source collected for one execution, or of what became of them."""

    OBSERVATIONS_COLLECTED = "observations_collected"
    OBSERVATIONS_INVALID = "observations_invalid"
    OBSERVATIONS_REJECTED = "observations_rejected"
    OBSERVATIONS_DUPLICATE = "observations_duplicate"
    OBSERVATIONS_UNCERTAIN = "observations_uncertain"
    ENTRIES_ACCEPTED = "entries_accepted"
    ENTRIES_FILTERED = "entries_filtered"
    ENTRIES_DROPPED = "entries_dropped"


class ReasonCode(StrEnum):
    """A documented code for why a record has its status."""

    EXCEPTION = "exception"
    MISSING_FILE = "missing_file"
    PERMISSION_DENIED = "permission_denied"
    TIMEOUT = "timeout"
    DISCOVERY_INCOMPLETE = "discovery_incomplete"
    CONTEXTS_FAILED = "contexts_failed"
    NO_OUTPUT_ACCEPTED = "no_output_accepted"
    SESSION_CONFLICT = "session_conflict"
    VERDICT_FAILED = "verdict_failed"
    UNAVAILABLE = "unavailable"
    CONFIGURATION = "configuration"
    TRUNCATED = "truncated"
    NOT_QUERIED = "not_queried"


class SkippedEventReason(StrEnum):
    """Why the discovery of a pass read an event and did not return it on purpose: a name of ``skipped_events``.

    ``event_types`` does not select its type (filtered), it is not a valid event (malformed), an earlier event that is
    neither had the same source and id (redeliveries), or a later event of the same workload attempt replaced it
    (superseded).
    """

    FILTERED = "filtered"
    MALFORMED = "malformed"
    REDELIVERIES = "redeliveries"
    SUPERSEDED = "superseded"


# Each kind has its own values, so these tables are written out; tests check their kinds against Kind and their
# sources against SignalSource. They hold plain strings, as a record read from JSON does.
STATUSES_BY_KIND: dict[str, frozenset[str]] = {
    Kind.PASS_STARTED.value: frozenset({"started"}),
    Kind.HEARTBEAT.value: frozenset({"running"}),
    Kind.CONTEXT_STARTED.value: frozenset({"started"}),
    Kind.CONTEXT_FINISHED.value: frozenset({"attributed", "failed", "conflicted"}),
    Kind.EVIDENCE.value: frozenset({"ok", "empty", "partial", "collection_failed"}),
    Kind.INGESTION.value: frozenset({"accepted", "partial", "failed", "none_accepted", "not_sent"}),
    Kind.DELIVERY.value: frozenset({"acknowledged", "verified", "failed", "uncertain"}),
    Kind.PASS_FINISHED.value: frozenset({"succeeded", "partial", "failed", "interrupted", "no_work", "skipped"}),
    Kind.PROBE.value: frozenset({"ok", "failed", "unreachable"}),
}
SOURCES_BY_KIND: dict[str, frozenset[str]] = {
    **{kind: frozenset({SignalSource.REPORT.value}) for kind in STATUSES_BY_KIND},
    Kind.DELIVERY.value: frozenset({SignalSource.REPORT.value, SignalSource.PROBE.value}),
    Kind.PROBE.value: frozenset({SignalSource.PROBE.value, SignalSource.SCRAPE.value}),
}


class ReasonDetails(TypedDict):
    """The details of a reason: the class name of the error behind it, never its message.

    ``http_status`` is the HTTP error status of the source's response, when the error carries that response.
    """

    error_type: str
    http_status: NotRequired[int]


class Reason(TypedDict):
    """Why a record has its status: a value of ``ReasonCode`` and, for an error, its details."""

    code: str
    details: NotRequired[ReasonDetails]


class ExecutionIdentity(TypedDict):
    """The identity of the execution that a record describes, as its execution context gives it."""

    context_id: str
    scheduler: NotRequired[str]
    job_id: NotRequired[str]
    attempt_id: NotRequired[str]
    cluster: NotRequired[str]


class OperationalRecord(TypedDict):
    """One timestamped fact about operation: the fields of a record.

    ``kind``, ``component``, ``source`` and ``stage`` hold values of ``Kind``,
    ``Component``, ``SignalSource`` and ``Stage``, ``counts`` is keyed by
    values of ``Count`` or ``EvidenceCount``, by kind, and ``stage_ms`` by
    values of ``Stage``; a member is a ``str``, so it can stand for its value.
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
    execution: NotRequired[ExecutionIdentity]
    evidence_source: NotRequired[str]
    stage: NotRequired[str]
    stage_ms: NotRequired[dict[str, int]]
    progress_at: NotRequired[str]
    counts: NotRequired[dict[str, int | None]]
    skipped_events: NotRequired[dict[str, int | None]]
    duration_ms: NotRequired[int]
    reason: NotRequired[Reason]


class InvalidRecordError(BlueprintComponentError):
    """Raised by ``new_record`` for a record that breaks the format."""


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
_FIELDS_BY_KIND: dict[str, _KindFields] = {
    **{kind.value: _KindFields() for kind in Kind},
    Kind.PASS_STARTED.value: _KindFields(required=("pass_id", "seq"), optional=("config",)),
    Kind.HEARTBEAT.value: _KindFields(
        required=("pass_id", "seq", "stage"), optional=("config", "progress_at", "counts")
    ),
    Kind.CONTEXT_STARTED.value: _KindFields(required=("pass_id", "seq", "execution"), optional=("config",)),
    Kind.CONTEXT_FINISHED.value: _KindFields(
        required=("pass_id", "seq", "execution", "stage", "stage_ms", "duration_ms"), optional=("config", "reason")
    ),
    Kind.EVIDENCE.value: _KindFields(
        required=("pass_id", "seq", "execution", "evidence_source", "counts"), optional=("config", "reason")
    ),
    Kind.INGESTION.value: _KindFields(
        required=("pass_id", "seq", "execution", "evidence_source", "counts"), optional=("config",)
    ),
    Kind.PASS_FINISHED.value: _KindFields(
        required=("pass_id", "seq"),
        optional=("config", "stage", "stage_ms", "counts", "skipped_events", "duration_ms", "reason"),
    ),
}
_REQUIRED_BY_KIND = {kind: _REQUIRED + fields.required for kind, fields in _FIELDS_BY_KIND.items()}
_ALLOWED_BY_KIND = {
    kind: frozenset(_REQUIRED_BY_KIND[kind] + _OPTIONAL + fields.optional) for kind, fields in _FIELDS_BY_KIND.items()
}
_COMPONENTS = frozenset(component.value for component in Component)
_STAGES = frozenset(stage.value for stage in Stage)
_REASON_CODES = frozenset(code.value for code in ReasonCode)
_COUNTS = tuple(count.value for count in Count)
# The names of the counts of each kind whose counts are not those of a pass.
_COUNTS_BY_KIND = {
    Kind.EVIDENCE.value: (EvidenceCount.OBSERVATIONS_COLLECTED.value,),
    Kind.INGESTION.value: tuple(count.value for count in EvidenceCount),
}
_SKIPPED_EVENT_REASONS = tuple(reason.value for reason in SkippedEventReason)
_REASON_FIELDS = frozenset(Reason.__annotations__)
_DETAILS_FIELDS = frozenset(ReasonDetails.__annotations__)
_HTTP_STATUSES = range(400, 600)
# In the order that ExecutionIdentity declares them, which is the order of the problems about their values.
_EXECUTION_FIELDS = tuple(ExecutionIdentity.__annotations__)
# An ASCII Python class name.
_ERROR_TYPE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}")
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
    ("evidence_source", _LABEL),
)
_MAX_QUOTED_NAME = 64
# The top of the integer range that RFC 8259 calls interoperable: a reader that reads numbers as doubles holds every
# integer up to it exactly.
_MAX_COUNT = 2**53 - 1


def new_record(
    kind: Kind,
    *,
    installation_id: str,
    component: Component,
    status: str,
    path: str | None = None,
    source: SignalSource = SignalSource.REPORT,
    observed_at: str | None = None,
    pass_id: str | None = None,
    seq: int | None = None,
    config: str | None = None,
    execution: ExecutionIdentity | None = None,
    evidence_source: str | None = None,
    stage: Stage | None = None,
    stage_ms: dict[str, int] | None = None,
    progress_at: str | None = None,
    counts: dict[str, int | None] | None = None,
    skipped_events: dict[str, int | None] | None = None,
    duration_ms: int | None = None,
    reason: Reason | None = None,
) -> OperationalRecord:
    """Build a record and validate it. Raises InvalidRecordError if it breaks the format.

    ``schema_version`` and ``record_id`` are generated, and ``observed_at`` is
    the current time unless it is given. ``path`` has no default, so an
    unlabeled run is never reported as production. An optional field that is
    None is left out, and a None count in ``counts`` or ``skipped_events`` is
    kept, as null. Giving ``schema_version``, ``record_id`` or a keyword that
    is not a field raises TypeError.
    """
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
    optional = {
        "path": path,
        "pass_id": pass_id,
        "seq": seq,
        "config": config,
        "execution": execution,
        "evidence_source": evidence_source,
        "stage": stage,
        "stage_ms": stage_ms,
        "progress_at": progress_at,
        "counts": counts,
        "skipped_events": skipped_events,
        "duration_ms": duration_ms,
        "reason": reason,
    }
    record.update({key: value for key, value in optional.items() if value is not None})
    problems = validate_record(record)
    if problems:
        raise InvalidRecordError("; ".join(problems))
    return cast(OperationalRecord, record)


def error_reason(code: ReasonCode, error: BaseException, *, http_status: int | None = None) -> Reason:
    """Return a reason with ``code``, the class name of ``error``, never its message, and ``http_status``.

    The details are left out when records do not accept the class name, and ``http_status`` when it is not an HTTP
    error status, from 400 to 599, so the reason is always valid.
    """
    reason: Reason = {"code": code}
    details: ReasonDetails = {"error_type": type(error).__name__}
    if not _details_problems(details):
        reason["details"] = details
        if _is_http_error_status(http_status):
            details["http_status"] = http_status
    return reason


def is_count(value: object) -> TypeGuard[int]:
    """Return True if records accept ``value`` as a count: an integer from 0 to 2^53 - 1 that is not a bool."""
    return isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= _MAX_COUNT


def is_label(value: object) -> TypeGuard[str]:
    """Return True if records accept ``value`` as a label: the label format, and no credential-like text."""
    return isinstance(value, str) and _LABEL.fullmatch(value) is not None and not contains_credential(value)


def is_identifier(value: object) -> bool:
    """Return True if records accept ``value`` as an identifier: the identifier format, and no credential-like text."""
    return isinstance(value, str) and _IDENTIFIER.fullmatch(value) is not None and not contains_credential(value)


def validate_record(record: object) -> list[str]:
    """Return the problems of ``record``. An empty list means that it is valid.

    A value that is not a dict, or a record of an undocumented kind, gets that
    one problem only. A label, identifier or ``error_type`` that contains
    credential-like text is rejected. Problems never quote a value, and quote a
    field name only when it has at most 64 printable ASCII characters and no
    credential-like text.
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
        ("stage", _STAGES, ""),
    ):
        if key in record and _as_choice(record[key], choices) is None:
            problems.append(f"{key} must be one of {sorted(choices)}{suffix}")
    return problems + _format_problems(record) + _value_problems(record, kind)


def _format_problems(record: dict[str, object]) -> list[str]:
    """Return the problems of the labels, identifiers, ``seq``, ``duration_ms`` and timestamps of ``record``."""
    problems: list[str] = []
    for key, pattern in _FORMATS:
        if key in record:
            problems += _text_problems(key, record[key], pattern)
    if "execution" in record:
        problems += _execution_problems(record["execution"])
    for key in ("seq", "duration_ms"):
        if key in record and not is_count(record[key]):
            problems.append(f"{key} must be an integer from 0 to {_MAX_COUNT}")
    for key in ("observed_at", "progress_at"):
        if key in record and not _is_timestamp(record[key]):
            problems.append(f"{key} must be a YYYY-MM-DDTHH:MM:SS.mmmZ timestamp")
    return problems


def _text_problems(key: str, value: object, pattern: re.Pattern[str]) -> list[str]:
    """Return the problems of ``value``, the text of ``key``: a mismatch of ``pattern``, or credential-like text."""
    if not (isinstance(value, str) and pattern.fullmatch(value)):
        return [f"{key} must match {pattern.pattern}"]
    if contains_credential(value):  # after the format check, so it reads text of a bounded length only
        return [f"{key} contains credential-like text"]
    return []


def _execution_problems(execution: object) -> list[str]:
    """Return the problems of ``execution``, the identity of the execution that a record describes."""
    if not isinstance(execution, dict):
        return ["execution must be an object"]
    problems = [
        f"execution has an undocumented name {_shown(key)}"
        for key in execution
        if _as_choice(key, _EXECUTION_FIELDS) is None
    ]
    if "context_id" not in execution:
        problems.append("execution.context_id is required")
    for key in _EXECUTION_FIELDS:
        if key in execution:
            problems += _text_problems(f"execution.{key}", execution[key], _IDENTIFIER)
    return problems


def _value_problems(record: dict[str, object], kind: str) -> list[str]:
    """Return the problems of the ``counts``, ``skipped_events``, ``stage_ms`` and ``reason`` of a record of ``kind``."""
    problems: list[str] = []
    if "counts" in record:
        problems += _measured_counts_problems("counts", record["counts"], _COUNTS_BY_KIND.get(kind, _COUNTS))
    if "skipped_events" in record:
        problems += _measured_counts_problems("skipped_events", record["skipped_events"], _SKIPPED_EVENT_REASONS)
    if "stage_ms" in record:
        problems += _named_counts_problems("stage_ms", record["stage_ms"], _STAGES)
    if "reason" in record:
        problems += _reason_problems(record["reason"])
    return problems


def _measured_counts_problems(field: str, value: object, names: Collection[str]) -> list[str]:
    """Return the problems of ``value``, the object of ``field`` that gives every one of ``names``.

    Each name has a count, or None when the producer could not measure it.
    """
    if not isinstance(value, dict):
        return [f"{field} must be an object"]
    given = {_as_choice(name, names) for name in value}
    # Only a documented name can be None, so a None of another name is still reported as undocumented.
    measured = {name: count for name, count in value.items() if count is not None or _as_choice(name, names) is None}
    return _named_counts_problems(field, measured, names) + [
        f"{field}.{name} is required" for name in names if name not in given
    ]


def _named_counts_problems(field: str, value: object, names: Collection[str]) -> list[str]:
    """Return the problems of ``value``, the object of ``field`` that holds a count for each of some ``names``."""
    if not isinstance(value, dict):
        return [f"{field} must be an object"]
    problems: list[str] = []
    for name, count in value.items():
        choice = _as_choice(name, names)
        if choice is None:
            problems.append(f"{field} has an undocumented name {_shown(name)}")
        elif not is_count(count):
            problems.append(f"{field}.{choice} must be an integer from 0 to {_MAX_COUNT}")
    return problems


def _reason_problems(reason: object) -> list[str]:
    """Return the problems of ``reason``: its ``code``, and its ``details`` when it has them."""
    if not isinstance(reason, dict) or not reason.keys() <= _REASON_FIELDS:
        return ["reason must be an object with code and, optionally, details"]
    problems: list[str] = []
    if _as_choice(reason.get("code"), _REASON_CODES) is None:
        problems.append(f"reason.code must be one of {sorted(_REASON_CODES)}")
    if "details" in reason:
        problems += _details_problems(reason["details"])
    return problems


def _details_problems(details: object) -> list[str]:
    """Return the problems of the ``details`` of a reason."""
    if not isinstance(details, dict) or "error_type" not in details or not details.keys() <= _DETAILS_FIELDS:
        return ["reason.details must be an object with error_type and, optionally, http_status"]
    problems = _text_problems("reason.details.error_type", details["error_type"], _ERROR_TYPE)
    if "http_status" in details and not _is_http_error_status(details["http_status"]):
        problems.append("reason.details.http_status must be an integer from 400 to 599")
    return problems


def _is_http_error_status(value: object) -> bool:
    """Return True if ``value`` is an HTTP error status: an integer from 400 to 599 that is not a bool."""
    return is_count(value) and value in _HTTP_STATUSES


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
