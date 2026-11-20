# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Derive the health of one monitored check from operational records.

A check is one thing an operator expects to work, such as "passes of the
hourly configuration on the production path" or "delivery to the results
output". Producers only report facts (``operations.records``). A Hub
evaluates each check with ``derive_health`` from the latest conclusive record
for the check and the check's ``Expectation``, which the caller supplies.
Health is never reported by producers, so changing an expectation never needs
a producer release.

Feed each check the right records. Pass checks use ``pass_finished`` records
of one configuration. Output and connector checks use pass summaries
(``delivery`` or ``evidence`` records without ``execution``), never single
attempts, so a later success cannot hide an earlier failure in the same pass.
Component checks use ``probe`` records; when the latest probe could not reach
the component, pass the latest conclusive probe as ``latest`` and the reason as
``collection_error``.

Rule reference: the Health section of ``blueprint/docs/operational_status.md``.
``derive_health`` applies its numbered rules in order, in helpers that name
the rule they apply, and the first rule that decides gives the assessment.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import NotRequired, TypedDict, cast
from zoneinfo import ZoneInfo

from attribution_blueprint.operations.records import (
    REASON_CODES,
    SCHEMA_VERSION,
    STATUSES_BY_KIND,
    InvalidTimestampError,
    Kind,
    OperationsError,
    Window,
    is_timezone,
    parse_timestamp,
    utc_timestamp,
)


class HealthState(StrEnum):
    """The health of one check, as its assessment gives it."""

    HEALTHY = "healthy"
    FAILED = "failed"
    UNKNOWN = "unknown"
    NOT_REPORTING = "not_reporting"
    NOT_CONFIGURED = "not_configured"
    NOT_APPLICABLE = "not_applicable"


# Built from the enum, so the two never disagree.
HEALTH_STATES: tuple[HealthState, ...] = tuple(HealthState)
CLOCK_SKEW_TOLERANCE = timedelta(minutes=5)
_DAY_SECONDS = 24 * 3600
_MS_PER_SECOND = 10**3
# The flags of an Expectation, each True or False.
_FLAGS = ("applicable", "enabled", "required")

# (kind, status) facts that establish health. Every other fact is indeterminate.
HEALTHY_FACTS: frozenset[tuple[Kind, str]] = frozenset(
    {
        (Kind.PASS_FINISHED, "succeeded"),
        (Kind.PASS_FINISHED, "no_work"),
        (Kind.CONTEXT_FINISHED, "attributed"),
        (Kind.EVIDENCE, "ok"),
        (Kind.DELIVERY, "acknowledged"),
        (Kind.DELIVERY, "verified"),
        (Kind.PROBE, "ok"),
    }
)
FAILED_FACTS: frozenset[tuple[Kind, str]] = frozenset(
    {
        (Kind.PASS_FINISHED, "failed"),
        (Kind.PASS_FINISHED, "partial"),
        (Kind.CONTEXT_FINISHED, "failed"),
        (Kind.EVIDENCE, "collection_failed"),
        (Kind.EVIDENCE, "not_sent"),
        (Kind.EVIDENCE, "unavailable"),
        (Kind.DELIVERY, "failed"),
        (Kind.PROBE, "failed"),
    }
)


class Expectation(TypedDict):
    """What the installation owner expects from one check."""

    applicable: bool
    enabled: bool
    required: bool
    # Maximum time without a record before the check is not reporting, as a
    # positive whole number of seconds. None means on-demand: no deadline, so
    # silence is not a failure.
    deadline_seconds: int | None
    # IANA time zone of a launcher that starts passes at the same local time
    # every day or every few days. The deadline's whole days are calendar days on
    # its clocks; see rule 4. Without it, or for a zone that this system's time
    # zone database does not know, the deadline is elapsed time.
    timezone: NotRequired[str]
    # When the deadline clock starts: when the check became expected, as a
    # record timestamp. A record older than this counts from this time instead.
    expected_since: NotRequired[str]
    # Maintenance windows that have started, with record timestamps, each
    # ending after it starts. They pause the deadline of a check that is not
    # already late; see rule 4.
    maintenance: NotRequired[list[Window]]
    # Context added to the explanation, such as a retirement or a maintenance window.
    note: NotRequired[str]


