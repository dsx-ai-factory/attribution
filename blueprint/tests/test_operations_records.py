# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import json
import pickle
import re
import socket
import ssl
import time
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from types import MappingProxyType

import pytest
import requests

from attribution_blueprint.operations import (
    REASON_CODES,
    SCHEMA_VERSION,
    STATUSES_BY_KIND,
    InvalidRecordError,
    InvalidTimestampError,
    contains_credential,
    is_timezone,
    new_record,
    parse_timestamp,
    records as records_module,
    redact_text,
    safe_reason,
    utc_timestamp,
    validate_record,
)

FIXTURES = Path(__file__).parent / "fixtures" / "operations"
EXAMPLES = (FIXTURES / "example_records.json", FIXTURES / "example_outcomes.json")
REFERENCE = Path(__file__).parents[1] / "docs" / "operational_status.md"


def _examples() -> list[tuple[str, dict]]:
    """Every example record, named by its file and its position there, such as ``example_records-01``."""
    return [
        (f"{path.stem}-{number:02d}", record)
        for path in EXAMPLES
        for number, record in enumerate(json.loads(path.read_text()), start=1)
    ]


def _evidence(**overrides) -> dict:
    record = {
        "schema_version": "1",
        "record_id": "r1",
        "kind": "evidence",
        "installation_id": "example-slurm",
        "component": "blueprint",
        "path": "production",
        "source": "report",
        "status": "ok",
        "observed_at": "2026-11-10T08:00:00.000Z",
        "pass_id": "pass-1",
        "seq": 3,
        "execution": {"context_id": "4242"},
        "connector": "log.applog",
    }
    record.update(overrides)
    return record


def _delivery(**overrides) -> dict:
    record = _evidence(kind="delivery", status="acknowledged", destination="db")
    record.pop("connector")
    record.update(overrides)
    return record


def _pass_started(**overrides) -> dict:
    record = _evidence(kind="pass_started", status="started")
    for key in ("execution", "connector"):
        record.pop(key)
    record.update(overrides)
    return record


def _reason(code: str = "exception", **details) -> dict:
    return {"code": code, "details": details} if details else {"code": code}


# Examples and the reference page


# The example files are read when the tests are collected, so that each record is a case of its own; a file that is
# not valid JSON therefore stops collection. Kinds and statuses repeat, so an id starts with the record's name.
@pytest.mark.parametrize(
    "record",
    [pytest.param(record, id=f"{name}-{record.get('kind')}-{record.get('status')}") for name, record in _examples()],
)
def test_example_records_are_valid(record):
    assert validate_record(record) == []


def test_examples_cover_every_kind_and_status():
    examples = [record for _name, record in _examples()]

    assert {(record["kind"], record["status"]) for record in examples} == {
        (kind, status) for kind, statuses in STATUSES_BY_KIND.items() for status in statuses
    }
    assert any(record["kind"] == "delivery" and "execution" not in record for record in examples)
    assert any(record["kind"] == "delivery" and record["source"] == "probe" for record in examples)


def test_example_passes_leave_room_for_the_records_of_their_attempts():
    # A pass_started record has seq 0, and each attempt that the pass finished sent a context_started and a
    # context_finished record after it, so the pass's pass_finished record comes after all of them.
    passes = [
        (name, record) for name, record in _examples() if record["kind"] == "pass_finished" and "counts" in record
    ]

    assert passes
    assert [name for name, record in passes if record["seq"] <= 2 * record["counts"]["finished"]] == []


def test_reference_page_examples_are_valid():
    blocks = re.findall(r"```json\n(.*?)```", REFERENCE.read_text(), flags=re.S)

    assert blocks
    for block in blocks:
        assert validate_record(json.loads(block)) == []


def test_reference_page_record_fields_match_the_validator():
    section = REFERENCE.read_text().split("## Record fields", 1)[1].split("\n## ", 1)[0]

    documented = set(re.findall(r"^\| `(\w+)` \|", section, flags=re.M))

    by_kind = set().union(*records_module._OPTIONAL_BY_KIND.values())
    assert documented == set(records_module._REQUIRED) | records_module._COMMON_OPTIONAL | by_kind


def test_reference_page_record_kinds_match_the_validator():
    section = REFERENCE.read_text().split("## Record kinds", 1)[1].split("\n## ", 1)[0]
    rows = re.findall(r"^\| `(\w+)` \| .*? \| (.*?) \|$", section, flags=re.M)

    documented = {kind: set(re.findall(r"`(\w+)`", statuses)) for kind, statuses in rows}

    assert documented == {kind: set(statuses) for kind, statuses in STATUSES_BY_KIND.items()}


def test_reference_page_fields_by_kind_match_the_validator():
    section = REFERENCE.read_text().split("## Fields by kind", 1)[1].split("\n## ", 1)[0]
    rows = re.findall(r"^\| `(\w+)` \| (.*?) \| (.*?) \|$", section, flags=re.M)

    documented = {kind: (set(re.findall(r"`(\w+)`", req)), set(re.findall(r"`(\w+)`", opt))) for kind, req, opt in rows}
    expected = {
        kind: (
            set(records_module._REQUIRED_BY_KIND[kind]),
            set(records_module._OPTIONAL_BY_KIND[kind]) - set(records_module._REQUIRED_BY_KIND[kind]),
        )
        for kind in STATUSES_BY_KIND
    }
    assert documented == expected


