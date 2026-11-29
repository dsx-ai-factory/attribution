# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import json
import re
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta, tzinfo
from pathlib import Path

import pytest

from attribution_blueprint.operations import (
    HEALTH_STATES,
    STATUSES_BY_KIND,
    Assessment,
    Expectation,
    HealthState,
    InvalidExpectationError,
    InvalidTimestampError,
    Kind,
    ReasonCode,
    Window,
    derive_health,
    utc_timestamp,
)
from attribution_blueprint.operations.health import FAILED_FACTS, HEALTHY_FACTS

from .test_operations_records import CaseInsensitive, OwnEquality, PlainEquality

NOW = datetime(2026, 11, 10, 12, 0, tzinfo=UTC)
HOURLY = {"applicable": True, "enabled": True, "required": True, "deadline_seconds": 7200}
ON_DEMAND = {**HOURLY, "deadline_seconds": None}
REFERENCE = Path(__file__).parents[1] / "docs" / "operational_status.md"
OUTCOMES = Path(__file__).parent / "fixtures" / "operations" / "example_outcomes.json"


def _record(kind, status, observed_at="2026-11-10T11:30:00.000Z", **extra):
    """A record of format version 1 with only the fields that the health rules read, unless ``extra`` adds more."""
    return {"schema_version": "1", "kind": kind, "status": status, "observed_at": observed_at, **extra}


def _at(offset: timedelta) -> str:
    return utc_timestamp(NOW + offset)


def _at_time(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=UTC)


# The cases of test_each_situation_gives_its_documented_health_state: a latest record, an expectation, the options
# of derive_health and the state they give at NOW.
SITUATIONS = [
    pytest.param(None, HOURLY, {}, "not_reporting", id="never-reported-with-deadline"),
    pytest.param(None, ON_DEMAND, {}, "unknown", id="never-reported-on-demand"),
    pytest.param(_record("pass_finished", "succeeded"), HOURLY, {}, "healthy", id="recent-success"),
    pytest.param(_record("pass_finished", "no_work"), HOURLY, {}, "healthy", id="idle-pass"),
    pytest.param(
        _record("pass_finished", "succeeded", "2026-11-10T09:00:00.000Z"),
        HOURLY,
        {},
        "not_reporting",
        id="missed-deadline",
    ),
    pytest.param(
        _record("pass_finished", "succeeded", "2026-11-03T09:00:00.000Z"),
        ON_DEMAND,
        {},
        "healthy",
        id="on-demand-silence-is-not-a-failure",
    ),
    pytest.param(_record("pass_finished", "failed"), HOURLY, {}, "failed", id="failed-pass"),
    pytest.param(_record("pass_finished", "partial"), HOURLY, {}, "failed", id="partial-pass"),
    pytest.param(_record("pass_finished", "skipped"), HOURLY, {}, "unknown", id="skipped-pass"),
    pytest.param(_record("delivery", "acknowledged"), HOURLY, {}, "healthy", id="acknowledged-delivery"),
    pytest.param(_record("delivery", "verified"), HOURLY, {}, "healthy", id="verified-delivery"),
    pytest.param(_record("delivery", "uncertain"), HOURLY, {}, "unknown", id="uncertain-delivery"),
    pytest.param(_record("delivery", "failed"), HOURLY, {}, "failed", id="failed-delivery"),
    pytest.param(_record("evidence", "partial"), HOURLY, {}, "unknown", id="partial-evidence"),
    pytest.param(_record("evidence", "empty"), HOURLY, {}, "unknown", id="empty-evidence"),
    pytest.param(_record("evidence", "rejected"), HOURLY, {}, "unknown", id="all-entries-dropped"),
    pytest.param(_record("evidence", "not_sent"), HOURLY, {}, "failed", id="evidence-not-sent"),
    pytest.param(_record("evidence", "unavailable"), HOURLY, {}, "failed", id="unavailable-evidence"),
    pytest.param(_record("probe", "failed"), HOURLY, {}, "failed", id="component-reports-unhealthy"),
    pytest.param(_record("probe", "unreachable"), HOURLY, {}, "unknown", id="component-unreachable"),
    pytest.param(
        _record("probe", "ok"),
        HOURLY,
        {"collection_error": "metrics endpoint timed out"},
        "unknown",
        id="collection-error-with-fresh-record",
    ),
    pytest.param(
        None,
        HOURLY,
        {"collection_error": "metrics endpoint timed out"},
        "unknown",
        id="collection-error-without-record",
    ),
    pytest.param(_record("probe", "ok", "2026-11-10T12:10:00.000Z"), HOURLY, {}, "unknown", id="future-time"),
    pytest.param(_record("probe", "ok", "10 Nov 2026 08:00"), HOURLY, {}, "unknown", id="invalid-time"),
    pytest.param(None, {**HOURLY, "enabled": False, "required": False}, {}, "not_configured", id="optional-off"),
    pytest.param(None, {**HOURLY, "enabled": False}, {}, "failed", id="required-not-configured"),
    pytest.param(_record("probe", "ok"), {**HOURLY, "applicable": False}, {}, "not_applicable", id="not-applicable"),
]


@pytest.mark.parametrize(("latest", "expectation", "options", "state"), SITUATIONS)
def test_each_situation_gives_its_documented_health_state(latest, expectation, options, state):
    assert derive_health(latest, NOW, expectation, **options)["state"] == state


# The health that a fresh record of each kind and status gives under rule 8.
HEALTH_BY_STATUS = [
    ("pass_started", "started", "unknown"),
    ("heartbeat", "running", "unknown"),
    ("context_started", "started", "unknown"),
    ("context_finished", "attributed", "healthy"),
    ("context_finished", "failed", "failed"),
    ("context_finished", "conflicted", "unknown"),
    ("evidence", "ok", "healthy"),
    ("evidence", "partial", "unknown"),
    ("evidence", "empty", "unknown"),
    ("evidence", "truncated", "unknown"),
    ("evidence", "collection_failed", "failed"),
    ("evidence", "not_sent", "failed"),
    ("evidence", "rejected", "unknown"),
    ("evidence", "unavailable", "failed"),
    ("delivery", "acknowledged", "healthy"),
    ("delivery", "verified", "healthy"),
    ("delivery", "failed", "failed"),
    ("delivery", "uncertain", "unknown"),
    ("pass_finished", "succeeded", "healthy"),
    ("pass_finished", "partial", "failed"),
    ("pass_finished", "failed", "failed"),
    ("pass_finished", "no_work", "healthy"),
    ("pass_finished", "skipped", "unknown"),
    ("probe", "ok", "healthy"),
    ("probe", "failed", "failed"),
    ("probe", "unreachable", "unknown"),
]


@pytest.mark.parametrize(("kind", "status", "state"), HEALTH_BY_STATUS)
def test_every_record_status_gives_its_health(kind, status, state):
    assert derive_health(_record(kind, status), NOW, HOURLY)["state"] == state


def test_the_health_by_status_table_covers_every_kind_and_status():
    covered = {(kind, status) for kind, status, _state in HEALTH_BY_STATUS}

    assert covered == {(kind, status) for kind, statuses in STATUSES_BY_KIND.items() for status in statuses}


def test_no_fact_is_both_healthy_and_failed():
    assert HEALTHY_FACTS & FAILED_FACTS == set()


def test_healthy_and_failed_facts_are_valid_record_statuses():
    statuses = {(kind, status) for kind, kind_statuses in STATUSES_BY_KIND.items() for status in kind_statuses}

    assert (HEALTHY_FACTS | FAILED_FACTS) - statuses == set()


@pytest.mark.parametrize(
    ("age", "state"),
    [
        pytest.param(timedelta(seconds=7200), "healthy", id="at-the-deadline"),
        pytest.param(timedelta(seconds=7200, milliseconds=1), "not_reporting", id="just-past-the-deadline"),
    ],
)
def test_a_record_is_healthy_up_to_the_deadline_and_not_reporting_just_after_it(age, state):
    assert derive_health(_record("probe", "ok", _at(-age)), NOW, HOURLY)["state"] == state