class Assessment(TypedDict):
    """One check's health: its state, why, and the status and time of its latest record.

    ``last_status`` and ``last_observed_at`` are None without a record, for a
    record whose schema_version, kind, status or reason code is not
    documented, and for a record whose time is not a valid timestamp, so they
    only ever hold documented values.
    """

    state: HealthState
    explanation: str
    last_status: str | None
    last_observed_at: str | None


class InvalidExpectationError(OperationsError):
    """Raised by ``derive_health`` for a malformed expectation, before any rule applies."""


def derive_health(
    latest: Mapping[str, object] | None,
    now: datetime,
    expectation: Expectation,
    *,
    collection_error: str | None = None,
    idle_at: str | None = None,
) -> Assessment:
    """Assess one check from its latest conclusive record.

    ``latest`` is a record that passed ``validate_record``, or None. It is not
    validated again, which keeps each assessment fast. Rule 3 only checks
    that its schema_version, kind, status and reason code are documented: a
    record that fails that check is unknown, with a fixed explanation, so it
    never reads healthy and none of its values reach the assessment.

    ``now`` must be timezone-aware. ``collection_error`` is a short, already
    safe description of why the Hub could not collect this check's records.
    Any string, even an empty one, is a collection error; None means that the
    Hub could collect. ``idle_at`` is the time of the newest pass that found
    no work, for a connector or output check that such a pass keeps fresh; a
    value that is not a record timestamp is ignored.

    Raises InvalidTimestampError when ``now`` has no UTC offset. Raises
    InvalidExpectationError when ``applicable``, ``enabled`` or ``required``
    is not a bool, ``deadline_seconds`` is not None or a positive integer, or
    ``expected_since`` or a maintenance window is malformed. Both are raised
    before any rule applies, so a mistake is reported rather than skipped. An
    unknown ``timezone`` is not an error: whole days then count as elapsed
    time.
    """
    if now.utcoffset() is None:
        raise InvalidTimestampError("now must be timezone-aware")
    _check_flags_and_deadline(expectation)
    since, windows = _expected_since(expectation), _windows(expectation.get("maintenance"))
    problem = None if latest is None else _format_problem(latest)
    observed = None if latest is None or problem is not None else _optional_time(latest.get("observed_at"))
    # An assessment shows a record's status and time only when rule 3 can read the record and its time.
    shown = latest if observed is not None else None
    if (assessment := _assess_applicability(shown, expectation)) is not None:
        return assessment
    if (assessment := _assess_format(problem, expectation)) is not None:
        return assessment
    idle = _optional_time(idle_at)
    if (assessment := _assess_clock(latest, expectation, now=now, observed=observed, idle=idle)) is not None:
        return assessment
    reference = _reference_time(observed=observed, since=since, idle=idle)
    due = _due_time(latest, expectation, windows, observed=observed, reference=reference)
    late = expectation["deadline_seconds"] is not None and (due is None or now > due)
    if latest is None:
        return _assess_without_record(expectation, collection_error, late=late, due=due, idle=idle, reference=reference)
    if (assessment := _assess_late(latest, expectation, collection_error, late=late)) is not None:
        return assessment
    if (assessment := _assess_collection_error(latest, expectation, collection_error)) is not None:
        return assessment
    return _assess_latest_fact(latest, expectation)


def _assess_applicability(shown: Mapping[str, object] | None, expectation: Expectation) -> Assessment | None:
    """Apply rules 1 and 2: assess a check that does not apply, or is disabled, from its expectation alone.

    ``shown`` is the latest record when rule 3 can read it and its time, and None otherwise.
    """
    note = expectation.get("note")
    if not expectation["applicable"]:
        return _assess(HealthState.NOT_APPLICABLE, note or "the check does not apply to this installation", shown)
    if expectation["enabled"]:
        return None
    if expectation["required"]:
        return _assess(HealthState.FAILED, _noted("a required check is not configured", note), shown)
    return _assess(HealthState.NOT_CONFIGURED, _noted("the optional feature is disabled", note), shown)


def _assess_format(problem: str | None, expectation: Expectation) -> Assessment | None:
    """Apply rule 3: give unknown for a record whose schema_version, kind, status or reason code is not documented.

    ``problem`` is the fixed explanation from ``_format_problem``, or None for
    a record that rule 3 can read. The assessment shows none of the record's
    values.
    """
    if problem is None:
        return None
    return _assess(HealthState.UNKNOWN, _noted(problem, expectation.get("note")), None)