def test_reference_page_reason_codes_match_the_validator():
    section = REFERENCE.read_text().split("### Reason codes", 1)[1].split("\n#", 1)[0]

    assert set(re.findall(r"^\| `(\w+)` \|", section, flags=re.M)) == REASON_CODES


def test_reference_page_reason_details_match_the_validator():
    section = REFERENCE.read_text().split("### Reason details", 1)[1].split("\n#", 1)[0]
    operations = re.search(r"^\| `operation` \| (.*) \|$", section, flags=re.M).group(1)

    assert set(re.findall(r"^\| `(\w+)` \|", section, flags=re.M)) == records_module._DETAIL_FIELDS
    assert set(re.findall(r"`(\w+)`", operations)) == records_module.OPERATIONS


# Building records


def test_new_record_fills_the_envelope():
    def build():
        return new_record(
            "pass_started", installation_id="example-slurm", component="blueprint", status="started", pass_id="p", seq=0
        )

    first, second = build(), build()

    assert first["schema_version"] == SCHEMA_VERSION
    assert "path" not in first  # no default label, so an unlabeled run is never reported as production
    assert first["source"] == "report"
    assert len(first["record_id"]) == 32
    assert first["record_id"] != second["record_id"]
    assert parse_timestamp(first["observed_at"]).tzinfo is not None


def test_new_record_keeps_a_path_label_that_is_given():
    record = new_record(
        "pass_started",
        installation_id="example-slurm",
        component="blueprint",
        status="started",
        path="test",
        pass_id="p",
        seq=0,
    )

    assert record["path"] == "test"


@pytest.mark.parametrize(
    ("path", "valid"),
    [
        ("production", True),
        ("test-2", True),
        pytest.param("-", False, id="hyphen-only"),
        pytest.param("", False, id="empty"),
    ],
)
def test_a_path_label_is_optional_but_must_be_a_label(path, valid):
    unlabeled = _evidence()
    unlabeled.pop("path")

    assert validate_record(unlabeled) == []
    assert (validate_record(_evidence(path=path)) == []) is valid


def test_new_record_rejects_an_invalid_record():
    with pytest.raises(InvalidRecordError) as raised:
        new_record("evidence", installation_id="example-slurm", component="blueprint", status="ok", pass_id="p", seq=1)

    assert "field 'connector' is required for evidence records" in raised.value.problems
    assert "field 'counts' is required for evidence records" in raised.value.problems


@pytest.mark.parametrize("observed_at", ["", "yesterday"], ids=["empty", "malformed"])
def test_new_record_rejects_an_observation_time_that_is_not_a_timestamp(observed_at):
    with pytest.raises(InvalidRecordError) as raised:
        new_record(
            "pass_started",
            installation_id="example-slurm",
            component="blueprint",
            status="started",
            observed_at=observed_at,
            pass_id="p",
            seq=0,
        )

    assert raised.value.problems == ["observed_at must be a YYYY-MM-DDTHH:MM:SS.mmmZ timestamp"]


def test_new_record_stamps_the_current_utc_time_when_observed_at_is_omitted():
    before = datetime.now(UTC)

    record = new_record(
        "pass_started", installation_id="example-slurm", component="blueprint", status="started", pass_id="p", seq=0
    )

    # The stamp keeps whole milliseconds, so it can be up to a millisecond before the call.
    assert before - timedelta(milliseconds=1) <= parse_timestamp(record["observed_at"]) <= datetime.now(UTC)


def test_an_invalid_record_error_keeps_its_problems_through_pickling():
    error = InvalidRecordError(["field 'connector' is required", "seq must be an integer"])

    restored = pickle.loads(pickle.dumps(error))

    assert str(restored) == "field 'connector' is required; seq must be an integer"
    assert restored.problems == ["field 'connector' is required", "seq must be an integer"]


# Fields allowed per kind


@pytest.mark.parametrize("field", ["log_lines", "observations", "verdict", "symptoms", "user_name", "job_name"])
def test_fields_outside_the_allow_list_are_rejected(field):
    assert f"field {field!r} is not allowed for evidence records" in validate_record(_evidence(**{field: "x"}))


def test_fields_of_another_kind_are_rejected():
    assert "field 'destination' is not allowed for evidence records" in validate_record(_evidence(destination="db"))


def test_execution_identity_rejects_workload_details():
    problems = validate_record(_evidence(execution={"context_id": "4242", "user_name": "a", "std_out": "/x/y.out"}))

    assert "execution.'std_out' is not allowed" in problems
    assert "execution.'user_name' is not allowed" in problems


def test_a_pass_summary_needs_counts():
    summary = _delivery()
    summary.pop("execution")

    assert "field 'counts' is required for delivery records" in validate_record(summary)
    assert validate_record({**summary, "counts": {"acknowledged": 117}}) == []


def test_a_reported_delivery_needs_its_pass_and_a_hub_read_back_needs_an_attempt():
    reported = _delivery()
    for key in ("pass_id", "seq"):
        reported.pop(key)
    read_back = _delivery(source="probe", status="verified", counts={"checked": 1})
    for key in ("pass_id", "seq", "execution"):
        read_back.pop(key)

    assert "field 'pass_id' is required for delivery records" in validate_record(reported)
    assert validate_record(read_back) == ["field 'execution' is required for delivery records"]