@pytest.mark.parametrize(
    ("ahead", "state"),
    [
        pytest.param(timedelta(minutes=5), "healthy", id="five-minutes-ahead"),
        pytest.param(timedelta(minutes=5, milliseconds=1), "unknown", id="more-than-five-minutes-ahead"),
    ],
)
def test_a_record_up_to_five_minutes_ahead_is_healthy_and_any_further_ahead_is_unknown(ahead, state):
    assert derive_health(_record("probe", "ok", _at(ahead)), NOW, HOURLY)["state"] == state


def test_every_state_is_reachable():
    reached = {
        derive_health(None, NOW, HOURLY)["state"],
        derive_health(None, NOW, ON_DEMAND)["state"],
        derive_health(_record("probe", "ok"), NOW, HOURLY)["state"],
        derive_health(_record("probe", "failed"), NOW, HOURLY)["state"],
        derive_health(None, NOW, {**HOURLY, "enabled": False, "required": False})["state"],
        derive_health(None, NOW, {**HOURLY, "applicable": False})["state"],
    }
    assert reached == set(HEALTH_STATES)


def test_reference_page_health_states_match_the_code():
    section = REFERENCE.read_text().split("## Health", 1)[1].split("\n#", 1)[0]
    documented = re.findall(r"^\| `(\w+)` \|", section, flags=re.M)

    assert documented == [state.value for state in HealthState]
    assert tuple(documented) == HEALTH_STATES


def test_an_assessment_dumps_its_state_as_the_documented_value():
    assessment = derive_health(_record("pass_finished", "succeeded"), NOW, HOURLY)

    assert json.dumps(assessment) == (
        '{"state": "healthy", "explanation": "latest pass_finished is succeeded", "last_status": "succeeded", '
        '"last_observed_at": "2026-11-10T11:30:00.000Z"}'
    )


def test_a_record_built_from_enum_members_is_assessed_by_their_values():
    latest = _record(Kind.PASS_FINISHED, "failed", reason={"code": ReasonCode.CONTEXTS_FAILED})

    assert derive_health(latest, NOW, HOURLY) == {
        "state": "failed",
        "explanation": "latest pass_finished is failed (contexts_failed)",
        "last_status": "failed",
        "last_observed_at": "2026-11-10T11:30:00.000Z",
    }


# A str subclass may define its own equality. The rules compare a record's values only with plain strings, so such a
# value gets the result of that equality against the documented values, as before the value sets were enums. The
# subclasses are those of the record tests.


def test_a_probe_whose_kind_equals_only_a_plain_string_could_not_reach_the_component():
    latest = _record(PlainEquality("probe"), "unreachable")

    assert derive_health(latest, NOW, HOURLY) == {
        "state": "unknown",
        "explanation": "monitoring could not reach the component",
        "last_status": "unreachable",
        "last_observed_at": "2026-11-10T11:30:00.000Z",
    }


def test_a_pass_whose_kind_equals_only_a_plain_string_counts_calendar_days_from_its_start():
    latest = _record(PlainEquality("pass_finished"), "succeeded", "2026-03-07T11:30:00.000Z", duration_ms=3_600_000)
    daily = {**HOURLY, "deadline_seconds": 87000, "timezone": "America/Los_Angeles"}

    assert derive_health(latest, datetime(2026, 3, 8, 11, 29, tzinfo=UTC), daily)["state"] == "healthy"


def test_a_kind_that_equals_pass_finished_in_any_case_is_assessed_as_a_pass():
    latest = _record(CaseInsensitive("PASS_FINISHED"), "succeeded")

    assert derive_health(latest, NOW, HOURLY) == {
        "state": "healthy",
        "explanation": "latest PASS_FINISHED is succeeded",
        "last_status": "succeeded",
        "last_observed_at": "2026-11-10T11:30:00.000Z",
    }


def test_reference_page_expectation_fields_match_the_code():
    section = REFERENCE.read_text().split("### Expectations", 1)[1].split("\n#", 1)[0]

    documented = set(re.findall(r"^\| `(\w+)` \|", section, flags=re.M))

    assert documented == Expectation.__required_keys__ | Expectation.__optional_keys__


def test_reference_page_assessment_fields_match_the_code():
    section = REFERENCE.read_text().split("### Assessments", 1)[1].split("\n#", 1)[0]

    documented = set(re.findall(r"^\| `(\w+)` \|", section, flags=re.M))

    assert documented == Assessment.__required_keys__ | Assessment.__optional_keys__


def test_not_reporting_keeps_the_last_known_status():
    assessment = derive_health(_record("pass_finished", "failed", "2026-11-10T08:00:00.000Z"), NOW, HOURLY)

    assert assessment == {
        "state": "not_reporting",
        "explanation": "no record within the 7200 s reporting deadline",
        "last_status": "failed",
        "last_observed_at": "2026-11-10T08:00:00.000Z",
    }


def test_a_stale_record_keeps_the_collection_error_in_the_explanation():
    latest = _record("probe", "ok", "2026-11-10T08:00:00.000Z")

    assessment = derive_health(latest, NOW, HOURLY, collection_error="collector timed out")

    assert (assessment["state"], assessment["explanation"]) == (
        "not_reporting",
        "no record within the 7200 s reporting deadline; collection error: collector timed out",
    )


@pytest.mark.parametrize(
    ("latest", "state", "explanation"),
    [
        pytest.param(_record("probe", "ok"), "unknown", "collection error (no description)", id="fresh-record"),
        pytest.param(None, "unknown", "collection error (no description)", id="no-record"),
        pytest.param(
            _record("probe", "ok", "2026-11-10T08:00:00.000Z"),
            "not_reporting",
            "no record within the 7200 s reporting deadline; collection error (no description)",
            id="stale-record",
        ),
    ],
)
def test_an_empty_collection_error_is_still_a_collection_error(latest, state, explanation):
    # An exception without a message, such as a timeout, gives an empty description.
    assessment = derive_health(latest, NOW, HOURLY, collection_error="")

    assert (assessment["state"], assessment["explanation"]) == (state, explanation)


def test_failed_explanation_includes_the_reason_code():
    latest = _record("delivery", "failed", reason={"code": "timeout"})

    assert derive_health(latest, NOW, HOURLY)["explanation"] == "latest delivery is failed (timeout)"


# Records that the rules cannot read. Synthetic credentials are joined at run time so the repository secret scan does
# not flag them, and the ids of their cases describe them without showing them.
CREDENTIAL_LIKE = "password=" + "hunter2xyz"


@pytest.mark.parametrize(
    ("latest", "explanation"),
    [
        pytest.param(
            {**_record("pass_finished", "succeeded"), "schema_version": "2"},
            "the record's schema_version is not a documented version",
            id="schema-version-2",
        ),
        pytest.param(
            {**_record("pass_finished", "succeeded"), "schema_version": 1},
            "the record's schema_version is not a documented version",
            id="schema-version-as-a-number",
        ),
        pytest.param(
            {"kind": "pass_finished", "status": "succeeded", "observed_at": "2026-11-10T11:30:00.000Z"},
            "the record's schema_version is not a documented version",
            id="no-schema-version",
        ),
        pytest.param(
            _record("pass_paused", "succeeded"), "the record's kind is not a documented kind", id="unknown-kind"
        ),
        pytest.param(
            _record(["pass_finished"], "succeeded"), "the record's kind is not a documented kind", id="kind-as-a-list"
        ),
        pytest.param(
            _record("pass_finished", ["succeeded"]),
            "the record's status is not a documented status of its kind",
            id="status-as-a-list",
        ),
        pytest.param(
            _record("pass_finished", {"status": "succeeded"}),
            "the record's status is not a documented status of its kind",
            id="status-as-an-object",
        ),
        pytest.param(
            _record("pass_finished", "acknowledged"),
            "the record's status is not a documented status of its kind",
            id="status-of-another-kind",
        ),
        pytest.param(
            _record("pass_finished", CREDENTIAL_LIKE),
            "the record's status is not a documented status of its kind",
            id="credential-like-status",
        ),
        pytest.param(
            _record("pass_finished", "failed", reason={"code": CREDENTIAL_LIKE}),
            "the record's reason code is not a documented reason code",
            id="credential-like-reason-code",
        ),
        pytest.param(
            _record("pass_finished", "failed", reason={"code": ["contexts_failed"]}),
            "the record's reason code is not a documented reason code",
            id="reason-code-as-a-list",
        ),
        pytest.param(
            _record(OwnEquality("pass_finished"), "succeeded"),
            "the record's kind is not a documented kind",
            id="kind-that-equals-only-itself",
        ),
        pytest.param(
            _record("pass_finished", "failed", reason={"code": OwnEquality("contexts_failed")}),
            "the record's reason code is not a documented reason code",
            id="reason-code-that-equals-only-itself",
        ),
    ],
)
def test_a_record_that_the_rules_cannot_read_is_unknown_and_shows_none_of_its_values(latest, explanation):
    assert derive_health(latest, NOW, HOURLY) == {
        "state": "unknown",
        "explanation": explanation,
        "last_status": None,
        "last_observed_at": None,
    }