def _assess_clock(
    latest: Mapping[str, object] | None,
    expectation: Expectation,
    *,
    now: datetime,
    observed: datetime | None,
    idle: datetime | None,
) -> Assessment | None:
    """Apply rule 3 to times: give unknown for a record time that is invalid or in the future, or a future idle pass.

    ``observed`` is the record's parsed time, None when it is not a valid
    timestamp. The future starts ``CLOCK_SKEW_TOLERANCE`` after ``now``.
    """
    note = expectation.get("note")
    if latest is not None and observed is None:
        return _assess(HealthState.UNKNOWN, _noted("the record time is not a valid timestamp", note), None)
    if observed is not None and observed - now > CLOCK_SKEW_TOLERANCE:
        explanation = "the record time is in the future; check the producer clock"
        return _assess(HealthState.UNKNOWN, _noted(explanation, note), latest)
    if idle is not None and idle - now > CLOCK_SKEW_TOLERANCE:
        explanation = "the latest pass that found no work is in the future; check the producer clock"
        return _assess(HealthState.UNKNOWN, _noted(explanation, note), latest)
    return None


def _reference_time(*, observed: datetime | None, since: datetime | None, idle: datetime | None) -> datetime | None:
    """Return when rule 4's deadline starts: the latest of the record, ``expected_since`` and the idle pass."""
    return max((moment for moment in (observed, since, idle) if moment is not None), default=None)


def _due_time(
    latest: Mapping[str, object] | None,
    expectation: Expectation,
    windows: Sequence[tuple[datetime, datetime]],
    *,
    observed: datetime | None,
    reference: datetime | None,
) -> datetime | None:
    """Return when the check becomes late under rule 4, or None without a deadline or a time to count it from."""
    deadline = expectation["deadline_seconds"]
    if deadline is None or reference is None:
        return None
    started = _pass_start(latest, reference, deadline) if reference == observed else None
    return _due(reference, deadline, windows, _calendar_zone(expectation), started)


def _assess_without_record(
    expectation: Expectation,
    collection_error: str | None,
    *,
    late: bool,
    due: datetime | None,
    idle: datetime | None,
    reference: datetime | None,
) -> Assessment:
    """Apply rule 5: assess a check that has no record yet.

    It is unknown, or not_reporting once it is late and the Hub could collect.
    """
    note = expectation.get("note")
    if collection_error is not None:
        return _assess(HealthState.UNKNOWN, _noted(_collection_note(collection_error), note), None)
    if expectation["deadline_seconds"] is None:
        explanation = "no record yet, and the check has no reporting deadline"
        return _assess(HealthState.UNKNOWN, _noted(explanation, note), None)
    if late:
        return _assess(HealthState.NOT_REPORTING, _noted("no record has been received", note), None)
    if idle is not None and idle == reference:
        explanation = f"no record yet; the latest pass, at {utc_timestamp(idle)}, found no work"
        return _assess(HealthState.UNKNOWN, _noted(explanation, note), None)
    explanation = f"waiting for the first record, due by {utc_timestamp(due)}"
    return _assess(HealthState.UNKNOWN, _noted(explanation, note), None)


def _assess_late(
    latest: Mapping[str, object], expectation: Expectation, collection_error: str | None, *, late: bool
) -> Assessment | None:
    """Apply rule 6: assess a late check that has a record as not_reporting.

    The assessment keeps the last status and names a collection error.
    """
    if not late:
        return None
    deadline = expectation["deadline_seconds"]
    stale = f"no record within the {deadline} s reporting deadline"
    zone = _calendar_zone(expectation)
    if zone is not None and deadline >= _DAY_SECONDS:
        stale += f" on {zone.key} clocks"
    if collection_error is not None:
        stale += f"; {_collection_note(collection_error)}"
    return _assess(HealthState.NOT_REPORTING, _noted(stale, expectation.get("note")), latest)


def _assess_collection_error(
    latest: Mapping[str, object], expectation: Expectation, collection_error: str | None
) -> Assessment | None:
    """Apply rule 7: give unknown for a fresh record when the Hub could not collect."""
    if collection_error is None:
        return None
    return _assess(HealthState.UNKNOWN, _noted(_collection_note(collection_error), expectation.get("note")), latest)