def test_sources_must_fit_the_kind():
    probe = _pass_started(kind="probe", status="ok")
    for key in ("pass_id", "seq"):
        probe.pop(key)

    assert "source must be one of ['report'] for evidence records" in validate_record(_evidence(source="probe"))
    assert "source must be one of ['probe', 'scrape'] for probe records" in validate_record(probe)


def test_status_must_belong_to_the_kind():
    assert any(problem.startswith("status must be one of") for problem in validate_record(_evidence(status="verified")))


@pytest.mark.parametrize("field", ["kind", "status", "component", "source", "stage", "evidence_source"])
@pytest.mark.parametrize(
    "value",
    [
        pytest.param(["evidence"], id="list"),
        pytest.param({"a": 1}, id="object"),
        pytest.param(None, id="null"),
        pytest.param(3, id="number"),
    ],
)
def test_non_string_choices_are_reported_not_raised(field, value):
    assert validate_record(json.loads(json.dumps(_evidence(**{field: value})))) != []


def test_non_object_records_are_reported():
    assert validate_record(["not", "a", "record"]) == ["record must be a JSON object"]


@pytest.mark.parametrize(
    "version",
    [
        pytest.param("2", id="future-version"),
        pytest.param("0", id="earlier-version"),
        pytest.param("1.0", id="decimal-spelling-of-1"),
    ],
)
def test_unknown_schema_versions_are_rejected(version):
    assert validate_record(_evidence(schema_version=version)) == ["schema_version must be '1'"]


def test_unknown_kinds_are_rejected():
    assert validate_record(_evidence(kind="pass_paused")) == [
        "kind must be one of ['context_finished', 'context_started', 'delivery', 'evidence', 'heartbeat', "
        "'pass_finished', 'pass_started', 'probe']"
    ]


# Value formats and limits


@pytest.mark.parametrize(
    "value",
    [
        "2026-11-10T08:00:00+05:30",
        "2026-11-10T08:00:00Z",
        "2026-11-10T08:00:00.1Z",
        "2026-11-10T08:00:00.123456Z",
        "2026-11-10 08:00:00.000Z",
        "yesterday",
        "2026-11-10T24:00:00.000Z",  # some Python versions read this as the next midnight
        "2026-13-10T08:00:00.000Z",  # the right form, but there is no month 13
        "2026-02-30T08:00:00.000Z",  # the right form, but there is no 30 February
        "\uff12\uff10\uff12\uff16-11-10T08:00:00.000Z",  # fullwidth digits, which are not ASCII
        1731225600,
    ],
)
def test_timestamps_must_have_millisecond_utc_form(value):
    assert "observed_at must be a YYYY-MM-DDTHH:MM:SS.mmmZ timestamp" in validate_record(_evidence(observed_at=value))


@pytest.mark.parametrize(
    ("record", "problems"),
    [
        pytest.param(_evidence(schema_version=1), ["schema_version must be '1'"], id="schema-version-as-a-number"),
        pytest.param(_evidence(seq=-1), ["seq must be an integer from 0 to 9007199254740991"], id="negative-seq"),
        pytest.param(_evidence(seq=True), ["seq must be an integer from 0 to 9007199254740991"], id="boolean-seq"),
        pytest.param(_evidence(seq="3"), ["seq must be an integer from 0 to 9007199254740991"], id="seq-as-text"),
        pytest.param(
            _evidence(duration_ms=1.5),
            ["duration_ms must be an integer from 0 to 9007199254740991"],
            id="fractional-duration",
        ),
        pytest.param(_evidence(execution=["4242"]), ["execution must be an object"], id="execution-as-a-list"),
        pytest.param(
            _evidence(execution={"job_id": "1"}),
            ["execution.context_id is required"],
            id="execution-without-context-id",
        ),
        pytest.param(
            _pass_started(window={"start": "2026-11-10T08:00:00.000Z"}),
            ["window must be an object with exactly start and end"],
            id="window-without-an-end",
        ),
    ],
)
def test_a_malformed_field_is_reported_with_its_problem(record, problems):
    assert validate_record(record) == problems


def test_window_must_be_ordered_and_may_be_empty():
    later = {"start": "2026-11-10T09:00:00.000Z", "end": "2026-11-10T08:00:00.000Z"}
    instant = {"start": "2026-11-10T08:00:00.000Z", "end": "2026-11-10T08:00:00.000Z"}

    assert "window.start must not be after window.end" in validate_record(_pass_started(window=later))
    assert validate_record(_pass_started(window=instant)) == []


@pytest.mark.parametrize(
    ("counts", "valid"),
    [
        pytest.param({"observations": records_module.MAX_INTEGER}, True, id="largest-integer"),
        pytest.param({"observations": records_module.MAX_INTEGER + 1}, False, id="integer-too-large"),
        pytest.param({"observations": -1}, False, id="negative"),
        pytest.param({"observations": True}, False, id="boolean"),
        pytest.param({"observations": 1.5}, False, id="fraction"),
        pytest.param({"Observations": 1}, False, id="name-not-snake-case"),
        pytest.param({f"count_{i}": 1 for i in range(32)}, True, id="32-entries"),
        pytest.param({f"count_{i}": 1 for i in range(33)}, False, id="33-entries"),
    ],
)
def test_counts_limits(counts, valid):
    assert (validate_record(_evidence(counts=counts)) == []) is valid