def test_a_check_that_does_not_apply_shows_no_values_of_a_record_that_the_rules_cannot_read():
    latest = _record("probe", CREDENTIAL_LIKE)

    assert derive_health(latest, NOW, {**HOURLY, "applicable": False}) == {
        "state": "not_applicable",
        "explanation": "the check does not apply to this installation",
        "last_status": None,
        "last_observed_at": None,
    }


@pytest.mark.parametrize(
    "observed_at",
    [
        pytest.param("10 Nov 2026 08:00", id="text-that-is-not-a-timestamp"),
        pytest.param({"at": "2026-11-10T11:30:00.000Z"}, id="time-as-an-object"),
    ],
)
def test_a_record_with_an_invalid_time_is_unknown_and_shows_neither_its_status_nor_its_time(observed_at):
    assert derive_health(_record("probe", "ok", observed_at), NOW, HOURLY) == {
        "state": "unknown",
        "explanation": "the record time is not a valid timestamp",
        "last_status": None,
        "last_observed_at": None,
    }


def test_pass_health_follows_each_new_record_until_its_deadline_passes():
    """Pass health for an hourly configuration across one morning."""
    timeline = [
        ("2026-11-10T00:00:00+00:00", None),
        ("2026-11-10T01:00:00+00:00", _record("pass_finished", "succeeded", "2026-11-10T00:55:00.000Z")),
        ("2026-11-10T04:00:00+00:00", _record("pass_finished", "succeeded", "2026-11-10T00:55:00.000Z")),
        ("2026-11-10T05:00:00+00:00", _record("pass_finished", "failed", "2026-11-10T04:58:00.000Z")),
        ("2026-11-10T06:00:00+00:00", _record("pass_finished", "succeeded", "2026-11-10T05:58:00.000Z")),
    ]

    states = [derive_health(latest, datetime.fromisoformat(now), HOURLY)["state"] for now, latest in timeline]

    assert states == ["not_reporting", "healthy", "not_reporting", "failed", "healthy"]


# example_outcomes.json follows four passes of the hourly configuration. The last one was killed, so it left only
# its pass_started record.

HOURLY_PASS_CHECK = {"installation_id": "example-slurm", "path": "production", "config": "hourly"}
KILLED_PASS_ID = "pass-20261110T120000Z-e40d7b36-71f3a5c9"
# When the killed pass case is assessed: after the hourly pass check's deadline, while the killed pass's pass_started
# is still within it.
AFTER_THE_KILLED_PASS = "2026-11-10T13:30:00"


def _outcomes() -> list[dict]:
    return json.loads(OUTCOMES.read_text())


def _latest_pass_finished(check: Mapping[str, str], now: datetime) -> dict:
    """The latest example outcome at ``now`` that may decide the pass check ``check``.

    It follows the reference page's rule for pass checks: they use the
    ``pass_finished`` records of one configuration, keyed by
    ``installation_id``, ``path`` and ``config``.
    """
    finished = [
        record
        for record in _outcomes()
        if record["kind"] == "pass_finished"
        and all(record.get(field) == value for field, value in check.items())
        and record["observed_at"] <= utc_timestamp(now)
    ]
    return max(finished, key=lambda record: record["observed_at"])


@pytest.mark.parametrize(
    ("now", "state", "explanation"),
    [
        pytest.param("2026-11-10T09:30:00", "healthy", "latest pass_finished is succeeded", id="successful-pass"),
        pytest.param(
            "2026-11-10T10:30:00", "failed", "latest pass_finished is failed (contexts_failed)", id="failed-pass"
        ),
        pytest.param(
            "2026-11-10T11:30:00", "failed", "latest pass_finished is failed (interrupted)", id="interrupted-pass"
        ),
        # The killed pass left only its pass_started, which never decides a pass check, so the deadline counts
        # from the interrupted pass's pass_finished.
        pytest.param(
            AFTER_THE_KILLED_PASS, "not_reporting", "no record within the 7200 s reporting deadline", id="killed-pass"
        ),
    ],
)
def test_pass_outcome_examples_give_the_documented_health(now, state, explanation):
    """The hourly pass check of the pass outcome examples, assessed after each of its four passes."""
    moment = _at_time(now)

    assessment = derive_health(_latest_pass_finished(HOURLY_PASS_CHECK, moment), moment, HOURLY)

    assert (assessment["state"], assessment["explanation"]) == (state, explanation)


def test_the_pass_started_of_the_killed_pass_does_not_establish_health():
    # The pass outcome cases pick records by the page's rule, so they keep passing if that rule changes to let a
    # pass_started decide a pass check. This pins what derive_health itself makes of the killed pass's record.
    [started] = [record for record in _outcomes() if record.get("pass_id") == KILLED_PASS_ID]

    assessment = derive_health(started, _at_time(AFTER_THE_KILLED_PASS), HOURLY)

    assert (assessment["state"], assessment["explanation"]) == (
        "unknown",
        "latest pass_started status started does not establish health",
    )


class _NoOffset(tzinfo):
    """A time zone that gives no UTC offset, so Python counts a time in it as naive."""

    def utcoffset(self, dt):
        return None

    def dst(self, dt):
        return None

    def tzname(self, dt):
        return None


@pytest.mark.parametrize(
    "now",
    [
        pytest.param(datetime(2026, 11, 10, 12, 0), id="naive"),
        pytest.param(datetime(2026, 11, 10, 12, 0, tzinfo=_NoOffset()), id="time-zone-without-an-offset"),
    ],
)
def test_a_now_without_a_utc_offset_is_rejected(now):
    with pytest.raises(InvalidTimestampError) as raised:
        derive_health(_record("probe", "ok"), now, HOURLY)

    assert str(raised.value) == "now must be timezone-aware"


@pytest.mark.parametrize(
    ("since", "state"),
    [
        pytest.param(timedelta(hours=-1), "unknown", id="expected-for-an-hour"),
        pytest.param(timedelta(hours=-2), "unknown", id="expected-for-the-whole-deadline"),
        pytest.param(timedelta(hours=-2, milliseconds=-1), "not_reporting", id="expected-for-longer-than-the-deadline"),
    ],
)
def test_a_check_without_records_waits_one_deadline_after_expected_since(since, state):
    expectation = {**HOURLY, "expected_since": _at(since)}

    assert derive_health(None, NOW, expectation)["state"] == state


def test_waiting_for_the_first_record_names_the_due_time():
    expectation = {**HOURLY, "expected_since": "2026-11-10T11:00:00.000Z"}

    assert derive_health(None, NOW, expectation)["explanation"] == (
        "waiting for the first record, due by 2026-11-10T13:00:00.000Z"
    )