def _assess_latest_fact(latest: Mapping[str, object], expectation: Expectation) -> Assessment:
    """Apply rule 8: decide from the kind and status of the latest record.

    A failure or an unreachable probe names its reason code. Rule 3 has read
    ``latest``, so its kind, status and reason code are documented values.
    """
    note = expectation.get("note")
    fact = (latest.get("kind"), latest.get("status"))
    code = _reason_code(latest)
    detail = "" if code is None else f" ({code})"
    if fact in HEALTHY_FACTS:
        return _assess(HealthState.HEALTHY, _noted(f"latest {fact[0]} is {fact[1]}", note), latest)
    if fact in FAILED_FACTS:
        return _assess(HealthState.FAILED, _noted(f"latest {fact[0]} is {fact[1]}{detail}", note), latest)
    if fact == (Kind.PROBE, "unreachable"):
        return _assess(HealthState.UNKNOWN, _noted(f"the Hub could not reach the component{detail}", note), latest)
    explanation = f"latest {fact[0]} status {fact[1]} does not establish health"
    return _assess(HealthState.UNKNOWN, _noted(explanation, note), latest)


def _due(
    reference: datetime,
    deadline: int,
    windows: Sequence[tuple[datetime, datetime]],
    zone: ZoneInfo | None,
    started: datetime | None = None,
) -> datetime:
    """Return when a check whose reference time is ``reference`` becomes late, given the windows that have started.

    ``started`` is when the pass that ended at ``reference`` began; see
    ``_after_pass``.

    A window that starts before the check is due pauses it and restarts the
    clock at the window's end. A window that starts after the check was
    already due changes nothing, so a missed deadline is never erased. A
    window never makes the check due sooner: near a daylight-saving change,
    calendar days counted from the window's end can end before those counted
    from ``reference`` or ``started``.
    """
    due = _after(reference, deadline, zone) if started is None else _after_pass(started, reference, deadline, zone)
    for start, end in windows:
        if end <= reference:
            continue
        if start > due:
            break
        due = max(due, _after(end, deadline, zone))
    return due


def _after_pass(started: datetime, finished: datetime, deadline: int, zone: ZoneInfo | None) -> datetime:
    """Return when a check is due after a pass that ran from ``started`` to ``finished``.

    Calendar days count from the start, as the launcher schedules passes, and
    the pass's duration is added back as elapsed time, so a pass that runs
    while the clocks change is not judged by its shifted finish time. As in
    ``_after``, a due time past the last representable time never comes.
    """
    try:
        return _after(started, deadline, zone) + (finished - started)
    except OverflowError:
        return datetime.max.replace(tzinfo=UTC)


def _after(moment: datetime, seconds: int, zone: ZoneInfo | None) -> datetime:
    """Return ``moment`` plus ``seconds``. With ``zone``, whole days are calendar days on its clocks.

    One calendar day after 03:30 is 03:30 the next day: 23 or 25 hours later
    across a daylight-saving change. A clock time that does not exist that day
    counts with the offset before the change, and an ambiguous one is its first
    occurrence. The remaining seconds are elapsed time, so a deadline shorter
    than a day never moves with the clocks and never falls before ``moment``. A
    time that the calendar cannot represent falls back to elapsed time, and a
    deadline past the last representable time never comes.
    """
    days, rest = divmod(seconds, _DAY_SECONDS)
    if zone is not None and days:
        try:
            moment = (moment.astimezone(zone) + timedelta(days=days)).astimezone(UTC)
            seconds = rest
        except OverflowError:
            pass
    try:
        return moment + timedelta(seconds=seconds)
    except OverflowError:
        return datetime.max.replace(tzinfo=UTC)


def _pass_start(latest: Mapping[str, object] | None, finished: datetime, deadline: int) -> datetime | None:
    """Return when the pass that ``latest`` reports finished began, from its ``duration_ms``, or None.

    A start before the first time the calendar can represent is also None, so
    the deadline counts from the finish.
    """
    if latest is None or latest.get("kind") != Kind.PASS_FINISHED:
        return None
    duration = latest.get("duration_ms")
    if isinstance(duration, bool) or not isinstance(duration, int) or not 0 <= duration <= deadline * _MS_PER_SECOND:
        return None
    try:
        return finished - timedelta(milliseconds=duration)
    except OverflowError:
        return None