def test_strings_longer_than_any_field_allows_are_rejected_quickly():
    record = _evidence(
        status="collection_failed", reason=_reason(error_type="a" * 1_000_000), log_lines="b" * 1_000_000
    )

    started = time.perf_counter()
    problems = validate_record(record)

    assert time.perf_counter() - started < 1.0
    assert "reason.details.error_type is longer than 512 characters" in problems
    assert "log_lines is longer than 512 characters" in problems


# Kueue and KAI job IDs are <namespace>/<name>: up to 63 + 1 + 253 characters.
KUBERNETES_JOB_ID = "n" * 63 + "/" + "w" * 253


@pytest.mark.parametrize(
    "record",
    [
        _evidence(execution={"context_id": "4242", "job_id": KUBERNETES_JOB_ID}),
        _pass_started(selectors={"ids": [KUBERNETES_JOB_ID]}),
        _evidence(execution={"context_id": "4242", "job_id": "j" * records_module.MAX_STRING}),
    ],
    ids=["kubernetes-job-id", "selected-kubernetes-job-id", "max-string"],
)
def test_identifiers_up_to_the_record_string_limit_are_accepted(record):
    assert validate_record(record) == []


@pytest.mark.parametrize(
    ("record", "problem"),
    [
        (
            _evidence(execution={"context_id": "4242", "job_id": "j" * (records_module.MAX_STRING + 1)}),
            "execution.job_id must be printable ASCII without spaces, at most 512 characters",
        ),
        (
            _pass_started(selectors={"nodelist": "j" * (records_module.MAX_STRING + 1)}),
            "selectors.nodelist must be printable ASCII without spaces, at most 512 characters",
        ),
    ],
    ids=["execution", "nodelist"],
)
def test_an_identifier_longer_than_the_record_string_limit_is_rejected(record, problem):
    assert problem in validate_record(record)


# Reasons


@pytest.mark.parametrize("code", sorted(REASON_CODES))
def test_every_documented_reason_code_is_accepted(code):
    assert validate_record(_evidence(status="collection_failed", reason=_reason(code))) == []


@pytest.mark.parametrize("code", ["connection_refused", "Exception", pytest.param("", id="empty"), None, 3])
def test_undocumented_reason_codes_are_rejected(code):
    problems = validate_record(_evidence(status="collection_failed", reason={"code": code}))

    assert "reason.code must be one of the documented reason codes" in problems


@pytest.mark.parametrize("field", ["message", "text", "traceback", "url", "path"])
def test_a_reason_has_no_free_text_field(field):
    at_top = validate_record(_evidence(status="collection_failed", reason={"code": "exception", field: "boom"}))
    in_details = validate_record(_evidence(status="collection_failed", reason=_reason(**{field: "boom"})))

    assert f"reason.{field!r} is not allowed" in at_top
    assert f"reason.details.{field!r} is not allowed" in in_details


@pytest.mark.parametrize(
    ("detail", "value", "valid"),
    [
        ("error_type", "HTTPError", True),
        ("error_type", "requests.exceptions.HTTPError", True),
        ("error_type", "not a class name", False),
        ("error_type", 3, False),
        ("http_status", 99, False),
        ("http_status", 100, True),
        ("http_status", 599, True),
        ("http_status", 600, False),
        ("http_status", True, False),
        ("errno", 0, False),
        ("errno", 2, True),
        ("errno", 65535, True),
        ("errno", 65536, False),
        ("operation", "collect", True),
        ("operation", "upload", False),
        ("endpoint", "https://logs.example.com", True),
        ("endpoint", "http://127.0.0.1:8000", True),
        ("endpoint", "https://logs.example.com/select", False),
        ("endpoint", "https://logs.example.com?x=1", False),
        ("endpoint", "https://svc@logs.example.com", False),
        ("endpoint", "logs.example.com:443", False),
        ("attempts", 0, True),
        ("attempts", 3, True),
        ("attempts", -1, False),
        ("attempts", 1.5, False),
    ],
)
def test_reason_detail_formats(detail, value, valid):
    record = _evidence(status="collection_failed", reason=_reason(**{detail: value}))

    assert (validate_record(record) == []) is valid


@pytest.mark.parametrize(
    "reason",
    [
        pytest.param(None, id="null"),
        pytest.param("timeout", id="bare-code"),
        pytest.param(["timeout"], id="list"),
        pytest.param({"code": "timeout", "details": "slow"}, id="text-details"),
    ],
)
def test_malformed_reasons_are_reported_not_raised(reason):
    assert validate_record(_evidence(status="collection_failed", reason=reason)) != []


# Producer, scope and selection


@pytest.mark.parametrize(
    ("producer_id", "valid"),
    [("7d1e0c52b4a94f3e9a1b2c3d4e5f6a7b", True), ("blueprint/host-1/4242", True), ("a b", False)],
)
def test_producer_id_is_an_identifier(producer_id, valid):
    assert (validate_record(_evidence(producer_id=producer_id)) == []) is valid