@pytest.mark.parametrize(
    ("expectation", "state"),
    [
        pytest.param(HOURLY, "not_reporting", id="no-expected-since"),
        pytest.param({**HOURLY, "expected_since": "2026-11-10T11:00:00.000Z"}, "healthy", id="expected-an-hour-ago"),
        pytest.param(
            {**HOURLY, "expected_since": "2026-11-10T09:00:00.000Z"}, "not_reporting", id="expected-three-hours-ago"
        ),
    ],
)
def test_expected_since_restarts_the_clock_for_an_old_record(expectation, state):
    old = _record("pass_finished", "succeeded", "2026-11-09T12:00:00.000Z")

    assert derive_health(old, NOW, expectation)["state"] == state


def test_a_note_is_the_whole_explanation_of_a_check_that_does_not_apply():
    assert derive_health(None, NOW, {**HOURLY, "applicable": False, "note": "retired"})["explanation"] == "retired"


def test_a_note_is_added_to_the_explanation_of_a_check_that_applies():
    note = "maintenance until 2026-11-10T14:00:00.000Z: cluster upgrade"

    assert derive_health(_record("probe", "ok"), NOW, {**HOURLY, "note": note})["explanation"] == (
        "latest probe is ok; maintenance until 2026-11-10T14:00:00.000Z: cluster upgrade"
    )


@pytest.mark.parametrize(
    ("expectation", "problem"),
    [
        pytest.param(
            {**HOURLY, "expected_since": "yesterday"},
            "expected_since must be a YYYY-MM-DDTHH:MM:SS.mmmZ timestamp",
            id="expected-since-not-a-timestamp",
        ),
        pytest.param(
            {**HOURLY, "expected_since": "2026-11-10T10:30:00Z"},
            "expected_since must be a YYYY-MM-DDTHH:MM:SS.mmmZ timestamp",
            id="expected-since-without-milliseconds",
        ),
        pytest.param(
            {**HOURLY, "expected_since": None},
            "expected_since must be a YYYY-MM-DDTHH:MM:SS.mmmZ timestamp",
            id="expected-since-as-none",
        ),
        pytest.param(
            {**HOURLY, "maintenance": {"start": "2026-11-10T08:00:00.000Z", "end": "2026-11-10T10:00:00.000Z"}},
            "maintenance must be a list of windows",
            id="maintenance-not-a-list",
        ),
        pytest.param(
            {**HOURLY, "maintenance": None}, "maintenance must be a list of windows", id="maintenance-as-none"
        ),
        pytest.param(
            {**HOURLY, "maintenance": ["x"]},
            "each maintenance window must be an object with start and end",
            id="window-not-an-object",
        ),
        pytest.param(
            {**HOURLY, "maintenance": [{"start": "x"}, "x"]},
            "maintenance window start and end must be YYYY-MM-DDTHH:MM:SS.mmmZ timestamps",
            id="window-without-an-end",
        ),
        pytest.param(
            {**HOURLY, "maintenance": [{"start": "2026-11-10T08:00:00Z", "end": "2026-11-10T10:00:00Z"}]},
            "maintenance window start and end must be YYYY-MM-DDTHH:MM:SS.mmmZ timestamps",
            id="window-without-milliseconds",
        ),
        pytest.param(
            {**HOURLY, "maintenance": [{"start": "2026-11-10T10:00:00.000Z", "end": "2026-11-10T08:00:00.000Z"}]},
            "a maintenance window must end after it starts",
            id="window-ends-before-it-starts",
        ),
        pytest.param(
            {**HOURLY, "maintenance": [{"start": "2026-11-10T08:00:00.000Z", "end": "2026-11-10T08:00:00.000Z"}]},
            "a maintenance window must end after it starts",
            id="empty-window",
        ),
        pytest.param(
            {**HOURLY, "applicable": False, "expected_since": "yesterday"},
            "expected_since must be a YYYY-MM-DDTHH:MM:SS.mmmZ timestamp",
            id="check-that-does-not-apply",
        ),
        pytest.param({**HOURLY, "applicable": "no"}, "applicable must be True or False", id="applicable-as-text"),
        pytest.param({**HOURLY, "enabled": 1}, "enabled must be True or False", id="enabled-as-a-number"),
        pytest.param({**HOURLY, "required": None}, "required must be True or False", id="required-as-none"),
        pytest.param(
            {"applicable": True, "enabled": True, "deadline_seconds": 7200},
            "required must be True or False",
            id="no-required-flag",
        ),
        pytest.param(
            {**HOURLY, "deadline_seconds": True},
            "deadline_seconds must be a positive integer or None",
            id="deadline-as-a-bool",
        ),
        pytest.param(
            {**HOURLY, "deadline_seconds": 0}, "deadline_seconds must be a positive integer or None", id="zero-deadline"
        ),
        pytest.param(
            {**HOURLY, "deadline_seconds": -60},
            "deadline_seconds must be a positive integer or None",
            id="negative-deadline",
        ),
        pytest.param(
            {**HOURLY, "deadline_seconds": "7200"},
            "deadline_seconds must be a positive integer or None",
            id="deadline-as-text",
        ),
        pytest.param(
            {**HOURLY, "deadline_seconds": 7200.0},
            "deadline_seconds must be a positive integer or None",
            id="deadline-as-a-float",
        ),
        pytest.param(
            {**HOURLY, "deadline_seconds": float("inf")},
            "deadline_seconds must be a positive integer or None",
            id="infinite-deadline",
        ),
        pytest.param(
            {**HOURLY, "deadline_seconds": float("nan")},
            "deadline_seconds must be a positive integer or None",
            id="deadline-not-a-number",
        ),
        pytest.param(
            {"applicable": True, "enabled": True, "required": True},
            "deadline_seconds must be a positive integer or None",
            id="no-deadline-field",
        ),
        pytest.param(
            {**HOURLY, "applicable": False, "deadline_seconds": -1},
            "deadline_seconds must be a positive integer or None",
            id="deadline-of-a-check-that-does-not-apply",
        ),
    ],
)
def test_a_malformed_expectation_is_rejected_before_any_rule_applies(expectation, problem):
    with pytest.raises(InvalidExpectationError) as raised:
        derive_health(_record("probe", "ok"), NOW, expectation)

    assert str(raised.value) == problem


def test_a_record_one_second_old_is_healthy_under_a_one_second_deadline():
    latest = _record("probe", "ok", _at(timedelta(seconds=-1)))

    assert derive_health(latest, NOW, {**HOURLY, "deadline_seconds": 1})["state"] == "healthy"


def test_an_idle_pass_time_that_is_not_a_timestamp_is_ignored():
    old = _record("delivery", "acknowledged", "2026-11-10T02:00:00.000Z")

    assert derive_health(old, NOW, HOURLY, idle_at="yesterday")["state"] == "not_reporting"


# Maintenance windows: the check below is due two hours after its last record.

WINDOW: list[Window] = [{"start": "2026-11-10T08:00:00.000Z", "end": "2026-11-10T10:00:00.000Z"}]


@pytest.mark.parametrize(
    ("observed_at", "now", "state"),
    [
        # Current when the window starts: not late during it, and due two hours after it ends.
        ("2026-11-10T07:00:00.000Z", "2026-11-10T09:30:00+00:00", "healthy"),
        ("2026-11-10T07:00:00.000Z", "2026-11-10T12:00:00+00:00", "healthy"),
        ("2026-11-10T07:00:00.000Z", "2026-11-10T12:00:00.001000+00:00", "not_reporting"),
        # Already late when the window starts: stays late during and after it.
        ("2026-11-10T05:00:00.000Z", "2026-11-10T09:00:00+00:00", "not_reporting"),
        ("2026-11-10T05:00:00.000Z", "2026-11-10T10:30:00+00:00", "not_reporting"),
        # Reported during the window: due two hours after it ends.
        ("2026-11-10T09:00:00.000Z", "2026-11-10T11:59:00+00:00", "healthy"),
        # The window ended before the record: it changes nothing.
        ("2026-11-10T10:30:00.000Z", "2026-11-10T12:15:00+00:00", "healthy"),
        ("2026-11-10T10:30:00.000Z", "2026-11-10T12:31:00+00:00", "not_reporting"),
    ],
)
def test_maintenance_pauses_only_a_check_that_is_not_yet_late(observed_at, now, state):
    expectation = {**HOURLY, "maintenance": WINDOW}

    assert (
        derive_health(_record("probe", "ok", observed_at), datetime.fromisoformat(now), expectation)["state"] == state
    )