def _format_problem(latest: Mapping[str, object]) -> str | None:
    """Return why rule 3 cannot read ``latest``, as a fixed explanation that never quotes it, or None when it can.

    These few checks are not ``validate_record``; they keep a record whose
    meaning this format does not define from deciding a check.
    """
    if latest.get("schema_version") != SCHEMA_VERSION:
        return "the record's schema_version is not a documented version"
    kind, status = latest.get("kind"), latest.get("status")
    if not isinstance(kind, str) or kind not in STATUSES_BY_KIND:
        return "the record's kind is not a documented kind"
    if not isinstance(status, str) or status not in STATUSES_BY_KIND[kind]:
        return "the record's status is not a documented status of its kind"
    code = _reason_code(latest)
    if code is not None and (not isinstance(code, str) or code not in REASON_CODES):
        return "the record's reason code is not a documented reason code"
    return None


def _reason_code(latest: Mapping[str, object]) -> object:
    """Return the record's ``reason.code`` as it is, or None when it has none."""
    reason = latest.get("reason")
    return reason.get("code") if isinstance(reason, Mapping) else None


def _calendar_zone(expectation: Expectation) -> ZoneInfo | None:
    """Return the zone on whose clocks the deadline's whole days count, or None when the deadline is elapsed time."""
    name = expectation.get("timezone")
    return ZoneInfo(name) if is_timezone(name) else None


def _check_flags_and_deadline(expectation: Expectation) -> None:
    """Raise InvalidExpectationError unless the flags are bools and the deadline is None or a positive integer."""
    for flag in _FLAGS:
        if not isinstance(expectation.get(flag), bool):
            raise InvalidExpectationError(f"{flag} must be True or False")
    if "deadline_seconds" not in expectation or not _is_deadline(expectation["deadline_seconds"]):
        raise InvalidExpectationError("deadline_seconds must be a positive integer or None")


def _is_deadline(value: object) -> bool:
    return value is None or (isinstance(value, int) and not isinstance(value, bool) and value > 0)


def _expected_since(expectation: Expectation) -> datetime | None:
    """Return when the check became expected, or None.

    Raises InvalidExpectationError unless it is a record timestamp.
    """
    value = expectation.get("expected_since")
    if value is None:
        return None
    try:
        return parse_timestamp(value)
    except InvalidTimestampError as error:
        raise InvalidExpectationError("expected_since must be a YYYY-MM-DDTHH:MM:SS.mmmZ timestamp") from error


def _windows(raw: object) -> list[tuple[datetime, datetime]]:
    """Return the maintenance windows as (start, end) pairs in time order, merged where they overlap or touch.

    Raises InvalidExpectationError unless ``raw`` is None or a list of valid windows.
    """
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise InvalidExpectationError("maintenance must be a list of windows")
    merged: list[tuple[datetime, datetime]] = []
    for start, end in sorted(_window(window) for window in raw):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def _window(window: object) -> tuple[datetime, datetime]:
    """Return one maintenance window as (start, end). Raises InvalidExpectationError if it is malformed."""
    if not isinstance(window, Mapping):
        raise InvalidExpectationError("each maintenance window must be an object with start and end")
    try:
        start, end = parse_timestamp(window.get("start")), parse_timestamp(window.get("end"))
    except InvalidTimestampError as error:
        raise InvalidExpectationError(
            "maintenance window start and end must be YYYY-MM-DDTHH:MM:SS.mmmZ timestamps"
        ) from error
    if end <= start:
        raise InvalidExpectationError("a maintenance window must end after it starts")
    return start, end


def _collection_note(collection_error: str) -> str:
    """Name a collection error in an explanation. One without a description, such as an empty message, still counts."""
    return f"collection error: {collection_error}" if collection_error else "collection error (no description)"


def _noted(explanation: str, note: str | None) -> str:
    return f"{explanation}; {note}" if note else explanation


def _optional_time(value: object) -> datetime | None:
    if value is None:
        return None
    try:
        return parse_timestamp(value)
    except InvalidTimestampError:
        return None


def _assess(state: HealthState, explanation: str, latest: Mapping[str, object] | None) -> Assessment:
    """Build an assessment that shows the status and time of ``latest``.

    ``latest`` is None, or a record that rule 3 can read and whose time is
    valid, so its status and time are documented strings.
    """
    return {
        "state": state,
        "explanation": explanation,
        "last_status": None if latest is None else cast(str, latest["status"]),
        "last_observed_at": None if latest is None else cast(str, latest["observed_at"]),
    }