@pytest.mark.parametrize(
    ("name", "known", "well_formed"),
    [
        ("America/Los_Angeles", True, True),
        ("UTC", True, True),
        ("Etc/GMT+5", True, True),
        ("America/Argentina/Buenos_Aires", True, True),
        # Well formed, but not a zone in the database: unknown, a directory, the wrong case.
        ("Mars/Olympus_Mons", False, True),
        ("America", False, True),
        ("america/los_angeles", False, True),
        ("America/Los Angeles", False, False),
        ("../etc/passwd", False, False),
        ("/etc/localtime", False, False),
        pytest.param("", False, False, id="empty"),
        pytest.param("A" * 64, False, True, id="64-characters"),
        pytest.param("A" * 65, False, False, id="65-characters"),
        (3, False, False),
        (None, False, False),
        pytest.param(["UTC"], False, False, id="name-in-a-list"),
    ],
)
def test_timezone_names(name, known, well_formed):
    # Records need only a well-formed name, so a producer with newer time zone data is never rejected.
    assert is_timezone(name) is known
    assert (validate_record(_pass_started(timezone=name)) == []) is well_formed


def test_scope_fields_belong_to_pass_records():
    scope = {"timezone": "UTC", "selectors": {"ids": ["4242"]}}

    assert validate_record(_pass_started(**scope)) == []
    assert validate_record(_pass_started(kind="pass_finished", status="succeeded", **scope)) == []
    assert "field 'timezone' is not allowed for evidence records" in validate_record(_evidence(timezone="UTC"))


@pytest.mark.parametrize(
    ("selectors", "valid"),
    [
        pytest.param({"ids": ["4242", "4250"]}, True, id="job-ids"),
        pytest.param({"nodelist": "node[001-004]"}, True, id="nodelist"),
        pytest.param({"ids": ["team-a/train-llm"], "nodelist": "node001"}, True, id="kubernetes-job-id-and-nodelist"),
        pytest.param({}, False, id="empty"),
        pytest.param({"ids": []}, False, id="no-ids"),
        pytest.param({"ids": [str(i) for i in range(records_module.MAX_SELECTED_IDS)]}, True, id="most-ids-allowed"),
        pytest.param({"ids": [str(i) for i in range(records_module.MAX_SELECTED_IDS + 1)]}, False, id="too-many-ids"),
        pytest.param({"ids": "4242"}, False, id="ids-not-a-list"),
        pytest.param({"ids": ["has space"]}, False, id="id-with-a-space"),
        pytest.param({"ids": [4242]}, False, id="id-not-a-string"),
        pytest.param({"nodelist": "node 1"}, False, id="nodelist-with-a-space"),
        pytest.param({"partition": "batch"}, False, id="unknown-selector"),
        pytest.param(["4242"], False, id="not-an-object"),
    ],
)
def test_selector_formats(selectors, valid):
    assert (validate_record(_pass_started(selectors=selectors)) == []) is valid


# Credentials


# Synthetic credentials in this file are joined at run time so the repository secret scan does not flag them, and the
# ids of their cases describe them without showing them.
LEAKED_TEXT = [
    pytest.param("login failed: password=" + "hunter2xyz", id="password-pair"),
    # Values that start with asterisks but are not *** masks.
    pytest.param("login failed: password=*" + "Synthetic123", id="password-starting-with-an-asterisk"),
    pytest.param("login failed: password=***." + "Synthetic123", id="password-starting-with-asterisks-and-a-period"),
    pytest.param("config error: DB_PASSWORD=" + "hunter2xyz" + " is rejected", id="db-password-variable"),
    pytest.param("PGPASSWORD=" + "hunter2xyz" + " psql failed", id="pgpassword-variable"),
    pytest.param(
        "refresh failed: access_token=" + "ya29." + "a0AfH6SMBexample123" + " expired", id="access-token-pair"
    ),
    pytest.param("kafka: sasl_plain_password=" + "hunter2xyz" + " rejected", id="kafka-sasl-password"),
    pytest.param(
        "aws_secret_access_key = " + "wJalrXUtnFEMI/K7MDENG/" + "bPxRfiCYEXAMPLEKEY", id="secret-access-key-pair"
    ),
    pytest.param('{"username": "svc", "password": "' + "Synthetic123" + '"}', id="json-password-key"),
    pytest.param("{'sasl.username': 'svc', 'sasl.password': '" + "Synthetic123" + "'}", id="dotted-password-key"),
    pytest.param("MYSQL_ROOT_PASSWORD: " + "s3cr3tvalue", id="root-password-after-a-colon"),
    pytest.param("api_key: '" + "abcd1234" + "' rejected", id="quoted-api-key"),
    pytest.param("Authorization: Bearer " + "abcdef0123456789", id="bearer-authorization-header"),
    pytest.param(
        "Authorization: ApiKey " + "VnVhQ2ZHY0JDZGJrUW0tZTVhT3g6dWkybHAyYXhU", id="api-key-authorization-header"
    ),
    pytest.param("Settings(authorization='Bearer " + "abc123def456ghi" + "')", id="authorization-setting"),
    pytest.param("GET https://user:" + "hunter2" + "@logs.example.com/api failed", id="url-user-information"),
    pytest.param("redis://:" + "hunter2pw" + "@cache.example.com:6379/0", id="url-password-without-a-user"),
    pytest.param("connect admin:" + "hunter2" + "@db.example.com failed", id="user-information-before-a-domain"),
    pytest.param("connect admin:" + "hunter2" + "@10.0.0.5 failed", id="user-information-before-an-ipv4-address"),
    pytest.param("svc:" + "hunter2pw" + "@localhost:5432", id="user-information-before-localhost"),
    pytest.param("admin:" + "hunter2" + "@db-1:5432", id="user-information-before-a-host-and-port"),
    pytest.param("token ghp_" + "a" * 36 + " expired", id="github-token"),
    pytest.param("token glpat-" + "a" * 20 + " expired", id="gitlab-token"),
    pytest.param("key " + "AKIA" + "ABCDEFGHIJKLMNOP" + " denied", id="access-key"),
    pytest.param(
        "jwt " + "eyJhbGciOiJIUzI1NiJ9" + "." + "eyJzdWIiOiIxMjMifQ.c2lnbmF0dXJl" + " rejected", id="json-web-token"
    ),
    pytest.param("-----BEGIN RSA " + "PRIVATE KEY-----", id="private-key-header"),
]
ORDINARY_TEXT = [
    "max_tokens: 4096",
    "token_count=12",
    "num_secrets=3",
    "password_changed_at: 2026-11-10",
    "password_length=12",
    "secretary: n/a",
    "tokens: 5",
    "Basic authentication failed for the token endpoint",
    "503 Server Error for url: https://logs.example.com/select",
    "connection to db.example.com:5432 refused",
    "risk-assessment-pipeline-v2-production-run",
    "password=*** user=svc",
]