def test_overlapping_windows_pause_the_check_until_the_later_end():
    windows = [
        {"start": "2026-11-10T08:00:00.000Z", "end": "2026-11-10T09:00:00.000Z"},
        {"start": "2026-11-10T08:30:00.000Z", "end": "2026-11-10T10:00:00.000Z"},
    ]
    latest = _record("probe", "ok", "2026-11-10T07:00:00.000Z")

    assessment = derive_health(
        latest, datetime.fromisoformat("2026-11-10T11:59:00+00:00"), {**HOURLY, "maintenance": windows}
    )

    assert assessment["state"] == "healthy"


def test_an_expectation_without_expected_since_or_maintenance_or_with_no_windows_is_valid():
    latest = _record("probe", "ok")

    assert derive_health(latest, NOW, HOURLY)["state"] == "healthy"
    assert derive_health(latest, NOW, {**HOURLY, "maintenance": []})["state"] == "healthy"


def test_a_short_window_inside_a_long_one_does_not_shorten_the_pause():
    windows = [
        {"start": "2026-11-10T08:00:00.000Z", "end": "2026-11-10T10:00:00.000Z"},
        {"start": "2026-11-10T08:30:00.000Z", "end": "2026-11-10T09:00:00.000Z"},
    ]
    latest = _record("probe", "ok", "2026-11-10T07:00:00.000Z")

    assessment = derive_health(
        latest, datetime.fromisoformat("2026-11-10T11:30:00+00:00"), {**HOURLY, "maintenance": windows}
    )

    assert assessment["state"] == "healthy"


def test_a_never_reported_check_waits_through_a_window_that_starts_before_it_is_due():
    expectation = {**HOURLY, "expected_since": "2026-11-10T07:00:00.000Z", "maintenance": WINDOW}

    assessment = derive_health(None, datetime.fromisoformat("2026-11-10T11:00:00+00:00"), expectation)

    assert assessment == {
        "state": "unknown",
        "explanation": "waiting for the first record, due by 2026-11-10T12:00:00.000Z",
        "last_status": None,
        "last_observed_at": None,
    }


@pytest.mark.parametrize(
    ("idle_at", "state"),
    [
        pytest.param(None, "not_reporting", id="no-idle-pass"),
        pytest.param("2026-11-10T11:00:00.000Z", "healthy", id="idle-pass-an-hour-ago"),
    ],
)
def test_an_idle_pass_keeps_a_check_with_an_old_record_fresh(idle_at, state):
    old = _record("delivery", "acknowledged", "2026-11-10T02:00:00.000Z")

    assert derive_health(old, NOW, HOURLY, idle_at=idle_at)["state"] == state


def test_a_check_without_records_names_the_latest_idle_pass():
    assert derive_health(None, NOW, HOURLY, idle_at="2026-11-10T11:00:00.000Z")["explanation"] == (
        "no record yet; the latest pass, at 2026-11-10T11:00:00.000Z, found no work"
    )


@pytest.mark.parametrize(
    ("latest", "expectation", "options", "explanation"),
    [
        pytest.param(
            None,
            {**HOURLY, "enabled": False, "required": False, "note": "upgrade"},
            {},
            "the optional feature is disabled; upgrade",
            id="disabled",
        ),
        pytest.param(
            _record("probe", "ok"),
            {**HOURLY, "note": "upgrade"},
            {"collection_error": "timed out"},
            "collection error: timed out; upgrade",
            id="collection-error",
        ),
    ],
)
def test_notes_are_added_to_disabled_and_collection_error_explanations(latest, expectation, options, explanation):
    assert derive_health(latest, NOW, expectation, **options)["explanation"] == explanation


@pytest.mark.parametrize(
    ("latest", "idle_at", "explanation"),
    [
        pytest.param(
            {**_record("probe", "ok"), "schema_version": "2"},
            None,
            "the record's schema_version is not a documented version; cluster upgrade",
            id="record-outside-the-format",
        ),
        pytest.param(
            _record("probe", "ok", "10 Nov 2026 08:00"),
            None,
            "the record time is not a valid timestamp; cluster upgrade",
            id="invalid-record-time",
        ),
        pytest.param(
            _record("probe", "ok", "2026-11-10T12:10:00.000Z"),
            None,
            "the record time is in the future; check the producer clock; cluster upgrade",
            id="record-from-the-future",
        ),
        pytest.param(
            _record("delivery", "acknowledged", "2026-11-05T00:00:00.000Z"),
            "2026-11-11T12:00:00.000Z",
            "the latest pass that found no work is in the future; check the producer clock; cluster upgrade",
            id="idle-pass-from-the-future",
        ),
    ],
)
def test_rule_3_explanations_keep_the_note(latest, idle_at, explanation):
    assessment = derive_health(latest, NOW, {**HOURLY, "note": "cluster upgrade"}, idle_at=idle_at)

    assert (assessment["state"], assessment["explanation"]) == ("unknown", explanation)


@pytest.mark.parametrize(
    ("expectation", "state"),
    [
        pytest.param(
            {**HOURLY, "deadline_seconds": 86_400, "timezone": "America/Los_Angeles"},
            "healthy",
            id="calendar-day-on-its-clocks",
        ),
        pytest.param({**HOURLY, "deadline_seconds": 86_400}, "not_reporting", id="elapsed-day-without-a-time-zone"),
    ],
)
def test_a_deadline_with_a_time_zone_is_counted_on_its_clocks(expectation, state):
    # Clocks go back on 2026-11-01 in Los Angeles, so 24 clock hours after 02:30 PDT are 25 elapsed hours.
    latest = _record("pass_finished", "succeeded", "2026-10-31T09:30:00.000Z")

    assert derive_health(latest, _at_time("2026-11-01T10:00:00"), expectation)["state"] == state


@pytest.mark.parametrize(
    ("now", "state", "explanation"),
    [
        pytest.param("2026-11-01T09:12:00", "healthy", "latest pass_finished is succeeded", id="2-minutes-later"),
        pytest.param(
            "2026-11-01T09:41:00",
            "not_reporting",
            "no record within the 1800 s reporting deadline",
            id="31-minutes-later",
        ),
    ],
)
def test_a_deadline_shorter_than_a_day_is_elapsed_time_even_in_the_repeated_hour(now, state, explanation):
    # 2026-11-01T09:10Z is 01:10 PST, the second 01:10 of that night in Los Angeles.
    latest = _record("pass_finished", "succeeded", "2026-11-01T09:10:00.000Z")
    expectation = {**HOURLY, "deadline_seconds": 1800, "timezone": "America/Los_Angeles"}

    assessment = derive_health(latest, _at_time(now), expectation)

    assert (assessment["state"], assessment["explanation"]) == (state, explanation)


@pytest.mark.parametrize(
    ("now", "state"),
    [
        pytest.param("2026-11-01T09:00:00", "healthy", id="inside-the-window"),
        pytest.param("2026-11-01T09:31:00", "not_reporting", id="more-than-a-deadline-after-the-window"),
    ],
)
def test_a_check_never_becomes_late_inside_a_maintenance_window_that_ends_in_the_repeated_hour(now, state):
    latest = _record("pass_finished", "succeeded", "2026-11-01T08:20:00.000Z")  # 01:20 PDT
    expectation = {
        **HOURLY,
        "deadline_seconds": 1200,
        "timezone": "America/Los_Angeles",
        "maintenance": [{"start": "2026-11-01T08:30:00.000Z", "end": "2026-11-01T09:10:00.000Z"}],
    }

    assert derive_health(latest, _at_time(now), expectation)["state"] == state


