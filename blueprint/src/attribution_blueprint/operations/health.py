# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Derive the health of one monitored check from operational records.

A check is one thing an operator expects to work, such as "passes of the
hourly configuration on the production path" or "delivery to the results
output". Producers only report facts (``operations.records``). The health
rules supplied for the monitoring stack evaluate each check from the latest
conclusive record for the check and the check's ``Expectation``.
``derive_health`` is the reference implementation of those rules and the
oracle for their tests; its caller supplies the record and the expectation.
Health is never reported by producers, so changing an expectation never needs
a producer release.

Feed each check the right records. Pass checks use ``pass_finished`` records
of one configuration, other than ``skipped`` ones: a configuration that never ran
has not reported, so pass its latest pass that did run. Output and connector checks use pass summaries
(``delivery`` or ``evidence`` records without ``execution``), never single
attempts, so a later success cannot hide an earlier failure in the same pass.
Component checks use ``probe`` records; when the latest probe could not reach
the component, pass the latest conclusive probe as ``latest`` and the reason as
``collection_error``.

Rule reference: the Health section of ``blueprint/docs/operational_status.md``.
``derive_health`` applies its numbered rules in order, in methods of one
object per assessment that name the rule they apply, and the first rule that
decides gives the assessment.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import NotRequired, TypedDict, cast
from zoneinfo import ZoneInfo