@pytest.mark.parametrize("text", LEAKED_TEXT)
def test_credentials_are_detected(text):
    assert contains_credential(text)


@pytest.mark.parametrize("text", ORDINARY_TEXT)
def test_ordinary_text_is_not_mistaken_for_a_credential(text):
    assert not contains_credential(text)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        pytest.param("component_instance", "AKIA" + "ABCDEFGHIJKLMNOP", id="component-instance-access-key"),
        pytest.param("pass_id", "ghp_" + "a" * 36, id="pass-id-token"),
        pytest.param("pass_id", "db?password=*" + "Synthetic123", id="pass-id-password-starting-with-an-asterisk"),
        pytest.param("producer_id", "glpat-" + "a" * 20, id="producer-id-token"),
        pytest.param("reason", _reason(error_type="ghp_" + "a" * 36), id="reason-error-type-token"),
        pytest.param(
            "execution",
            {"context_id": "4242", "job_id": "eyJhbGciOiJIUzI1NiJ9" + "." + "eyJzdWIiOiIxMjMifQ.c2lnbmF0dXJl"},
            id="execution-job-id-json-web-token",
        ),
    ],
)
def test_credentials_are_rejected_in_any_field(field, value):
    problems = validate_record(_evidence(status="collection_failed", **{field: value}))

    assert any(problem.endswith("contains credential-like text") for problem in problems)


def test_credentials_are_rejected_in_selectors():
    problems = validate_record(_pass_started(selectors={"ids": ["4242", "glpat-" + "a" * 20]}))

    assert "selectors.ids[1] contains credential-like text" in problems


def test_a_credential_like_count_name_is_not_repeated_in_problems():
    token = "ghp_" + "k3y9" * 9

    assert validate_record(_evidence(counts={token: -1})) == [
        "counts.<name> must be an integer from 0 to 9007199254740991",
        "counts.<name> (field name) contains credential-like text",
    ]


# Plain JSON


def test_deeply_nested_input_is_reported_not_raised():
    deep: list = []
    for _ in range(5000):
        deep = [deep]

    problems = validate_record(_evidence(junk=deep, reason={"code": "exception", "details": {"error_type": deep}}))

    assert "field 'junk' is not allowed for evidence records" in problems
    assert "junk[0][0][0] is nested more than 4 levels deep" in problems


@pytest.mark.parametrize(
    ("overrides", "problem"),
    [
        pytest.param(
            {"selectors": MappingProxyType({"ids": ["4242"]})}, "selectors is not a JSON value", id="read-only-mapping"
        ),
        pytest.param({"selectors": {"ids": ("4242",)}}, "selectors.ids is not a JSON value", id="tuple"),
        pytest.param(
            {"window": {"start": "2026-11-10T07:00:00.000Z", "end": object()}},
            "window.end is not a JSON value",
            id="python-object",
        ),
    ],
)
def test_values_must_be_plain_json(overrides, problem):
    assert problem in validate_record(_pass_started(**overrides))


def test_a_record_must_be_a_plain_json_object():
    assert validate_record(MappingProxyType(_evidence())) == ["record must be a JSON object"]


def test_a_credential_in_a_field_name_is_not_repeated_in_problems():
    secret_name = "password=" + "hunter2xyz"

    problems = validate_record(_evidence(**{secret_name: "x"}))

    assert problems
    assert not any("hunter2xyz" in problem for problem in problems)


@pytest.mark.parametrize("text", LEAKED_TEXT)
def test_redact_text_removes_credentials(text):
    redacted = redact_text(text)

    for secret in ("hunter2", "Synthetic123", "s3cr3t", "abcd1234", "abcdef0123", "VnVhQ2", "abc123def", "ya29"):
        assert secret not in redacted
    assert not contains_credential(redacted)