# Clocks go back on 2026-10-25 in London: at 01:00 UTC, 02:00 BST becomes 01:00 GMT, so the hour from 01:00 repeats.
DAILY_LONDON = {**HOURLY, "deadline_seconds": 86_400, "timezone": "Europe/London"}
# A record at 01:59 BST, in the first 01:00 hour, and a window that ends at 01:00 GMT, when the second one starts.
RECORD_IN_THE_FIRST_HOUR = _record("pass_finished", "succeeded", "2026-10-25T00:59:00.000Z")
WINDOW_INTO_THE_SECOND_HOUR = {"start": "2026-10-25T00:30:00.000Z", "end": "2026-10-25T01:00:00.000Z"}
# A pass that ran from 01:30 BST to 01:10 GMT, across the change, and a window that ends at 01:20 GMT.
PASS_ACROSS_THE_CHANGE = _record("pass_finished", "succeeded", "2026-10-25T01:10:00.000Z", duration_ms=2_400_000)
WINDOW_AFTER_THE_PASS = {"start": "2026-10-25T01:00:00.000Z", "end": "2026-10-25T01:20:00.000Z"}


@pytest.mark.parametrize(
    ("latest", "window", "now", "state"),
    [
        # Without the window, the check is due a calendar day after the record, at 01:59 GMT. A calendar day after
        # the window's end is sooner, at 01:00 GMT.
        pytest.param(
            RECORD_IN_THE_FIRST_HOUR,
            WINDOW_INTO_THE_SECOND_HOUR,
            "2026-10-26T01:30:00",
            "healthy",
            id="record-in-the-first-repeated-hour",
        ),
        pytest.param(
            RECORD_IN_THE_FIRST_HOUR,
            WINDOW_INTO_THE_SECOND_HOUR,
            "2026-10-26T01:59:00.001",
            "not_reporting",
            id="record-in-the-first-repeated-hour-after-its-calendar-day",
        ),
        # The pass's calendar day counts from its start, so without the window the check is due at 01:30 GMT plus
        # the pass's 40 minutes, at 02:10. A calendar day after the window's end is sooner, at 01:20 GMT.
        pytest.param(
            PASS_ACROSS_THE_CHANGE, WINDOW_AFTER_THE_PASS, "2026-10-26T02:00:00", "healthy", id="pass-across-the-change"
        ),
        pytest.param(
            PASS_ACROSS_THE_CHANGE,
            WINDOW_AFTER_THE_PASS,
            "2026-10-26T02:10:00.001",
            "not_reporting",
            id="pass-across-the-change-after-its-calendar-day",
        ),
        # Clocks go forward on 2026-03-29 in London: at 01:00 UTC, 01:00 GMT becomes 02:00 BST. Without the window, a
        # record at 01:30 GMT the day before is due at 01:30 that night, a clock time that does not exist and counts
        # as 01:30 GMT. A calendar day after the window's end, 02:05 GMT, is 02:05 BST, which is sooner.
        pytest.param(
            _record("pass_finished", "succeeded", "2026-03-28T01:30:00.000Z"),
            {"start": "2026-03-28T01:00:00.000Z", "end": "2026-03-28T02:05:00.000Z"},
            "2026-03-29T01:20:00",
            "healthy",
            id="record-the-day-before-clocks-go-forward",
        ),
    ],
)
def test_a_maintenance_window_never_makes_a_calendar_day_check_due_sooner(latest, window, now, state):
    expectation = {**DAILY_LONDON, "maintenance": [window]}

    assert derive_health(latest, _at_time(now), expectation)["state"] == state


# Clocks go back on 2026-10-25 in London: at 01:00 UTC, 02:00 BST becomes 01:00 GMT. A calendar day after the first
# window's end, 01:59 BST, is 01:59 GMT on 2026-10-26. A calendar day after the second window's end, one minute later
# but after the change, is 01:00 GMT, which is sooner. The record alone is due at 01:10 GMT.
OVERLAPPING_WINDOWS_ACROSS_THE_CHANGE = [
    {"start": "2026-10-25T00:20:00.000Z", "end": "2026-10-25T00:59:00.000Z"},
    {"start": "2026-10-25T00:30:00.000Z", "end": "2026-10-25T01:00:00.000Z"},
]


@pytest.mark.parametrize(
    ("now", "state"),
    [
        pytest.param("2026-10-26T01:30:00", "healthy", id="before-a-calendar-day-after-the-first-windows-end"),
        pytest.param("2026-10-26T01:59:00.001", "not_reporting", id="after-a-calendar-day-after-the-first-windows-end"),
    ],
)
def test_an_overlapping_window_never_shortens_the_pause_of_another_across_a_clock_change(now, state):
    latest = _record("probe", "ok", "2026-10-25T00:10:00.000Z")
    expectation = {**DAILY_LONDON, "maintenance": OVERLAPPING_WINDOWS_ACROSS_THE_CHANGE}

    assert derive_health(latest, _at_time(now), expectation)["state"] == state


DAILY_PACIFIC = {**HOURLY, "deadline_seconds": 86400, "timezone": "America/Los_Angeles"}
FIRST_MOMENT = "0001-01-01T00:00:00.000Z"


@pytest.mark.parametrize(
    ("latest", "expectation", "state"),
    [
        pytest.param(
            _record("pass_finished", "succeeded", FIRST_MOMENT),
            DAILY_PACIFIC,
            "not_reporting",
            id="record-at-the-first-moment-on-pacific-clocks",
        ),
        pytest.param(
            _record("pass_finished", "succeeded", FIRST_MOMENT, duration_ms=1000),
            HOURLY,
            "not_reporting",
            id="pass-started-before-the-first-moment",
        ),
        pytest.param(
            _record("pass_finished", "succeeded", FIRST_MOMENT, duration_ms=1000),
            DAILY_PACIFIC,
            "not_reporting",
            id="pass-started-before-the-first-moment-on-pacific-clocks",
        ),
        pytest.param(
            None, {**HOURLY, "expected_since": "9999-12-31T23:00:00.000Z"}, "unknown", id="due-after-the-last-moment"
        ),
        pytest.param(
            # Adding the pass's duration back must not push a due time that never comes past the calendar.
            _record("pass_finished", "succeeded", "2026-11-10T11:30:00.000Z", duration_ms=1000),
            {**HOURLY, "deadline_seconds": 3 * 10**11},
            "healthy",
            id="pass-due-after-the-last-moment",
        ),
        pytest.param(
            # A Tokyo day after the window ends cannot be represented, so the check is never due.
            _record("probe", "ok"),
            {
                **HOURLY,
                "deadline_seconds": 86400,
                "timezone": "Asia/Tokyo",
                "maintenance": [{"start": "2026-11-10T11:45:00.000Z", "end": "9999-12-31T23:59:59.999Z"}],
            },
            "healthy",
            id="maintenance-until-the-last-moment",
        ),
    ],
)
def test_times_beyond_the_calendar_do_not_raise(latest, expectation, state):
    assert derive_health(latest, NOW, expectation)["state"] == state


@pytest.mark.parametrize(
    ("duration_ms", "state"),
    [
        (7_200_000, "healthy"),  # the pass started at 01:30 PST, before the clocks went forward
        (87_000_000, "healthy"),  # as long as the deadline: still a usable start
        (None, "not_reporting"),  # no duration: counted from the finish at 03:30 PST
        (87_000_001, "not_reporting"),
        (-1, "not_reporting"),
        (True, "not_reporting"),
        pytest.param("7200000", "not_reporting", id="duration-as-text"),
    ],
)
def test_calendar_days_count_from_the_start_of_the_latest_pass(duration_ms, state):
    extra = {} if duration_ms is None else {"duration_ms": duration_ms}
    latest = _record("pass_finished", "succeeded", "2026-03-07T11:30:00.000Z", **extra)
    daily = {**HOURLY, "deadline_seconds": 87000, "timezone": "America/Los_Angeles"}

    assert derive_health(latest, datetime(2026, 3, 8, 11, 29, tzinfo=UTC), daily)["state"] == state


def test_only_a_pass_duration_moves_the_start():
    # A pass summary's duration is how long its writes took, not when the pass started.
    summary = _record("delivery", "acknowledged", "2026-03-07T11:30:00.000Z", duration_ms=7_200_000)
    daily = {**HOURLY, "deadline_seconds": 87000, "timezone": "America/Los_Angeles"}

    assert derive_health(summary, datetime(2026, 3, 8, 11, 29, tzinfo=UTC), daily)["state"] == "not_reporting"