from attribution_blueprint.operations.records import (
    _REASON_CODE_VALUES,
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

# (kind, status) facts that establish health. Every other fact is indeterminate. Like the tables of the record format,
# the facts and the values below hold plain strings, so the rules compare a record's values only with plain strings;
# see records.STATUSES_BY_KIND.
HEALTHY_FACTS: frozenset[tuple[str, str]] = frozenset(
    {
        (Kind.PASS_FINISHED.value, "succeeded"),
        (Kind.PASS_FINISHED.value, "no_work"),
        (Kind.CONTEXT_FINISHED.value, "attributed"),
        (Kind.EVIDENCE.value, "ok"),
        (Kind.DELIVERY.value, "acknowledged"),
        (Kind.DELIVERY.value, "verified"),
        (Kind.PROBE.value, "ok"),
    }
)
FAILED_FACTS: frozenset[tuple[str, str]] = frozenset(
    {
        (Kind.PASS_FINISHED.value, "failed"),
        (Kind.PASS_FINISHED.value, "partial"),
        (Kind.CONTEXT_FINISHED.value, "failed"),
        (Kind.EVIDENCE.value, "collection_failed"),
        (Kind.EVIDENCE.value, "not_sent"),
        (Kind.EVIDENCE.value, "unavailable"),
        (Kind.DELIVERY.value, "failed"),
        (Kind.PROBE.value, "failed"),
    }
)
# The fact of a probe that could not reach the component, and the kind of record that gives a pass's duration.
_UNREACHABLE_PROBE = (Kind.PROBE.value, "unreachable")
_PASS_FINISHED_KIND = Kind.PASS_FINISHED.value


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

    ``derive_health`` gives ``state`` as a ``HealthState`` member, which
    equals its plain value and dumps to it as JSON. Compare it with a member
    or a string, as an assessment read from JSON holds the plain value. A
    serializer that accepts only exact types, such as ``yaml.safe_dump``,
    needs the plain value, which ``str()`` gives.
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
    safe description of why monitoring could not collect this check's
    records. Any string, even an empty one, is a collection error; None means
    that monitoring could collect them. ``idle_at`` is the time of the newest pass that found
    no work, for a connector or output check that such a pass keeps fresh; a
    value that is not a record timestamp is ignored.

    Raises InvalidTimestampError when ``now`` has no UTC offset. Raises
    InvalidExpectationError when ``applicable``, ``enabled`` or ``required``
    is not a bool, ``deadline_seconds`` is not None or a positive integer, or
    ``expected_since``, ``maintenance`` or a maintenance window is
    malformed; an explicit None for ``expected_since`` or ``maintenance`` is
    malformed, and only an omitted key means none. Both are raised
    before any rule applies, so a mistake is reported rather than skipped. An
    unknown ``timezone`` is not an error: whole days then count as elapsed
    time.
    """
    # By position, as keyword arguments would make creating the object slower.
    return _HealthRules(latest, now, expectation, collection_error, idle_at).assess()


class _HealthRules:
    """Apply the numbered health rules, in order, to one check's latest record and expectation at one moment."""

    def __init__(
        self,
        latest: Mapping[str, object] | None,
        now: datetime,
        expectation: Expectation,
        collection_error: str | None,
        idle_at: str | None,
    ) -> None:
        """Check ``now`` and the expectation as ``derive_health`` documents, then read the record as rule 3 does.

        ``_problem`` is the fixed explanation from ``_format_problem`` for a
        record that rule 3 cannot read. ``_observed`` is the record's parsed
        time: None without a record, for a record that rule 3 cannot read, and
        for a time that is not a valid timestamp.
        """
        if now.utcoffset() is None:
            raise InvalidTimestampError("now must be timezone-aware")
        _check_flags_and_deadline(expectation)
        # Only an omitted key is absent: an explicit None is malformed, as any other value that is not a timestamp or
        # a list of windows.
        self._since = _expected_since(expectation["expected_since"]) if "expected_since" in expectation else None
        self._windows = _windows(expectation["maintenance"]) if "maintenance" in expectation else []
        self._latest = latest
        self._now = now
        self._expectation = expectation
        self._note = expectation.get("note")
        self._collection_error = collection_error
        self._idle_at = idle_at
        problem = None if latest is None else _format_problem(latest)
        self._problem = problem
        self._observed = None if latest is None or problem is not None else _optional_time(latest.get("observed_at"))

    def assess(self) -> Assessment:
        """Return the assessment of the first rule that decides."""
        if (assessment := self._assess_applicability()) is not None:
            return assessment
        if (assessment := self._assess_format()) is not None:
            return assessment
        # Read here rather than in __init__, so a check that an earlier rule decides never parses it.
        idle = _optional_time(self._idle_at)
        if (assessment := self._assess_clock(idle)) is not None:
            return assessment
        reference = self._reference_time(idle)
        due = self._due_time(reference)
        late = self._expectation["deadline_seconds"] is not None and (due is None or self._now > due)
        latest = self._latest
        if latest is None:
            return self._assess_without_record(late=late, due=due, idle=idle, reference=reference)
        if (assessment := self._assess_late(late=late)) is not None:
            return assessment
        if (assessment := self._assess_collection_error()) is not None:
            return assessment
        return self._assess_latest_fact(latest)

    def _assess_applicability(self) -> Assessment | None:
        """Apply rules 1 and 2: assess a check that does not apply, or is disabled, from its expectation alone."""
        expectation = self._expectation
        # An assessment shows a record's status and time only when rule 3 can read the record and its time.
        shown = self._latest if self._observed is not None else None
        if not expectation["applicable"]:
            explanation = self._note or "the check does not apply to this installation"
            return _assess(HealthState.NOT_APPLICABLE, explanation, shown)
        if expectation["enabled"]:
            return None
        if expectation["required"]:
            return _assess(HealthState.FAILED, self._noted("a required check is not configured"), shown)
        return _assess(HealthState.NOT_CONFIGURED, self._noted("the optional feature is disabled"), shown)

    def _assess_format(self) -> Assessment | None:
        """Apply rule 3: give unknown for a record whose schema_version, kind, status or reason code is undocumented.

        The explanation is the fixed one from ``_format_problem``, and the
        assessment shows none of the record's values.
        """
        if self._problem is None:
            return None
        return _assess(HealthState.UNKNOWN, self._noted(self._problem), None)

    def _assess_clock(self, idle: datetime | None) -> Assessment | None:
        """Apply rule 3 to times: give unknown for an invalid or future record time, or a future idle pass.

        ``idle`` is the time of the latest pass that found no work, or None. The
        future starts ``CLOCK_SKEW_TOLERANCE`` after ``now``.
        """
        latest, observed, now = self._latest, self._observed, self._now
        if latest is not None and observed is None:
            return _assess(HealthState.UNKNOWN, self._noted("the record time is not a valid timestamp"), None)
        if observed is not None and observed - now > CLOCK_SKEW_TOLERANCE:
            explanation = "the record time is in the future; check the producer clock"
            return _assess(HealthState.UNKNOWN, self._noted(explanation), latest)
        if idle is not None and idle - now > CLOCK_SKEW_TOLERANCE:
            explanation = "the latest pass that found no work is in the future; check the producer clock"
            return _assess(HealthState.UNKNOWN, self._noted(explanation), latest)
        return None

    def _reference_time(self, idle: datetime | None) -> datetime | None:
        """Return when rule 4's deadline starts: the latest of the record, ``expected_since`` and the idle pass."""
        moments = [moment for moment in (self._observed, self._since, idle) if moment is not None]
        return max(moments) if moments else None

    def _due_time(self, reference: datetime | None) -> datetime | None:
        """Return when the check becomes late under rule 4, or None without a deadline or a time to count it from."""
        deadline = self._expectation["deadline_seconds"]
        if deadline is None or reference is None:
            return None
        started = _pass_start(self._latest, reference, deadline) if reference == self._observed else None
        return _due(reference, deadline, self._windows, _calendar_zone(self._expectation), started)

    def _assess_without_record(
        self, *, late: bool, due: datetime | None, idle: datetime | None, reference: datetime | None
    ) -> Assessment:
        """Apply rule 5: assess a check that has no record yet.

        It is unknown, or not_reporting once it is late and its records could be collected.
        """
        if self._collection_error is not None:
            return _assess(HealthState.UNKNOWN, self._noted(_collection_note(self._collection_error)), None)
        if self._expectation["deadline_seconds"] is None:
            explanation = "no record yet, and the check has no reporting deadline"
            return _assess(HealthState.UNKNOWN, self._noted(explanation), None)
        if late:
            return _assess(HealthState.NOT_REPORTING, self._noted("no record has been received"), None)
        if idle is not None and idle == reference:
            explanation = f"no record yet; the latest pass, at {utc_timestamp(idle)}, found no work"
            return _assess(HealthState.UNKNOWN, self._noted(explanation), None)
        explanation = f"waiting for the first record, due by {utc_timestamp(due)}"
        return _assess(HealthState.UNKNOWN, self._noted(explanation), None)

    def _assess_late(self, *, late: bool) -> Assessment | None:
        """Apply rule 6: assess a late check that has a record as not_reporting.

        The assessment keeps the last status and names a collection error.
        """
        if not late:
            return None
        deadline = self._expectation["deadline_seconds"]
        stale = f"no record within the {deadline} s reporting deadline"
        zone = _calendar_zone(self._expectation)
        if zone is not None and deadline >= _DAY_SECONDS:
            stale += f" on {zone.key} clocks"
        if self._collection_error is not None:
            stale += f"; {_collection_note(self._collection_error)}"
        return _assess(HealthState.NOT_REPORTING, self._noted(stale), self._latest)

    def _assess_collection_error(self) -> Assessment | None:
        """Apply rule 7: give unknown for a fresh record when the check's records could not be collected."""
        if self._collection_error is None:
            return None
        return _assess(HealthState.UNKNOWN, self._noted(_collection_note(self._collection_error)), self._latest)

    def _assess_latest_fact(self, latest: Mapping[str, object]) -> Assessment:
        """Apply rule 8: decide from the kind and status of ``latest``, the latest record.

        A failure or an unreachable probe names its reason code. Rule 3 has read
        the record, so its kind, status and reason code are documented values.
        """
        fact = (latest.get("kind"), latest.get("status"))
        code = _reason_code(latest)
        detail = "" if code is None else f" ({code})"
        if fact in HEALTHY_FACTS:
            return _assess(HealthState.HEALTHY, self._noted(f"latest {fact[0]} is {fact[1]}"), latest)
        if fact in FAILED_FACTS:
            return _assess(HealthState.FAILED, self._noted(f"latest {fact[0]} is {fact[1]}{detail}"), latest)
        if fact == _UNREACHABLE_PROBE:
            explanation = f"monitoring could not reach the component{detail}"
            return _assess(HealthState.UNKNOWN, self._noted(explanation), latest)
        explanation = f"latest {fact[0]} status {fact[1]} does not establish health"
        return _assess(HealthState.UNKNOWN, self._noted(explanation), latest)

    def _noted(self, explanation: str) -> str:
        return f"{explanation}; {self._note}" if self._note else explanation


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
    from ``reference``, ``started`` or the end of an overlapping window.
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
    if latest is None or latest.get("kind") != _PASS_FINISHED_KIND:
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
    if code is not None and (not isinstance(code, str) or code not in _REASON_CODE_VALUES):
        return "the record's reason code is not a documented reason code"
    return None


def _reason_code(latest: Mapping[str, object]) -> object:
    """Return the record's ``reason.code`` as it is, or None when it has none."""
    reason = latest.get("reason")
    # Most records have no reason, and this skips the slower Mapping check for them.
    if reason is None:
        return None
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


def _expected_since(value: object) -> datetime:
    """Return when the check became expected. Raises InvalidExpectationError unless ``value`` is a record timestamp."""
    try:
        return parse_timestamp(value)
    except InvalidTimestampError as error:
        raise InvalidExpectationError("expected_since must be a YYYY-MM-DDTHH:MM:SS.mmmZ timestamp") from error


def _windows(raw: object) -> list[tuple[datetime, datetime]]:
    """Return the maintenance windows as (start, end) pairs in time order.

    Overlapping windows are kept apart, not merged: near a daylight-saving
    change, calendar days counted from an earlier end can end later than those
    counted from a later one, so ``_due`` needs every end. Raises
    InvalidExpectationError unless ``raw`` is a list of valid windows.
    """
    if not isinstance(raw, list):
        raise InvalidExpectationError("maintenance must be a list of windows")
    return sorted(_window(window) for window in raw)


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