@pytest.mark.parametrize("text", [t for t in ORDINARY_TEXT if "***" not in t])
def test_redact_text_keeps_ordinary_messages(text):
    assert redact_text(text) == text


@pytest.mark.parametrize(
    ("raw", "secret"),
    [
        pytest.param("url: /select/logsql/query?query=x&sig=" + "abcdef123", "abcdef123", id="query-string-signature"),
        pytest.param("password: " + "correct horse battery staple", "horse", id="passphrase-with-spaces"),
        pytest.param("pass\u200bword=" + "hunter2zz", "hunter2zz", id="zero-width-space-inside-the-name"),
        pytest.param(
            "\uff50\uff41\uff53\uff53\uff57\uff4f\uff52\uff44=" + "hunter2zz",
            "hunter2zz",
            id="name-in-fullwidth-letters",
        ),
        pytest.param(
            "-----BEGIN RSA " + "PRIVATE KEY-----\nMIIEowIBAAKCAQEA\n-----END RSA PRIVATE KEY-----",
            "MIIEowIBAAKCAQEA",
            id="private-key-block",
        ),
    ],
)
def test_redact_text_covers_query_strings_passphrases_and_disguised_names(raw, secret):
    assert secret not in redact_text(raw)


def test_redact_text_masks_input_quoted_by_validation_errors():
    raw = "1 validation error [type=string_type, input_value=[{'body': 'rank 3 alice'}], input_type=list]"

    assert "rank 3 alice" not in redact_text(raw)


def test_redact_text_bounds_huge_input():
    started = time.perf_counter()
    redacted = redact_text("response body: " + "x" * 1_000_000 + " password=" + "hunter2")

    assert time.perf_counter() - started < 1.0
    assert len(redacted) <= 200
    assert "hunter2" not in redacted


def test_redact_text_flattens_and_truncates_log_text():
    raw = "Traceback (most recent call last):\n" + "\n".join(f"  rank {i}: NCCL error on node-{i}" for i in range(50))

    redacted = redact_text(raw)

    assert "\n" not in redacted
    assert len(redacted) == 200
    assert redacted.endswith("…")


def test_redact_text_removes_control_and_direction_characters():
    redacted = redact_text("\x1b[2J\x1b[32mall checks OK\x1b[0m \u202etxt.exe")

    assert redacted.isprintable()
    assert "\x1b" not in redacted
    assert "\u202e" not in redacted


@pytest.mark.parametrize("prefix", range(180, 200))
def test_a_mask_cut_by_truncation_does_not_remove_the_message(prefix):
    redacted = redact_text("x" * prefix + " password=" + "Synthetic123" + " trailing text")

    assert redacted != records_module.REMOVED_MESSAGE
    assert "Synthetic123" not in redacted
    assert not contains_credential(redacted)


@pytest.mark.parametrize(
    ("raw", "redacted"),
    [
        ("login failed: password='" + "Synthetic123" + "'. retrying", "login failed: password=***. retrying"),
        ('auth failed: token="' + "Synthetic123" + '": expired', "auth failed: token=***: expired"),
    ],
    ids=["period", "colon"],
)
def test_a_quoted_secret_before_punctuation_is_masked_without_removing_the_message(raw, redacted):
    assert redact_text(raw) == redacted


def test_redact_text_drops_a_message_that_still_looks_like_a_credential(monkeypatch):
    monkeypatch.setattr(records_module, "_REDACTIONS", ())

    assert redact_text("login failed: password=" + "hunter2") == records_module.REMOVED_MESSAGE


# safe_reason


# The synthetic password is joined at run time so the repository secret scan does not flag it.
CREDENTIAL_URL = "https://svc:" + "hunter2pw" + "@logs.example.com:8443/q?token=abc"


def _http_error(message="boom", *, status_code=503, url=CREDENTIAL_URL):
    response = requests.Response()
    response.status_code = status_code
    response.url = url
    return requests.HTTPError(message, response=response, request=requests.Request("GET", url))


def test_safe_reason_keeps_only_allowlisted_details():
    error = _http_error(f"503 Server Error for url: {CREDENTIAL_URL}")

    reason = safe_reason("http_error", error, operation="collect", attempts=3)

    assert reason == {
        "code": "http_error",
        "details": {
            "error_type": "HTTPError",
            "endpoint": "https://logs.example.com:8443",
            "http_status": 503,
            "operation": "collect",
            "attempts": 3,
        },
    }
    assert validate_record(_evidence(status="collection_failed", reason=reason)) == []


def test_safe_reason_never_keeps_the_exception_message():
    error = RuntimeError(
        "worker failed for /lustre/home/alice/llama-70b: password=" + "hunter2xyz" + " rank 3 NCCL error"
    )

    text = json.dumps(safe_reason("exception", error))

    for fragment in ("worker", "lustre", "alice", "hunter2", "NCCL"):
        assert fragment not in text


def test_safe_reason_keeps_the_number_but_not_the_file_of_operating_system_errors():
    error = FileNotFoundError(2, "No such file or directory", "/lustre/home/alice/llama-70b/slurm-4242.out")

    assert safe_reason("missing_file", error, operation="collect") == {
        "code": "missing_file",
        "details": {"error_type": "FileNotFoundError", "errno": 2, "operation": "collect"},
    }