@pytest.mark.parametrize(
    ("now", "state"),
    [
        pytest.param("2026-11-10T11:30:00", "healthy", id="at-the-deadline"),
        pytest.param("2026-11-10T11:30:01", "not_reporting", id="just-past-the-deadline"),
    ],
)
def test_a_pass_duration_changes_nothing_in_elapsed_time(now, state):
    latest = _record("pass_finished", "succeeded", "2026-11-10T09:30:00.000Z", duration_ms=1_800_000)

    assert derive_health(latest, _at_time(now), HOURLY)["state"] == state


@pytest.mark.parametrize(
    ("ahead", "state", "explanation"),
    [
        pytest.param(
            timedelta(days=1),
            "unknown",
            "the latest pass that found no work is in the future; check the producer clock",
            id="a-day-ahead",
        ),
        pytest.param(timedelta(minutes=4), "healthy", "latest delivery is acknowledged", id="four-minutes-ahead"),
    ],
)
def test_an_idle_pass_ahead_of_now_is_trusted_only_within_the_clock_tolerance(ahead, state, explanation):
    old = _record("delivery", "acknowledged", "2026-11-05T00:00:00.000Z")

    assessment = derive_health(old, NOW, HOURLY, idle_at=_at(ahead))

    assert (assessment["state"], assessment["explanation"]) == (state, explanation)


@pytest.mark.parametrize(
    ("zone", "state"),
    [
        pytest.param("America/Los_Angeles", "healthy", id="known-zone-counts-a-calendar-day"),
        pytest.param("Mars/Olympus_Mons", "not_reporting", id="unknown-zone"),
        pytest.param("", "not_reporting", id="empty-name"),
        pytest.param(3, "not_reporting", id="not-a-name"),
        pytest.param(None, "not_reporting", id="none"),
    ],
)
def test_an_unknown_time_zone_counts_elapsed_time(zone, state):
    # Clocks go back on 2026-11-01 in Los Angeles, so one calendar day after 02:30 PDT is 25 elapsed hours.
    latest = _record("pass_finished", "succeeded", "2026-10-31T09:30:00.000Z")
    daily = {**HOURLY, "deadline_seconds": 86400, "timezone": zone}

    assert derive_health(latest, _at_time("2026-11-01T10:00:00"), daily)["state"] == state


# The Transitions table of the reference page. Like the table, the cases assume an hourly configuration with a
# two-hour reporting deadline (HOURLY), unless they say otherwise.

# An installation that became active an hour before NOW, and its first pass, which finished two minutes before NOW.
NEW_INSTALLATION = {**HOURLY, "expected_since": _at(timedelta(hours=-1))}
FIRST_PASS = _record("pass_finished", "succeeded", "2026-11-10T11:58:00.000Z")
# A check that was current when WINDOW started: its last pass is from before the window.
HOURLY_WITH_MAINTENANCE = {**HOURLY, "maintenance": WINDOW}
PASS_BEFORE_THE_WINDOW = _record("pass_finished", "succeeded", "2026-11-10T07:00:00.000Z")
# An idle installation: its latest pass found no work, and its latest pass summaries are from ten hours before NOW.
IDLE_PASS = _record("pass_finished", "no_work")
LAST_SUMMARIES_AT = _at(timedelta(hours=-10))


def _check(latest, expectation, *, now=NOW, **options) -> dict:
    """The ``derive_health`` arguments that assess a check at ``now``: its latest record, expectation and options."""
    return {"latest": latest, "now": now, "expectation": expectation, **options}


# The cases of test_every_documented_transition_gives_its_health, in the order of the Transitions table's rows.
TRANSITIONS = [
    pytest.param(
        [_check(None, NEW_INSTALLATION)],
        [("unknown", "waiting for the first record, due by 2026-11-10T13:00:00.000Z", None)],
        id="active-for-an-hour-without-a-record",
    ),
    pytest.param(
        [_check(None, NEW_INSTALLATION, now=_at_time("2026-11-10T13:30:00"))],
        [("not_reporting", "no record has been received", None)],
        id="never-reported-two-hours-after-becoming-active",
    ),
    pytest.param(
        [_check(FIRST_PASS, NEW_INSTALLATION)],
        [("healthy", "latest pass_finished is succeeded", "succeeded")],
        id="first-pass-finishes",
    ),
    pytest.param(
        [_check(FIRST_PASS, NEW_INSTALLATION, now=_at_time("2026-11-10T14:30:00"))],
        [("not_reporting", "no record within the 7200 s reporting deadline", "succeeded")],
        id="no-pass-finishes-for-two-hours",
    ),
    pytest.param(
        [_check(_record("pass_finished", "failed", reason={"code": "contexts_failed"}), HOURLY)],
        [("failed", "latest pass_finished is failed (contexts_failed)", "failed")],
        id="next-pass-fails",
    ),
    pytest.param(
        [_check(_record("pass_finished", "succeeded"), HOURLY)],
        [("healthy", "latest pass_finished is succeeded", "succeeded")],
        id="following-pass-succeeds",
    ),
    pytest.param(
        [_check(_record("pass_finished", "succeeded", _at(timedelta(weeks=-1))), ON_DEMAND)],
        [("healthy", "latest pass_finished is succeeded", "succeeded")],
        id="on-demand-installation-idle-for-a-week",
    ),
    pytest.param(
        [
            _check(
                _record("probe", "ok", component="attribution_service"),
                HOURLY,
                collection_error="connection_failed",
            )
        ],
        [("unknown", "collection error: connection_failed", "ok")],
        id="monitoring-cannot-reach-the-service",
    ),
    pytest.param(
        [_check(_record("delivery", "uncertain", destination="events", counts={"uncertain": 1}), HOURLY)],
        [("unknown", "latest delivery status uncertain does not establish health", "uncertain")],
        id="kafka-write-times-out",
    ),
    pytest.param(
        [_check(_record("delivery", "failed", destination="db", counts={"acknowledged": 1, "failed": 1}), HOURLY)],
        [("failed", "latest delivery is failed", "failed")],
        id="failed-write-before-a-successful-one",
    ),
    pytest.param(
        [
            _check(_record("delivery", "acknowledged", destination="events", counts={"acknowledged": 117}), HOURLY),
            _check(_record("delivery", "failed", destination="db", counts={"acknowledged": 116, "failed": 1}), HOURLY),
        ],
        [
            ("healthy", "latest delivery is acknowledged", "acknowledged"),
            ("failed", "latest delivery is failed", "failed"),
        ],
        id="one-pass-summary-per-output",
    ),
    pytest.param(
        [_check(None, {**HOURLY, "enabled": False, "required": False})],
        [("not_configured", "the optional feature is disabled", None)],
        id="optional-output-disabled",
    ),
    pytest.param(
        [_check(None, {**HOURLY, "enabled": False})],
        [("failed", "a required check is not configured", None)],
        id="required-output-not-configured",
    ),
    pytest.param(
        [
            _check(None, {**HOURLY, "applicable": False}),
            _check(_record("probe", "failed", component="kubernetes_daemon"), {**HOURLY, "applicable": False}),
        ],
        [
            ("not_applicable", "the check does not apply to this installation", None),
            ("not_applicable", "the check does not apply to this installation", "failed"),
        ],
        id="kubernetes-check-on-a-slurm-only-installation",
    ),
    pytest.param(
        [_check(_record("pass_finished", "succeeded", _at(timedelta(minutes=10))), HOURLY)],
        [("unknown", "the record time is in the future; check the producer clock", "succeeded")],
        id="producer-clock-ten-minutes-ahead",
    ),
    pytest.param(
        [
            _check(_record("pass_finished", "succeeded", path="test", config="hourly-test"), HOURLY),
            _check(_record("pass_finished", "failed", path="production", config="hourly"), HOURLY),
        ],
        [
            ("healthy", "latest pass_finished is succeeded", "succeeded"),
            ("failed", "latest pass_finished is failed", "failed"),
        ],
        id="configurations-labeled-production-and-test",
    ),
    pytest.param(
        [
            # During the window, after the check would have been due without it.
            _check(PASS_BEFORE_THE_WINDOW, HOURLY_WITH_MAINTENANCE, now=_at_time("2026-11-10T09:30:00")),
            # A full deadline after the window ends, and just after that.
            _check(PASS_BEFORE_THE_WINDOW, HOURLY_WITH_MAINTENANCE, now=_at_time("2026-11-10T12:00:00")),
            _check(PASS_BEFORE_THE_WINDOW, HOURLY_WITH_MAINTENANCE, now=_at_time("2026-11-10T12:00:00.001")),
        ],
        [
            ("healthy", "latest pass_finished is succeeded", "succeeded"),
            ("healthy", "latest pass_finished is succeeded", "succeeded"),
            ("not_reporting", "no record within the 7200 s reporting deadline", "succeeded"),
        ],
        id="maintenance-window-starts-while-current",
    ),
    pytest.param(
        [
            _check(IDLE_PASS, HOURLY),
            _check(
                _record("delivery", "acknowledged", LAST_SUMMARIES_AT, destination="db", counts={"acknowledged": 3}),
                HOURLY,
                idle_at=IDLE_PASS["observed_at"],
            ),
            _check(
                _record("evidence", "ok", LAST_SUMMARIES_AT, connector="log.applog", counts={"contexts_ok": 3}),
                HOURLY,
                idle_at=IDLE_PASS["observed_at"],
            ),
        ],
        [
            ("healthy", "latest pass_finished is no_work", "no_work"),
            ("healthy", "latest delivery is acknowledged", "acknowledged"),
            ("healthy", "latest evidence is ok", "ok"),
        ],
        id="idle-passes-find-no-work",
    ),
]