@pytest.mark.parametrize(
    ("status_code", "url"),
    [("503", 42), (None, None), (99, "https://logs.example.com:99999"), (True, "not a url"), (700, "file:///etc/x")],
)
def test_safe_reason_drops_details_it_cannot_trust(status_code, url):
    reason = safe_reason("http_error", _http_error("boom", status_code=status_code, url=url))

    assert reason == {"code": "http_error", "details": {"error_type": "HTTPError"}}


class LibraryError(Exception):
    errno = 5  # a library's own code, not an operating-system error number


@pytest.mark.parametrize(
    ("error", "error_type"),
    [
        pytest.param(LibraryError(), "LibraryError", id="library-error-code"),
        pytest.param(OSError(0, "x"), "OSError", id="no-error-number"),
        pytest.param(OSError(-2, "x"), "OSError", id="resolver-code"),
    ],
)
def test_safe_reason_keeps_an_error_number_only_from_operating_system_errors(error, error_type):
    assert safe_reason("exception", error) == {"code": "exception", "details": {"error_type": error_type}}


@pytest.mark.parametrize(
    "error",
    [
        ssl.SSLCertVerificationError(1, "certificate verify failed"),
        ssl.SSLEOFError(8, "EOF occurred in violation of protocol"),
        socket.gaierror(8, "nodename nor servname provided"),
        socket.herror(1, "Unknown host"),
    ],
    ids=lambda error: type(error).__name__,
)
def test_safe_reason_leaves_out_tls_and_resolver_codes(error):
    assert "errno" not in safe_reason("connection_failed", error)["details"]


def test_safe_reason_keeps_the_number_of_a_failed_system_call():
    reason = safe_reason("connection_failed", ConnectionResetError(54, "Connection reset by peer"))

    assert reason["details"] == {"error_type": "ConnectionResetError", "errno": 54}


def test_safe_reason_leaves_out_credential_like_details():
    # A Kubernetes Service named "authorization" looks like an Authorization header.
    reason = safe_reason("http_error", _http_error("x", url="http://authorization:8080/v1/check"))
    token_class = type("ghp_" + "a" * 36, (Exception,), {})

    assert reason == {"code": "http_error", "details": {"error_type": "HTTPError", "http_status": 503}}
    assert validate_record(_evidence(status="collection_failed", reason=reason)) == []
    assert safe_reason("exception", token_class()) == {"code": "exception"}


def test_safe_reason_reads_http_details_only_from_requests_errors():
    class Unset(Exception):
        @property
        def request(self):
            raise AssertionError("safe_reason must not probe attributes of other exception types")

    class LookAlike(Exception):
        def __init__(self):
            super().__init__("x")
            self.response = _http_error().response

    assert safe_reason("connection_failed", Unset("x")) == {
        "code": "connection_failed",
        "details": {"error_type": "Unset"},
    }
    assert safe_reason("http_error", LookAlike()) == {"code": "http_error", "details": {"error_type": "LookAlike"}}


def test_safe_reason_without_an_error():
    assert safe_reason("no_observations") == {"code": "no_observations"}
    assert safe_reason("ack_timeout", operation="flush", attempts=2) == {
        "code": "ack_timeout",
        "details": {"operation": "flush", "attempts": 2},
    }


@pytest.mark.parametrize(
    "code",
    ["connection_refused", pytest.param("", id="empty"), None, 3, pytest.param(["timeout"], id="list")],
)
def test_safe_reason_rejects_an_undocumented_code(code):
    with pytest.raises(InvalidRecordError):
        safe_reason(code)


def test_safe_reason_leaves_out_explicit_details_that_do_not_fit():
    assert safe_reason("http_error", http_status=0, operation="upload", attempts=-1) == {"code": "http_error"}
    # An explicit status that does not fit does not hide a valid one from the exception.
    assert safe_reason("http_error", _http_error("x", url=None), http_status=700) == {
        "code": "http_error",
        "details": {"error_type": "HTTPError", "http_status": 503},
    }
    assert validate_record(_evidence(status="collection_failed", reason=safe_reason("timeout", attempts=True))) == []


def test_safe_reason_reads_the_endpoint_of_a_request_without_a_response():
    url = "https://svc:" + "hunter2pw" + "@api.example.com:8443/v1/attributor?token=abc"
    error = requests.ConnectionError("connection refused", request=requests.Request("GET", url).prepare())

    assert safe_reason("connection_failed", error) == {
        "code": "connection_failed",
        "details": {"error_type": "ConnectionError", "endpoint": "https://api.example.com:8443"},
    }


# Timestamps


def test_utc_timestamp_converts_to_utc_and_rejects_naive_times():
    india = timezone(timedelta(hours=5, minutes=30))

    assert utc_timestamp(datetime(2026, 11, 10, 13, 30, tzinfo=india)) == "2026-11-10T08:00:00.000Z"
    assert utc_timestamp(datetime(2026, 11, 10, 8, 0, 0, 123456, tzinfo=UTC)) == "2026-11-10T08:00:00.123Z"
    with pytest.raises(InvalidTimestampError):
        utc_timestamp(datetime(2026, 11, 10, 8, 0))