@pytest.mark.parametrize(("checks", "expected"), TRANSITIONS)
def test_every_documented_transition_gives_its_health(checks, expected):
    """One case per row of the Transitions table, except the daylight-saving row, which has its own test.

    A row with more than one check, or with one check at more than one time, expects an assessment for each.
    """
    assessments = [derive_health(**check) for check in checks]

    assert [(item["state"], item["explanation"], item["last_status"]) for item in assessments] == expected


# The daylight-saving row: a daily pass at 03:30 Pacific time, with a deadline of one day plus a 10-minute grace
# period. The previous pass finished at 03:30 Pacific daylight time, the day before the clocks go back, and the next
# one arrives at 03:30 Pacific standard time, 25 hours later.
DAILY_WITH_GRACE = {**HOURLY, "deadline_seconds": 86_400 + 600}
PREVIOUS_DAILY_PASS = _record("pass_finished", "succeeded", "2026-10-31T10:30:00.000Z")
NEXT_DAILY_PASS_AT = "2026-11-01T11:30:00"


@pytest.mark.parametrize(
    ("expectation", "now", "state"),
    [
        pytest.param(
            {**DAILY_WITH_GRACE, "timezone": "America/Los_Angeles"},
            NEXT_DAILY_PASS_AT,
            "healthy",
            id="calendar-day-on-pacific-clocks",
        ),
        pytest.param(DAILY_WITH_GRACE, NEXT_DAILY_PASS_AT, "not_reporting", id="elapsed-time"),
        # In elapsed time, the check is late for the 50 minutes before the next pass arrives.
        pytest.param(
            DAILY_WITH_GRACE, "2026-11-01T10:40:00", "healthy", id="elapsed-time-50-minutes-before-the-next-pass"
        ),
        pytest.param(DAILY_WITH_GRACE, "2026-11-01T10:40:00.001", "not_reporting", id="elapsed-time-just-after-that"),
    ],
)
def test_the_documented_daylight_saving_transition_counts_a_calendar_day(expectation, now, state):
    """The daylight-saving row of the reference page's Transitions table."""
    assert derive_health(PREVIOUS_DAILY_PASS, _at_time(now), expectation)["state"] == state


def _transition_health_cells() -> list[str]:
    """The Health cell of each row of the reference page's Transitions table, in order."""
    section = REFERENCE.read_text().split("### Transitions", 1)[1].split("\n#", 1)[0]
    _header, _delimiter, *cells = re.findall(r"^\| .*? \| .*? \| (.*) \|$", section, flags=re.M)
    return cells


def _named_states(text: str) -> list[str]:
    """The health states that ``text`` names in backticks, in order, each once."""
    return list(dict.fromkeys(word for word in re.findall(r"`(\w+)`", text) if word in HEALTH_STATES))


def _expected_states(case) -> list[str]:
    """The states that a transition case expects, in order, each once."""
    _checks, assessments = case.values
    return list(dict.fromkeys(state for state, _explanation, _last_status in assessments))


def test_each_transitions_row_names_the_states_of_its_case():
    """The Transitions table has a row for each transition case, in the same order, then the daylight-saving row.

    Each row names, in backticks, the states that its case expects.
    """
    *cells, daylight_saving = _transition_health_cells()
    expected = {case.id: _expected_states(case) for case in TRANSITIONS}
    # The maintenance row says when the check becomes late, not which state it is in.
    expected["maintenance-window-starts-while-current"] = []

    assert len(cells) == len(TRANSITIONS)
    assert {case.id: _named_states(cell) for case, cell in zip(TRANSITIONS, cells, strict=True)} == expected
    assert _named_states(daylight_saving) == ["healthy", "not_reporting"]


# The reference cases: the situations and transitions tables above, exported as JSON, so that tests of the health
# rules supplied for a monitoring stack can replay them and expect the assessments of derive_health.
REFERENCE_CASES = Path(__file__).parent / "fixtures" / "operations" / "health_reference_cases.json"
OPTIONS = ("collection_error", "idle_at")


def _table_cases():
    """Yield the id, derive_health arguments and expected assessment fields of each case of the two tables.

    A transition with more than one check gives one case per check, numbered from 1.
    """
    for case in SITUATIONS:
        latest, expectation, options, state = case.values
        yield case.id, _check(latest, expectation, **options), {"state": state}
    for case in TRANSITIONS:
        checks, expected = case.values
        for number, (check, (state, explanation, last_status)) in enumerate(zip(checks, expected, strict=True), 1):
            case_id = case.id if len(checks) == 1 else f"{case.id}-{number}"
            yield case_id, check, {"state": state, "explanation": explanation, "last_status": last_status}


def _as_reference_case(case_id: str, check: Mapping[str, object]) -> dict:
    """The inputs of a reference case, as the JSON file holds them, from its ``derive_health`` arguments."""
    options = {key: check[key] for key in OPTIONS if key in check}
    return json.loads(
        json.dumps(
            {
                "id": case_id,
                "now": utc_timestamp(check["now"]),
                "latest": check["latest"],
                "expectation": check["expectation"],
                "options": options,
            }
        )
    )


def _replayed(case: Mapping[str, object]) -> dict:
    """The ``derive_health`` arguments of a reference case read from JSON."""
    now = datetime.fromisoformat(case["now"])
    return {"latest": case["latest"], "now": now, "expectation": case["expectation"], **case["options"]}


def _reference_cases() -> list[dict]:
    return json.loads(REFERENCE_CASES.read_text())["cases"]


def test_the_reference_cases_are_the_cases_of_the_health_tables():
    """Each reference case has the inputs of its table case and the assessment fields that the table expects."""
    tables = list(_table_cases())
    cases = _reference_cases()

    assert [case["id"] for case in cases] == [case_id for case_id, _check, _expected in tables]
    for case, (case_id, check, expected) in zip(cases, tables, strict=True):
        assert {key: case[key] for key in ("id", "now", "latest", "expectation", "options")} == _as_reference_case(
            case_id, check
        )
        assert {key: case["assessment"][key] for key in expected} == expected


@pytest.mark.parametrize("case", _reference_cases(), ids=lambda case: case["id"])
def test_each_reference_case_replays_to_its_assessment(case):
    assert derive_health(**_replayed(case)) == case["assessment"]
