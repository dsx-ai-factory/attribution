# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import copy
import json
import pickle
import re
import socket
import ssl
import subprocess
import sys
import time
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta, timezone, tzinfo
from pathlib import Path
from types import MappingProxyType

import pytest
import requests
from nvidia_attribution_client.exceptions import ServiceException

from attribution_blueprint.operations import (
    REASON_CODES,
    STATUSES_BY_KIND,
    Component,
    InvalidRecordError,
    InvalidTimestampError,
    Kind,
    Operation,
    ReasonCode,
    SignalSource,
    Stage,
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


def _probe(**overrides) -> dict:
    record = _pass_started(kind="probe", status="ok", source="probe")
    for key in ("pass_id", "seq"):
        record.pop(key)
    record.update(overrides)
    return record


def _reason(code: str = "exception", **details) -> dict:
    return {"code": code, "details": details} if details else {"code": code}


# Problems that several tests expect.
UNKNOWN_KIND_PROBLEM = (
    "kind must be one of ['context_finished', 'context_started', 'delivery', 'evidence', 'heartbeat', 'pass_finished', "
    "'pass_started', 'probe']"
)
EVIDENCE_STATUS_PROBLEM = (
    "status must be one of ['collection_failed', 'empty', 'not_sent', 'ok', 'partial', 'rejected', 'truncated', "
    "'unavailable'] for evidence records"
)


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
    covered = {(record["kind"], record["status"]) for _name, record in _examples()}

    assert covered == {(kind, status) for kind, statuses in STATUSES_BY_KIND.items() for status in statuses}


def test_examples_include_a_delivery_for_one_attempt_a_pass_summary_and_a_monitoring_read_back():
    # Each example delivery as its source and whether it names an attempt.
    deliveries = {
        (record["source"], "execution" in record) for _name, record in _examples() if record["kind"] == "delivery"
    }

    assert deliveries == {("report", True), ("report", False), ("probe", True)}


def test_example_passes_leave_room_for_the_records_of_their_attempts():
    # A pass_started record has seq 0, and each attempt that the pass finished sent a context_started and a
    # context_finished record after it, so the pass's pass_finished record comes after all of them.
    passes = [
        (name, record) for name, record in _examples() if record["kind"] == "pass_finished" and "counts" in record
    ]

    assert passes
    assert [name for name, record in passes if record["seq"] <= 2 * record["counts"]["finished"]] == []


def test_example_heartbeats_leave_room_for_the_records_of_their_attempts():
    # A pass_started record has seq 0, each finished attempt sent a context_started and a context_finished record,
    # and the attempt that a heartbeat names sent its context_started record, all before the heartbeat.
    heartbeats = [
        (name, record) for name, record in _examples() if record["kind"] == "heartbeat" and "counts" in record
    ]

    assert heartbeats
    assert [name for name, record in heartbeats if record["seq"] <= 2 * record["counts"]["finished"] + 1] == []


def _page_examples() -> list[str]:
    """The JSON examples of the reference page, in order."""
    return re.findall(r"```json\n(.*?)```", REFERENCE.read_text(), flags=re.S)


def test_the_reference_page_has_a_json_example():
    # Without one, the parametrized test below would have no cases and be skipped rather than fail.
    assert _page_examples() != []


@pytest.mark.parametrize(
    "block", [pytest.param(block, id=f"example-{number}") for number, block in enumerate(_page_examples(), start=1)]
)
def test_reference_page_examples_are_valid(block):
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


def _documented_values(heading: str, field: str | None) -> list[str]:
    """The values that the reference page documents under ``heading``, in order.

    Without ``field``, they are the names in the first column of the section's table. With it, they are the names in
    backticks in the first sentence of that field's row.
    """
    section = REFERENCE.read_text().split(heading, 1)[1].split("\n#", 1)[0]
    if field is None:
        return re.findall(r"^\| `(\w+)` \|", section, flags=re.M)
    meaning = re.search(rf"^\| `{field}` \| (.*) \|$", section, flags=re.M).group(1)
    return re.findall(r"`(\w+)`", meaning.split(". ", 1)[0])


@pytest.mark.parametrize(
    ("enum", "heading", "field"),
    [
        pytest.param(ReasonCode, "### Reason codes", None, id="reason-codes"),
        pytest.param(Operation, "### Reason details", "operation", id="operations"),
        pytest.param(Component, "## Record fields", "component", id="components"),
        pytest.param(Kind, "## Record kinds", None, id="kinds"),
        pytest.param(SignalSource, "## Record fields", "source", id="signal-sources"),
        pytest.param(Stage, "## Record fields", "stage", id="stages"),
    ],
)
def test_reference_page_documents_exactly_the_values_of_each_enum_in_order(enum, heading, field):
    assert _documented_values(heading, field) == [member.value for member in enum]


# Value sets and their enums. The other value sets are built from their enums, so only these tables can disagree.


@pytest.mark.parametrize(
    "table",
    [
        pytest.param(STATUSES_BY_KIND, id="statuses"),
        pytest.param(records_module.SOURCES_BY_KIND, id="sources"),
        pytest.param(records_module._OPTIONAL_BY_KIND, id="optional-fields"),
        pytest.param(records_module._REQUIRED_BY_KIND, id="required-fields"),
    ],
)
def test_each_table_of_kinds_names_exactly_the_kinds_of_the_kind_type(table):
    assert set(table) == set(Kind)


def test_the_kinds_allow_exactly_the_signal_sources_of_the_signal_source_type():
    allowed = set().union(*records_module.SOURCES_BY_KIND.values())

    assert allowed == set(SignalSource)


def test_a_record_built_from_enum_members_dumps_their_values():
    record = new_record(
        Kind.PASS_FINISHED,
        installation_id="example-slurm",
        component=Component.BLUEPRINT,
        status="failed",
        observed_at="2026-11-10T09:00:00.000Z",
        pass_id="pass-1",
        seq=5,
        stage=Stage.ATTRIBUTE,
        reason=safe_reason(ReasonCode.CONTEXTS_FAILED, operation=Operation.ATTRIBUTE),
    )
    del record["record_id"]  # new for every record

    assert json.dumps(record) == (
        '{"schema_version": "1", "kind": "pass_finished", "installation_id": "example-slurm", "component": "blueprint", '
        '"source": "report", "status": "failed", "observed_at": "2026-11-10T09:00:00.000Z", "pass_id": "pass-1", '
        '"seq": 5, "stage": "attribute", "reason": {"code": "contexts_failed", "details": {"operation": "attribute"}}}'
    )


def test_a_problem_names_an_enum_member_by_its_value():
    with pytest.raises(InvalidRecordError) as raised:
        new_record(
            Kind.EVIDENCE,
            installation_id="example-slurm",
            component=Component.BLUEPRINT,
            status="ok",
            source=SignalSource.PROBE,
            pass_id="p",
            seq=1,
            connector="log.applog",
            counts={"observations": 1},
        )

    assert raised.value.problems == ["source must be one of ['report'] for evidence records"]


# A str subclass may define its own equality. Validation compares a record's values only with plain strings, so it
# gives such a value the result of that equality against the documented values, as before the value sets were enums.


class OwnEquality(str):
    """A value that equals only itself, so it is no documented value, whatever its text."""

    __hash__ = str.__hash__

    def __eq__(self, other):
        return self is other

    def __ne__(self, other):
        return self is not other


class PlainEquality(str):
    """A value that equals a plain str with the same text, but not an enum member."""

    __hash__ = str.__hash__

    def __eq__(self, other):
        return type(other) is str and str.__eq__(self, other)

    def __ne__(self, other):
        return not self == other


class CaseInsensitive(str):
    """A value that equals a str with the same text in any case."""

    def __hash__(self):
        return hash(self.lower())

    def __eq__(self, other):
        return isinstance(other, str) and self.lower() == other.lower()

    def __ne__(self, other):
        return not self == other


@pytest.mark.parametrize(
    ("record", "problems"),
    [
        pytest.param(_evidence(kind=OwnEquality("evidence")), [UNKNOWN_KIND_PROBLEM], id="kind"),
        pytest.param(
            _evidence(component=OwnEquality("blueprint")),
            ["component must be one of ['attribution_service', 'blueprint', 'kubernetes_daemon']"],
            id="component",
        ),
        pytest.param(
            _evidence(source=OwnEquality("report")),
            ["source must be one of ['report'] for evidence records"],
            id="source",
        ),
        pytest.param(
            _pass_started(kind="pass_finished", status="succeeded", stage=OwnEquality("collect")),
            ["stage must be one of ['attribute', 'collect', 'discover', 'output']"],
            id="stage",
        ),
        pytest.param(
            _pass_started(kind="pass_finished", status="succeeded", stage_ms={OwnEquality("collect"): 5}),
            ["stage_ms has an invalid name 'collect'"],
            id="stage-ms-name",
        ),
        pytest.param(
            _evidence(status="collection_failed", reason=_reason(OwnEquality("timeout"))),
            ["reason.code must be one of the documented reason codes"],
            id="reason-code",
        ),
        pytest.param(
            _evidence(status="collection_failed", reason=_reason(operation=OwnEquality("collect"))),
            [
                "reason.details.operation must be one of ['attribute', 'close', 'collect', 'discover', 'flush', "
                "'ingest', 'probe', 'read_back', 'report', 'write']"
            ],
            id="operation",
        ),
    ],
)
def test_a_value_that_equals_only_itself_is_not_a_documented_value(record, problems):
    assert validate_record(record) == problems


def test_a_delivery_whose_kind_equals_only_a_plain_string_still_belongs_to_a_pass():
    delivery = _delivery(kind=PlainEquality("delivery"))
    del delivery["pass_id"], delivery["seq"]

    assert validate_record(delivery) == [
        "field 'pass_id' is required for delivery records",
        "field 'seq' is required for delivery records",
    ]


def test_a_read_back_whose_source_equals_only_a_plain_string_still_names_its_attempt():
    read_back = _delivery(source=PlainEquality("probe"))
    del read_back["execution"]

    assert validate_record(read_back) == ["field 'execution' is required for delivery records"]


def test_a_kind_that_equals_evidence_in_any_case_is_checked_as_a_pass_summary():
    summary = _evidence(kind=CaseInsensitive("EVIDENCE"))
    del summary["execution"]

    assert validate_record(summary) == ["field 'counts' is required for EVIDENCE records"]


def test_safe_reason_rejects_a_code_that_equals_only_itself():
    with pytest.raises(InvalidRecordError) as raised:
        safe_reason(OwnEquality("timeout"))

    assert raised.value.problems == ["reason.code must be one of the documented reason codes"]


def test_safe_reason_leaves_out_an_operation_that_equals_only_itself():
    assert safe_reason("timeout", operation=OwnEquality("collect")) == {"code": "timeout"}


# Building records


def test_new_record_fills_the_envelope():
    def build():
        return new_record(
            "pass_started", installation_id="example-slurm", component="blueprint", status="started", pass_id="p", seq=0
        )

    first, second = build(), build()

    assert first["schema_version"] == "1"
    assert "path" not in first  # no default label, so an unlabeled run is never reported as production
    assert first["source"] == "report"
    assert len(first["record_id"]) == 32
    assert first["record_id"] != second["record_id"]
    assert parse_timestamp(first["observed_at"]).tzinfo is not None


@pytest.mark.parametrize(
    ("fields", "problems"),
    [
        pytest.param({"record_id": "r1"}, ["field 'record_id' is set by new_record"], id="record-id"),
        pytest.param({"schema_version": "1"}, ["field 'schema_version' is set by new_record"], id="schema-version"),
        pytest.param(
            {"record_id": "r1", "schema_version": "1"},
            ["field 'schema_version' is set by new_record", "field 'record_id' is set by new_record"],
            id="both",
        ),
    ],
)
def test_new_record_rejects_a_record_id_or_schema_version_from_its_caller(fields, problems):
    # A record_id from the caller would replace the generated one, so two records could share an ID.
    with pytest.raises(InvalidRecordError) as raised:
        new_record(
            "pass_started",
            installation_id="example-slurm",
            component="blueprint",
            status="started",
            pass_id="p",
            seq=0,
            **fields,
        )

    assert raised.value.problems == problems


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


def test_a_record_without_a_path_label_is_valid():
    unlabeled = _evidence()
    unlabeled.pop("path")

    assert validate_record(unlabeled) == []


@pytest.mark.parametrize("path", ["production", "test-2"])
def test_a_path_label_in_the_label_format_is_accepted(path):
    assert validate_record(_evidence(path=path)) == []


@pytest.mark.parametrize("path", [pytest.param("-", id="hyphen-only"), pytest.param("", id="empty")])
def test_a_path_label_outside_the_label_format_is_rejected(path):
    assert validate_record(_evidence(path=path)) == ["path must match [A-Za-z0-9][A-Za-z0-9._-]{0,63}"]


def test_new_record_rejects_an_evidence_record_without_its_connector_or_counts():
    with pytest.raises(InvalidRecordError) as raised:
        new_record("evidence", installation_id="example-slurm", component="blueprint", status="ok", pass_id="p", seq=1)

    assert raised.value.problems == [
        "field 'connector' is required for evidence records",
        "field 'counts' is required for evidence records",
    ]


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


def test_new_record_keeps_a_copy_of_the_dicts_it_is_given():
    counts = {"discovered": 1, "finished": 0}
    execution = {"context_id": "4242"}

    record = new_record(
        "heartbeat",
        installation_id="example-slurm",
        component="blueprint",
        status="running",
        pass_id="p",
        seq=3,
        counts=counts,
        execution=execution,
    )
    counts["finished"] = 99
    execution["user_name"] = "alice"

    assert record["counts"] == {"discovered": 1, "finished": 0}
    assert record["execution"] == {"context_id": "4242"}


def test_a_resent_record_keeps_its_record_id_and_stays_valid_and_unchanged():
    # A producer resends a record as it was built, so that consumers can drop the copy by its record_id.
    record = new_record(
        "pass_finished",
        installation_id="example-slurm",
        component="blueprint",
        status="failed",
        path="production",
        observed_at="2026-11-10T09:00:00.000Z",
        config="hourly",
        pass_id="pass-1",
        seq=5,
        window={"start": "2026-11-10T08:00:00.000Z", "end": "2026-11-10T09:00:00.000Z"},
        counts={"discovered": 2, "attempted": 2, "succeeded": 0, "failed": 2, "finished": 2},
        stage_ms={"discover": 10, "collect": 200},
        duration_ms=1500,
        reason={"code": "contexts_failed"},
    )
    sent = json.loads(json.dumps(record))
    resent = json.loads(json.dumps(sent))
    before_validation = copy.deepcopy(resent)

    assert (validate_record(sent), validate_record(resent)) == ([], [])
    assert resent == before_validation
    assert resent == record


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


@pytest.mark.parametrize(
    ("overrides", "problems"),
    [
        pytest.param({}, ["field 'counts' is required for delivery records"], id="without-counts"),
        pytest.param({"counts": {"acknowledged": 117}}, [], id="with-counts"),
    ],
)
def test_a_pass_summary_needs_counts(overrides, problems):
    summary = _delivery(**overrides)
    summary.pop("execution")

    assert validate_record(summary) == problems


def test_a_reported_delivery_without_its_pass_is_rejected():
    reported = _delivery()
    for key in ("pass_id", "seq"):
        reported.pop(key)

    assert validate_record(reported) == [
        "field 'pass_id' is required for delivery records",
        "field 'seq' is required for delivery records",
    ]


def test_a_monitoring_read_back_without_an_attempt_is_rejected():
    read_back = _delivery(source="probe", status="verified", counts={"checked": 1})
    for key in ("pass_id", "seq", "execution"):
        read_back.pop(key)

    assert validate_record(read_back) == ["field 'execution' is required for delivery records"]


@pytest.mark.parametrize(
    ("record", "problems"),
    [
        pytest.param(
            _evidence(source="probe"), ["source must be one of ['report'] for evidence records"], id="evidence-probe"
        ),
        pytest.param(
            _probe(source="report"), ["source must be one of ['probe', 'scrape'] for probe records"], id="probe-report"
        ),
    ],
)
def test_a_source_that_the_kind_does_not_allow_is_rejected(record, problems):
    assert validate_record(record) == problems


def test_a_status_of_another_kind_is_rejected():
    assert validate_record(_evidence(status="verified")) == [EVIDENCE_STATUS_PROBLEM]


@pytest.mark.parametrize(
    ("field", "problems"),
    [
        pytest.param("kind", [UNKNOWN_KIND_PROBLEM], id="kind"),
        pytest.param("status", [EVIDENCE_STATUS_PROBLEM], id="status"),
        pytest.param(
            "component",
            ["component must be one of ['attribution_service', 'blueprint', 'kubernetes_daemon']"],
            id="component",
        ),
        pytest.param("source", ["source must be one of ['report'] for evidence records"], id="source"),
        pytest.param(
            "stage",
            [
                "field 'stage' is not allowed for evidence records",
                "stage must be one of ['attribute', 'collect', 'discover', 'output']",
            ],
            id="stage",
        ),
        pytest.param("evidence_source", ["evidence_source must match [a-z][a-z0-9_]{0,63}"], id="evidence-source"),
    ],
)
@pytest.mark.parametrize(
    "value",
    [
        pytest.param(["evidence"], id="list"),
        pytest.param({"a": 1}, id="object"),
        pytest.param(None, id="null"),
        pytest.param(3, id="number"),
    ],
)
def test_a_choice_that_is_not_a_string_is_rejected_with_its_problem(field, problems, value):
    assert validate_record(json.loads(json.dumps(_evidence(**{field: value})))) == problems


def test_a_record_that_is_not_an_object_is_rejected():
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
    assert validate_record(_evidence(kind="pass_paused")) == [UNKNOWN_KIND_PROBLEM]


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
def test_timestamps_outside_the_millisecond_utc_form_are_rejected(value):
    assert validate_record(_evidence(observed_at=value)) == ["observed_at must be a YYYY-MM-DDTHH:MM:SS.mmmZ timestamp"]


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


def test_a_window_that_starts_after_it_ends_is_rejected():
    later = {"start": "2026-11-10T09:00:00.000Z", "end": "2026-11-10T08:00:00.000Z"}

    assert validate_record(_pass_started(window=later)) == ["window.start must not be after window.end"]


def test_a_window_that_starts_and_ends_at_the_same_time_is_valid():
    instant = {"start": "2026-11-10T08:00:00.000Z", "end": "2026-11-10T08:00:00.000Z"}

    assert validate_record(_pass_started(window=instant)) == []


@pytest.mark.parametrize(
    "counts",
    [
        pytest.param({"observations": 2**53 - 1}, id="largest-integer"),
        pytest.param({f"count_{i}": 1 for i in range(32)}, id="32-entries"),
    ],
)
def test_counts_within_the_limits_are_accepted(counts):
    assert validate_record(_evidence(counts=counts)) == []


@pytest.mark.parametrize(
    ("counts", "problems"),
    [
        pytest.param(
            {"observations": 2**53},
            ["counts.observations must be an integer from 0 to 9007199254740991"],
            id="integer-too-large",
        ),
        pytest.param(
            {"observations": -1}, ["counts.observations must be an integer from 0 to 9007199254740991"], id="negative"
        ),
        pytest.param(
            {"observations": True}, ["counts.observations must be an integer from 0 to 9007199254740991"], id="boolean"
        ),
        pytest.param(
            {"observations": 1.5}, ["counts.observations must be an integer from 0 to 9007199254740991"], id="fraction"
        ),
        pytest.param({"Observations": 1}, ["counts has an invalid name 'Observations'"], id="name-not-snake-case"),
        pytest.param(
            {f"count_{i}": 1 for i in range(33)}, ["counts must be an object with at most 32 entries"], id="33-entries"
        ),
    ],
)
def test_counts_outside_the_limits_are_rejected(counts, problems):
    assert validate_record(_evidence(counts=counts)) == problems


@pytest.mark.parametrize(
    ("stage_ms", "problem"),
    [
        pytest.param({"upload": 5}, "stage_ms has an invalid name 'upload'", id="not-a-stage"),
        pytest.param({"Discover": 5}, "stage_ms has an invalid name 'Discover'", id="stage-in-capitals"),
    ],
)
def test_stage_ms_for_a_name_that_is_not_a_stage_is_rejected(stage_ms, problem):
    finished = _pass_started(kind="pass_finished", status="succeeded", stage_ms=stage_ms)

    assert validate_record(finished) == [problem]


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
        _evidence(execution={"context_id": "4242", "job_id": "j" * 512}),
    ],
    ids=["kubernetes-job-id", "selected-kubernetes-job-id", "max-string"],
)
def test_identifiers_up_to_the_record_string_limit_are_accepted(record):
    assert validate_record(record) == []


@pytest.mark.parametrize(
    ("record", "problems"),
    [
        (
            _evidence(execution={"context_id": "4242", "job_id": "j" * 513}),
            [
                "execution.job_id must be printable ASCII without spaces, at most 512 characters",
                "execution.job_id is longer than 512 characters",
            ],
        ),
        (
            _pass_started(selectors={"nodelist": "j" * 513}),
            [
                "selectors.nodelist must be printable ASCII without spaces, at most 512 characters",
                "selectors.nodelist is longer than 512 characters",
            ],
        ),
    ],
    ids=["execution", "nodelist"],
)
def test_an_identifier_longer_than_the_record_string_limit_is_rejected(record, problems):
    assert validate_record(record) == problems


# Reasons


@pytest.mark.parametrize("code", sorted(REASON_CODES))
def test_every_documented_reason_code_is_accepted(code):
    assert validate_record(_evidence(status="collection_failed", reason=_reason(code))) == []


@pytest.mark.parametrize("code", ["connection_refused", "Exception", pytest.param("", id="empty"), None, 3])
def test_undocumented_reason_codes_are_rejected(code):
    problems = validate_record(_evidence(status="collection_failed", reason={"code": code}))

    assert "reason.code must be one of the documented reason codes" in problems


# Free-text fields, which neither a reason nor its details may have.
FREE_TEXT_FIELDS = ["message", "text", "traceback", "url", "path"]


@pytest.mark.parametrize("field", FREE_TEXT_FIELDS)
def test_a_free_text_field_in_a_reason_is_rejected(field):
    reason = {"code": "exception", field: "boom"}

    assert validate_record(_evidence(status="collection_failed", reason=reason)) == [f"reason.{field!r} is not allowed"]


@pytest.mark.parametrize("field", FREE_TEXT_FIELDS)
def test_a_free_text_field_in_the_details_of_a_reason_is_rejected(field):
    reason = _reason(**{field: "boom"})

    assert validate_record(_evidence(status="collection_failed", reason=reason)) == [
        f"reason.details.{field!r} is not allowed"
    ]


@pytest.mark.parametrize(
    ("detail", "value"),
    [
        ("error_type", "HTTPError"),
        ("error_type", "requests.exceptions.HTTPError"),
        ("http_status", 100),
        ("http_status", 599),
        ("errno", 2),
        ("errno", 65535),
        ("operation", "collect"),
        ("endpoint", "https://logs.example.com"),
        ("endpoint", "http://127.0.0.1:8000"),
        ("attempts", 0),
        ("attempts", 3),
    ],
)
def test_reason_details_in_their_format_are_accepted(detail, value):
    assert validate_record(_evidence(status="collection_failed", reason=_reason(**{detail: value}))) == []


ERROR_TYPE_PROBLEM = "reason.details.error_type must be an exception class name"
HTTP_STATUS_PROBLEM = "reason.details.http_status must be an integer from 100 to 599"
ERRNO_PROBLEM = "reason.details.errno must be an integer from 1 to 65535"
ENDPOINT_PROBLEM = "reason.details.endpoint must be scheme://host[:port]"
ATTEMPTS_PROBLEM = "reason.details.attempts must be an integer from 0 to 9007199254740991"


@pytest.mark.parametrize(
    ("detail", "value", "problems"),
    [
        pytest.param("error_type", "not a class name", [ERROR_TYPE_PROBLEM], id="error-type-with-spaces"),
        pytest.param("error_type", 3, [ERROR_TYPE_PROBLEM], id="error-type-as-a-number"),
        pytest.param("http_status", 99, [HTTP_STATUS_PROBLEM], id="http-status-99"),
        pytest.param("http_status", 600, [HTTP_STATUS_PROBLEM], id="http-status-600"),
        pytest.param("http_status", True, [HTTP_STATUS_PROBLEM], id="http-status-as-a-boolean"),
        pytest.param("errno", 0, [ERRNO_PROBLEM], id="errno-0"),
        pytest.param("errno", 65536, [ERRNO_PROBLEM], id="errno-65536"),
        pytest.param(
            "operation",
            "upload",
            [
                "reason.details.operation must be one of ['attribute', 'close', 'collect', 'discover', 'flush', "
                "'ingest', 'probe', 'read_back', 'report', 'write']"
            ],
            id="undocumented-operation",
        ),
        pytest.param("endpoint", "https://logs.example.com/select", [ENDPOINT_PROBLEM], id="endpoint-with-a-path"),
        pytest.param("endpoint", "https://logs.example.com?x=1", [ENDPOINT_PROBLEM], id="endpoint-with-a-query"),
        pytest.param(
            "endpoint",
            "https://svc@logs.example.com",
            [ENDPOINT_PROBLEM, "reason.details.endpoint contains credential-like text"],
            id="endpoint-with-user-information",
        ),
        pytest.param("endpoint", "logs.example.com:443", [ENDPOINT_PROBLEM], id="endpoint-without-a-scheme"),
        pytest.param("attempts", -1, [ATTEMPTS_PROBLEM], id="negative-attempts"),
        pytest.param("attempts", 1.5, [ATTEMPTS_PROBLEM], id="fractional-attempts"),
    ],
)
def test_reason_details_outside_their_format_are_rejected(detail, value, problems):
    assert validate_record(_evidence(status="collection_failed", reason=_reason(**{detail: value}))) == problems


@pytest.mark.parametrize(
    ("reason", "problems"),
    [
        pytest.param(None, ["reason must be an object"], id="null"),
        pytest.param("timeout", ["reason must be an object"], id="bare-code"),
        pytest.param(["timeout"], ["reason must be an object"], id="list"),
        pytest.param({"code": "timeout", "details": "slow"}, ["reason.details must be an object"], id="text-details"),
    ],
)
def test_a_malformed_reason_is_rejected_with_its_problem(reason, problems):
    assert validate_record(_evidence(status="collection_failed", reason=reason)) == problems


# Producer, scope and selection


@pytest.mark.parametrize("producer_id", ["7d1e0c52b4a94f3e9a1b2c3d4e5f6a7b", "blueprint/host-1/4242"])
def test_a_producer_id_that_is_an_identifier_is_accepted(producer_id):
    assert validate_record(_evidence(producer_id=producer_id)) == []


def test_a_producer_id_with_a_space_is_rejected():
    assert validate_record(_evidence(producer_id="a b")) == ["producer_id must match [!-~]{1,512}"]


@pytest.mark.parametrize("name", ["America/Los_Angeles", "UTC", "Etc/GMT+5", "America/Argentina/Buenos_Aires"])
def test_is_timezone_accepts_a_zone_in_the_time_zone_database(name):
    assert is_timezone(name) is True


@pytest.mark.parametrize(
    "name",
    [
        # Well formed, but not a zone in the database: unknown, a directory, the wrong case.
        "Mars/Olympus_Mons",
        "America",
        "america/los_angeles",
        pytest.param("A" * 64, id="64-characters"),
        # Not well formed.
        "America/Los Angeles",
        "../etc/passwd",
        "/etc/localtime",
        pytest.param("", id="empty"),
        pytest.param("A" * 65, id="65-characters"),
        3,
        None,
        pytest.param(["UTC"], id="name-in-a-list"),
    ],
)
def test_is_timezone_rejects_a_name_that_is_not_a_zone_in_the_time_zone_database(name):
    assert is_timezone(name) is False


# Records need only a well-formed name, so a producer with newer time zone data is never rejected.
@pytest.mark.parametrize(
    "name",
    [
        "America/Los_Angeles",
        "UTC",
        "Etc/GMT+5",
        "America/Argentina/Buenos_Aires",
        "Mars/Olympus_Mons",
        "America",
        "america/los_angeles",
        pytest.param("A" * 64, id="64-characters"),
    ],
)
def test_a_record_accepts_a_well_formed_time_zone_name_that_the_database_may_not_know(name):
    assert validate_record(_pass_started(timezone=name)) == []


@pytest.mark.parametrize(
    "name",
    [
        "America/Los Angeles",
        "../etc/passwd",
        "/etc/localtime",
        pytest.param("", id="empty"),
        pytest.param("A" * 65, id="65-characters"),
        3,
        None,
        pytest.param(["UTC"], id="name-in-a-list"),
    ],
)
def test_a_record_rejects_a_time_zone_name_that_is_not_well_formed(name):
    assert validate_record(_pass_started(timezone=name)) == [
        "timezone must be an IANA time zone name, such as America/Los_Angeles"
    ]


SCOPE = {"timezone": "UTC", "selectors": {"ids": ["4242"]}}


@pytest.mark.parametrize(
    "record",
    [
        pytest.param(_pass_started(**SCOPE), id="pass-started"),
        pytest.param(_pass_started(kind="pass_finished", status="succeeded", **SCOPE), id="pass-finished"),
    ],
)
def test_scope_fields_are_accepted_on_pass_records(record):
    assert validate_record(record) == []


def test_a_scope_field_on_another_kind_of_record_is_rejected():
    assert validate_record(_evidence(timezone="UTC")) == ["field 'timezone' is not allowed for evidence records"]


@pytest.mark.parametrize(
    "selectors",
    [
        pytest.param({"ids": ["4242", "4250"]}, id="job-ids"),
        pytest.param({"nodelist": "node[001-004]"}, id="nodelist"),
        pytest.param({"ids": ["team-a/train-llm"], "nodelist": "node001"}, id="kubernetes-job-id-and-nodelist"),
        pytest.param({"ids": [str(i) for i in range(100)]}, id="100-ids"),
    ],
)
def test_selectors_in_their_format_are_accepted(selectors):
    assert validate_record(_pass_started(selectors=selectors)) == []


SELECTORS_PROBLEM = "selectors must be an object with ids, nodelist or both"
SELECTED_IDS_PROBLEM = "selectors.ids must be a list of 1 to 100 identifiers"


@pytest.mark.parametrize(
    ("selectors", "problems"),
    [
        pytest.param({}, [SELECTORS_PROBLEM], id="empty"),
        pytest.param({"ids": []}, [SELECTED_IDS_PROBLEM], id="no-ids"),
        pytest.param({"ids": [str(i) for i in range(101)]}, [SELECTED_IDS_PROBLEM], id="101-ids"),
        pytest.param({"ids": "4242"}, [SELECTED_IDS_PROBLEM], id="ids-not-a-list"),
        pytest.param({"ids": ["has space"]}, [SELECTED_IDS_PROBLEM], id="id-with-a-space"),
        pytest.param({"ids": [4242]}, [SELECTED_IDS_PROBLEM], id="id-not-a-string"),
        pytest.param(
            {"nodelist": "node 1"},
            ["selectors.nodelist must be printable ASCII without spaces, at most 512 characters"],
            id="nodelist-with-a-space",
        ),
        pytest.param({"partition": "batch"}, ["selectors.'partition' is not allowed"], id="unknown-selector"),
        pytest.param(["4242"], [SELECTORS_PROBLEM], id="not-an-object"),
    ],
)
def test_selectors_outside_their_format_are_rejected(selectors, problems):
    assert validate_record(_pass_started(selectors=selectors)) == problems


# Credentials


# Synthetic credentials in this file are joined at run time so the repository secret scan does not flag them, and the
# ids of their cases describe them without showing them.
SYNTHETIC_PASSWORD = "Hunter2" + "Zq9"
# The body of a synthetic API key: mixed case with digits, as real keys are.
SYNTHETIC_KEY = "AbCdEf" + "123456" + "GhIjKl" + "789012"
# URL passwords that hold an unencoded /, ? or #, which ends the authority. Masking stops there, so only detection,
# which reads on to the @, finds the rest of the password.
PASSWORDS_PAST_THE_AUTHORITY = [
    pytest.param(
        "GET https://svc:ab/" + SYNTHETIC_PASSWORD + "@logs.example.com/api failed", id="url-password-with-a-slash"
    ),
    pytest.param(
        "GET https://svc:ab?" + SYNTHETIC_PASSWORD + "@logs.example.com/api failed",
        id="url-password-with-a-question-mark",
    ),
    pytest.param(
        "GET https://svc:ab#" + SYNTHETIC_PASSWORD + "@logs.example.com/api failed", id="url-password-with-a-hash"
    ),
    pytest.param(
        "postgres://svc:p/" + SYNTHETIC_PASSWORD + "@db.example.com:5432/x", id="database-url-password-with-a-slash"
    ),
]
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
    pytest.param(
        "connect 1admin:" + SYNTHETIC_PASSWORD + "@10.0.0.5 failed", id="user-information-with-a-user-name-from-a-digit"
    ),
    pytest.param(
        "connect _svc:" + SYNTHETIC_PASSWORD + "@db.example.com failed",
        id="user-information-with-a-user-name-from-an-underscore",
    ),
    pytest.param(
        "login .svc:" + SYNTHETIC_PASSWORD + "@db.example.com", id="user-information-with-a-user-name-from-a-dot"
    ),
    pytest.param("token ghp_" + "a" * 36 + " expired", id="github-token"),
    pytest.param("token github_pat_" + "a" * 30 + " expired", id="github-fine-grained-token"),
    pytest.param("token glpat-" + "Ab1" * 7 + " expired", id="gitlab-token"),
    pytest.param("key " + "AKIA" + "ABCDEFGHIJKLMNOP" + " denied", id="access-key"),
    pytest.param("key AIza" + "b" * 35 + " denied", id="google-api-key"),
    pytest.param("token hf_" + "c" * 30 + " expired", id="hugging-face-token"),
    pytest.param("token npm_" + "d" * 36 + " expired", id="npm-token"),
    pytest.param("key nvapi-" + SYNTHETIC_KEY + " denied", id="nvidia-api-key"),
    pytest.param("key sk-" + SYNTHETIC_KEY + " denied", id="sk-api-key"),
    pytest.param("key sk-" + "0123456789abcdef" * 2 + " denied", id="sk-key-of-32-lowercase-hex-digits"),
    pytest.param("key sk-or-v1-" + "0123456789abcdef" * 4 + " denied", id="sk-key-of-64-lowercase-hex-digits"),
    pytest.param("token xoxb-" + "123456789012" + "-" + "AbCdEfGhIjKl" + " expired", id="slack-token"),
    pytest.param("post to https://hooks.slack.com/services/" + "T000/B000/XXXX" + " failed", id="slack-webhook"),
    pytest.param(
        "jwt " + "eyJhbGciOiJIUzI1NiJ9" + "." + "eyJzdWIiOiIxMjMifQ.c2lnbmF0dXJl" + " rejected", id="json-web-token"
    ),
    pytest.param("-----BEGIN RSA " + "PRIVATE KEY-----", id="private-key-header"),
    pytest.param("client-key-data: " + "LS0tLS1CRUdJTi" + "BSU0EgUFJJVkFURSBLRVktLS0tLQ==", id="base64-private-key"),
    pytest.param("retry with Bearer " + "abcdef0123456789" + " failed", id="bearer-token"),
    pytest.param("retry with Basic " + "dXNlcjpwYXNz" + "d29yZA==" + " failed", id="basic-credentials"),
    # Passwords that hold the characters an earlier masking rule stopped at.
    pytest.param(
        "GET https://svc:P@" + SYNTHETIC_PASSWORD + "@logs.example.com/api failed", id="url-password-with-an-at"
    ),
    pytest.param("redis://:ab@" + SYNTHETIC_PASSWORD + "@cache.example.com:6379/0", id="redis-password-with-an-at"),
    *PASSWORDS_PAST_THE_AUTHORITY,
    pytest.param("Driver={ODBC Driver 18};Pwd={ab;" + SYNTHETIC_PASSWORD + "};", id="brace-quoted-password"),
    pytest.param("login failed: password=ab," + SYNTHETIC_PASSWORD, id="unquoted-password-with-a-comma"),
    pytest.param("login failed: password=ab&" + SYNTHETIC_PASSWORD, id="unquoted-password-with-an-ampersand"),
    pytest.param("login failed: password=ab)" + SYNTHETIC_PASSWORD, id="unquoted-password-with-a-parenthesis"),
    pytest.param("login failed: password=ab;" + SYNTHETIC_PASSWORD, id="unquoted-password-with-a-semicolon"),
    pytest.param('config: password=\\"' + SYNTHETIC_PASSWORD + '\\"', id="password-in-escaped-quotes"),
    pytest.param('{\\"user\\":\\"svc\\",\\"password\\":\\"' + SYNTHETIC_PASSWORD + '\\"}', id="escaped-quote-json"),
    pytest.param("admin:p:" + SYNTHETIC_PASSWORD + "@db.example.com", id="user-information-with-a-colon"),
    pytest.param("admin:p@" + SYNTHETIC_PASSWORD + "@db.example.com", id="user-information-with-an-at"),
    # Encoded or command-line forms, and other names for a secret.
    pytest.param("redirect=/login%3Fpassword%3D" + SYNTHETIC_PASSWORD, id="url-encoded-password-pair"),
    pytest.param("next=https%3A%2F%2Fadmin%3A" + SYNTHETIC_PASSWORD + "%40db.example.com", id="url-encoded-url"),
    pytest.param("mysql --user root --password " + SYNTHETIC_PASSWORD + " failed", id="password-flag"),
    pytest.param("kubectl --token " + SYNTHETIC_PASSWORD + " get pods failed", id="token-flag"),
    pytest.param(
        "Command '['curl', '-u', 'admin:" + SYNTHETIC_PASSWORD + "', 'https://x.example.com']' returned 22",
        id="user-flag-in-a-command-list",
    ),
    pytest.param("app -password " + SYNTHETIC_PASSWORD + " failed", id="single-dash-password-flag"),
    pytest.param("curl --user admin:" + SYNTHETIC_PASSWORD + " https://x.example.com", id="long-user-flag"),
    pytest.param("fetch --user=admin:" + SYNTHETIC_PASSWORD + " https://x.example.com", id="user-flag-with-equals"),
    pytest.param("args=-u admin:" + SYNTHETIC_PASSWORD, id="user-flag-after-an-equals-sign"),
    pytest.param("retries=3;-u admin:" + SYNTHETIC_PASSWORD + " failed", id="user-flag-after-a-semicolon"),
    # Each word that ends the name of a secret.
    pytest.param("user=admin pass=" + SYNTHETIC_PASSWORD, id="pass-pair"),
    pytest.param("pass: " + SYNTHETIC_PASSWORD, id="pass-before-a-colon-and-a-space"),
    pytest.param("auth:'" + SYNTHETIC_PASSWORD + "'", id="auth-before-a-colon-and-a-quote"),
    pytest.param("passwd=" + SYNTHETIC_PASSWORD, id="passwd-pair"),
    pytest.param("passphrase: " + SYNTHETIC_PASSWORD, id="passphrase-pair"),
    pytest.param("client_secret=" + SYNTHETIC_PASSWORD, id="secret-pair"),
    pytest.param("SECRET_KEY=" + SYNTHETIC_PASSWORD, id="secret-key-pair"),
    pytest.param("private_key: " + SYNTHETIC_PASSWORD, id="private-key-pair"),
    pytest.param("credentials=" + SYNTHETIC_PASSWORD, id="credentials-pair"),
    pytest.param("session_id=" + SYNTHETIC_PASSWORD, id="session-id-pair"),
    pytest.param("signature=" + SYNTHETIC_PASSWORD, id="signature-pair"),
    pytest.param("sig=" + SYNTHETIC_PASSWORD, id="sig-pair"),
    pytest.param("auth=admin:" + SYNTHETIC_PASSWORD, id="auth-pair"),
    pytest.param(
        "DefaultEndpointsProtocol=https;AccountName=acct;AccountKey=" + SYNTHETIC_PASSWORD + "abc==;",
        id="account-key-pair",
    ),
    # A mask that masking left followed directly by more of the value.
    pytest.param("login failed: password=***," + SYNTHETIC_PASSWORD, id="mask-followed-by-more-of-a-value"),
    pytest.param('login failed: password=***"' + SYNTHETIC_PASSWORD + '\\"', id="mask-followed-by-a-quote"),
    pytest.param("GET https://***@" + SYNTHETIC_PASSWORD + "@logs.example.com/api", id="mask-before-another-at"),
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
    "/scratch/users/alice/runs/llama-70b/slurm-4242.out",
    "node[001-004,010],gpu-[1-8]",
    "2026-11-10T08:00:00.000Z,alice@example.com",
    "kueue:v1:3f2a1b0c-9d8e-4f6a-8b7c-1d2e3f4a5b6c:9f86d081884c7d65",
    "pass_id=pass-20261110T080000Z-7d1e0c52",
    "cache bypass=true",
    "oauth=enabled",
    # pass and auth joined to more text by a colon alone, as in identifiers and image names.
    "ns/pass:1234",
    "kafka:v1:auth:42",
    "pulling registry.example.com/team/auth:v2",
    "python -u train.py",
    # -u that ends a word is not a flag, so the time after it is not read as user:password.
    "job eval-u 2026-11-10T08:00:00.000Z finished",
    "--password-file /run/secrets/db",
    "--max-tokens 4096",
    "GET /files/a%2Fb%20c.txt",
    # A query string without = is not masked.
    "see /docs/faq?print#setup",
    # Kubernetes and cluster names, which are lowercase, that start like a key, and a name with no digit.
    "ml-team/sk-learn-hyperparam-search-v2",
    # 32 hexadecimal digits that do not end the name.
    "ml-team/sk-" + "0123456789abcdef" * 2 + "-retry",
    "sk-research-east-gpu-cluster-a",
    "sk-Research-East-Gpu-Cluster-A",
    "drivers/nvapi-regression-tests-nightly",
    "drivers/nvapi-regression-tests-v2-nightly",
    "nvapi-Regression-Tests-Nightly",
    "infra/glpat-" + "rotation-job-nightly-runner",
    "platform/xoxb-migration-bot-runner",
    # Masks, from redact_text or another tool.
    "password=*** user=svc",
    '{"password": ***, "user": "svc"}',
    '{"password":***,"user":"svc"}',
    '{"password": "********"}',
    "token=********",
    "GET https://***@logs.example.com/api failed",
]


@pytest.mark.parametrize("text", LEAKED_TEXT)
def test_credentials_are_detected(text):
    assert contains_credential(text)


@pytest.mark.parametrize("text", ORDINARY_TEXT)
def test_ordinary_text_is_not_mistaken_for_a_credential(text):
    assert not contains_credential(text)


@pytest.mark.parametrize(
    ("field", "value", "problem"),
    [
        pytest.param(
            "component_instance",
            "AKIA" + "ABCDEFGHIJKLMNOP",
            "component_instance contains credential-like text",
            id="component-instance-access-key",
        ),
        pytest.param("pass_id", "ghp_" + "a" * 36, "pass_id contains credential-like text", id="pass-id-token"),
        pytest.param(
            "pass_id",
            "db?password=*" + "Synthetic123",
            "pass_id contains credential-like text",
            id="pass-id-password-starting-with-an-asterisk",
        ),
        pytest.param(
            "producer_id", "glpat-" + "Ab1" * 7, "producer_id contains credential-like text", id="producer-id-token"
        ),
        pytest.param(
            "reason",
            _reason(error_type="ghp_" + "a" * 36),
            "reason.details.error_type contains credential-like text",
            id="reason-error-type-token",
        ),
        pytest.param(
            "execution",
            {"context_id": "4242", "job_id": "eyJhbGciOiJIUzI1NiJ9" + "." + "eyJzdWIiOiIxMjMifQ.c2lnbmF0dXJl"},
            "execution.job_id contains credential-like text",
            id="execution-job-id-json-web-token",
        ),
        pytest.param(
            "execution",
            {"context_id": "4242", "job_id": "1admin:" + SYNTHETIC_PASSWORD + "@10.0.0.5"},
            "execution.job_id contains credential-like text",
            id="execution-job-id-user-information-with-a-user-name-from-a-digit",
        ),
    ],
)
def test_credentials_are_rejected_in_any_field(field, value, problem):
    assert validate_record(_evidence(status="collection_failed", **{field: value})) == [problem]


def test_credentials_are_rejected_in_selectors():
    problems = validate_record(_pass_started(selectors={"ids": ["4242", "glpat-" + "Ab1" * 7]}))

    assert problems == ["selectors.ids[1] contains credential-like text"]


@pytest.mark.parametrize(
    ("field", "name"),
    [
        ("job_id", "ml-team/sk-learn-hyperparam-search-v2"),
        ("job_id", "team/llama-sk-finetune-experiment-42"),
        ("job_id", "drivers/nvapi-regression-tests-nightly"),
        ("job_id", "infra/glpat-" + "rotation-job-nightly-runner"),
        ("job_id", "platform/xoxb-migration-bot-runner"),
        ("cluster", "sk-research-east-gpu-cluster-a"),
    ],
)
def test_kubernetes_names_that_start_like_a_key_are_valid_identifiers(field, name):
    assert validate_record(_evidence(execution={"context_id": "4242", field: name})) == []


@pytest.mark.parametrize("job_id", ["ns/pass:1234", "kafka:v1:auth:42"])
def test_an_identifier_that_joins_pass_or_auth_to_more_text_by_a_colon_is_valid(job_id):
    assert validate_record(_evidence(execution={"context_id": "4242", "job_id": job_id})) == []


def test_no_field_name_or_fixed_value_of_the_format_is_credential_like():
    # Validation does not scan these words, so each must be safe to quote.
    assert [word for word in records_module._FORMAT_WORDS if contains_credential(word)] == []


def test_a_field_name_in_look_alike_letters_is_not_quoted():
    fullwidth_password = "\uff50\uff41\uff53\uff53\uff57\uff4f\uff52\uff44"

    problems = validate_record(_evidence(**{fullwidth_password + "=" + SYNTHETIC_PASSWORD: "x"}))

    assert problems == ["field <redacted name> is not allowed for evidence records"]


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
def test_values_that_are_not_plain_json_are_rejected(overrides, problem):
    assert problem in validate_record(_pass_started(**overrides))


def test_a_mapping_that_is_not_a_dict_is_rejected_as_a_record():
    assert validate_record(MappingProxyType(_evidence())) == ["record must be a JSON object"]


class UnhashableName(str):
    """A name that cannot be hashed."""

    __hash__ = None


class OwnHash(str):
    """A name that keeps the equality of str but hashes the name its own way."""

    def __hash__(self):
        return 1


class PairMapping(Mapping):
    """A mapping that is not a dict. It keeps its items as pairs, so its names need no hash."""

    def __init__(self, *items):
        self._items = items

    def __getitem__(self, name):
        for key, value in self._items:
            if key == name:
                return value
        raise KeyError(name)

    def __iter__(self):
        return (key for key, _ in self._items)

    def __len__(self):
        return len(self._items)


@pytest.mark.parametrize(
    ("overrides", "problems"),
    [
        pytest.param({"kind": UnhashableName("evidence")}, [UNKNOWN_KIND_PROBLEM], id="kind"),
        pytest.param({"status": UnhashableName("ok")}, [EVIDENCE_STATUS_PROBLEM], id="status"),
        pytest.param(
            {"component": UnhashableName("blueprint")},
            ["component must be one of ['attribution_service', 'blueprint', 'kubernetes_daemon']"],
            id="component",
        ),
        pytest.param(
            {"reason": {"code": UnhashableName("timeout")}},
            ["reason.code must be one of the documented reason codes"],
            id="reason-code",
        ),
        pytest.param(
            {"reason": {"code": "timeout", "details": {"operation": UnhashableName("collect")}}},
            [
                "reason.details.operation must be one of ['attribute', 'close', 'collect', 'discover', 'flush', "
                "'ingest', 'probe', 'read_back', 'report', 'write']"
            ],
            id="operation-detail",
        ),
        pytest.param(
            {"execution": PairMapping((UnhashableName("context_id"), "4242"))},
            ["execution.'context_id' is not allowed", "execution is not a JSON value"],
            id="execution-field-name",
        ),
        pytest.param(
            {"reason": PairMapping((UnhashableName("code"), "timeout"))},
            ["reason.'code' is not allowed", "reason is not a JSON value"],
            id="reason-field-name",
        ),
        pytest.param(
            {"reason": {"code": "timeout", "details": PairMapping((UnhashableName("operation"), "collect"))}},
            ["reason.details.'operation' is not allowed", "reason.details is not a JSON value"],
            id="detail-name",
        ),
    ],
)
def test_a_value_or_name_that_cannot_be_hashed_is_a_problem_rather_than_an_error(overrides, problems):
    assert validate_record(_evidence(**overrides)) == problems


@pytest.mark.parametrize(
    ("overrides", "problems"),
    [
        pytest.param(
            {
                "window": PairMapping(
                    (UnhashableName("start"), "2026-11-10T08:00:00.000Z"), (UnhashableName("end"), "x")
                )
            },
            ["window.start and window.end must be YYYY-MM-DDTHH:MM:SS.mmmZ timestamps", "window is not a JSON value"],
            id="window-field-name",
        ),
        pytest.param(
            {"selectors": PairMapping((UnhashableName("ids"), ["4242"]))},
            ["selectors.'ids' is not allowed", "selectors is not a JSON value"],
            id="selectors-field-name",
        ),
    ],
)
def test_a_scope_field_name_that_cannot_be_hashed_is_a_problem_rather_than_an_error(overrides, problems):
    assert validate_record(_pass_started(**overrides)) == problems


def test_safe_reason_rejects_a_code_that_cannot_be_hashed():
    with pytest.raises(InvalidRecordError):
        safe_reason(UnhashableName("timeout"))


@pytest.mark.parametrize(
    ("stage_ms", "problems"),
    [
        pytest.param(
            PairMapping((UnhashableName("collect"), 5)),
            ["stage_ms is not a JSON value"],
            id="mapping-with-a-name-that-cannot-be-hashed",
        ),
        pytest.param({OwnHash("collect"): 5}, [], id="name-with-a-hash-of-its-own"),
    ],
)
def test_a_stage_ms_name_is_compared_with_each_stage_rather_than_hashed(stage_ms, problems):
    finished = _pass_started(kind="pass_finished", status="succeeded", stage_ms=stage_ms)

    assert validate_record(finished) == problems


def test_a_credential_in_a_field_name_is_not_repeated_in_problems():
    secret_name = "password=" + "hunter2xyz"

    problems = validate_record(_evidence(**{secret_name: "x"}))

    assert problems == [
        "field <redacted name> is not allowed for evidence records",
        "<name> (field name) contains credential-like text",
    ]


@pytest.mark.parametrize("text", LEAKED_TEXT)
def test_redact_text_removes_credentials(text):
    redacted = redact_text(text)

    for secret in (
        "hunter2",
        "Synthetic123",
        "s3cr3t",
        "abcd1234",
        "abcdef0123",
        "VnVhQ2",
        "abc123def",
        "ya29",
        SYNTHETIC_PASSWORD,
        SYNTHETIC_KEY,
        "LS0tLS1CRUdJTi",
    ):
        assert secret not in redacted
    assert not contains_credential(redacted)


# Token forms whose credential is in none of the fragments above, so each case names the part that must go.
@pytest.mark.parametrize(
    ("text", "secret"),
    [
        pytest.param(
            "aws_secret_access_key = " + "wJalrXUtnFEMI/K7MDENG/" + "bPxRfiCYEXAMPLEKEY",
            "bPxRfiCYEXAMPLEKEY",
            id="secret-access-key-pair",
        ),
        pytest.param("token ghp_" + "a" * 36 + " expired", "a" * 20, id="github-token"),
        pytest.param("token github_pat_" + "a" * 30 + " expired", "a" * 20, id="github-fine-grained-token"),
        pytest.param("token glpat-" + "Ab1" * 7 + " expired", "Ab1" * 7, id="gitlab-token"),
        pytest.param("key " + "AKIA" + "ABCDEFGHIJKLMNOP" + " denied", "ABCDEFGHIJKLMNOP", id="access-key"),
        pytest.param("key AIza" + "b" * 35 + " denied", "b" * 30, id="google-api-key"),
        pytest.param("token hf_" + "c" * 30 + " expired", "c" * 20, id="hugging-face-token"),
        pytest.param("token npm_" + "d" * 36 + " expired", "d" * 30, id="npm-token"),
        pytest.param(
            "token xoxb-" + "123456789012" + "-" + "AbCdEfGhIjKl" + " expired", "AbCdEfGhIjKl", id="slack-token"
        ),
        pytest.param(
            "post to https://hooks.slack.com/services/" + "T000/B000/XXXX" + " failed", "T000/B000", id="slack-webhook"
        ),
        pytest.param(
            "jwt " + "eyJhbGciOiJIUzI1NiJ9" + "." + "eyJzdWIiOiIxMjMifQ.c2lnbmF0dXJl" + " rejected",
            "eyJzdWIiOiIxMjMifQ",
            id="json-web-token",
        ),
        pytest.param("-----BEGIN RSA " + "PRIVATE KEY-----", "PRIVATE KEY", id="private-key-header"),
        pytest.param(
            "retry with Basic " + "dXNlcjpwYXNz" + "d29yZA==" + " failed", "dXNlcjpwYXNz", id="basic-credentials"
        ),
    ],
)
def test_redact_text_removes_the_credential_of_each_token_form(text, secret):
    assert secret not in redact_text(text)


@pytest.mark.parametrize("prefix", range(150, 200))
def test_redact_text_removes_an_encoded_url_password_that_truncation_would_leave(prefix):
    # The cut can fall between the password and the encoded @, which detection needs to recognize the user info.
    raw = "x" * prefix + " next=https%3A%2F%2Fadmin%3A" + SYNTHETIC_PASSWORD + "%40db.example.com"

    assert redact_text(raw) == "[message removed: it may contain a credential]"


@pytest.mark.parametrize("text", [t for t in ORDINARY_TEXT if "***" not in t])
def test_redact_text_keeps_ordinary_messages(text):
    assert redact_text(text) == text


# Each masking rule leaves the rest of its message as it was. Without the rule, detection would remove the whole
# message instead.
@pytest.mark.parametrize(
    ("raw", "redacted"),
    [
        pytest.param(
            "key: -----BEGIN RSA " + "PRIVATE KEY-----\nMIIEowIBAAKCAQEA\n-----END RSA PRIVATE KEY----- loaded",
            "key: *** loaded",
            id="private-key-block",
        ),
        pytest.param(
            "GET https://svc:P@" + SYNTHETIC_PASSWORD + "@logs.example.com/api failed",
            "GET https://***@logs.example.com/api failed",
            id="url-user-information-to-the-last-at",
        ),
        pytest.param(
            "connect admin:p@" + SYNTHETIC_PASSWORD + "@db.example.com failed",
            "connect ***@db.example.com failed",
            id="user-information-without-a-scheme",
        ),
        pytest.param(
            "connect 1admin:" + SYNTHETIC_PASSWORD + "@10.0.0.5 failed",
            "connect ***@10.0.0.5 failed",
            id="user-information-with-a-user-name-from-a-digit",
        ),
        pytest.param(
            "dsn _svc:" + SYNTHETIC_PASSWORD + "@db-1:5432",
            "dsn ***@db-1:5432",
            id="user-information-with-a-user-name-from-an-underscore",
        ),
        pytest.param(
            "GET /select/logsql/query?query=x&sig=" + SYNTHETIC_PASSWORD + " failed",
            "GET /select/logsql/query?*** failed",
            id="query-string",
        ),
        pytest.param(
            "GET https://dl.example.com/get?" + SYNTHETIC_PASSWORD + "?x=1 failed",
            "GET https://dl.example.com/get?*** failed",
            id="query-string-whose-first-part-has-no-equals-sign",
        ),
        pytest.param(
            "redirect to https://app.example.com/cb#state=" + SYNTHETIC_PASSWORD + " done",
            "redirect to https://app.example.com/cb#*** done",
            id="fragment",
        ),
        pytest.param(
            "request failed: Authorization: Bearer " + SYNTHETIC_PASSWORD + " (401)",
            "request failed: Authorization: ***",
            id="authorization-header",
        ),
        pytest.param(
            "retry with Bearer " + SYNTHETIC_PASSWORD + " failed", "retry with Bearer *** failed", id="bearer-token"
        ),
        pytest.param(
            "login failed: password=" + SYNTHETIC_PASSWORD + ", retrying",
            "login failed: password=***, retrying",
            id="password-pair",
        ),
        pytest.param(
            "login failed: password=ab," + SYNTHETIC_PASSWORD + " for svc",
            "login failed: password=***",
            id="password-with-a-comma",
        ),
        pytest.param(
            "Driver={ODBC Driver 18};Pwd={ab;" + SYNTHETIC_PASSWORD + "};",
            "Driver={ODBC Driver 18};Pwd=***;",
            id="brace-quoted-password",
        ),
        pytest.param(
            '{"password": "ab\\"' + SYNTHETIC_PASSWORD + '", "user": "svc"}',
            '{"password": ***, "user": "svc"}',
            id="json-value-with-an-escaped-quote",
        ),
        pytest.param(
            '{"password":"' + SYNTHETIC_PASSWORD + '","user":"svc"}',
            '{"password":***,"user":"svc"}',
            id="compact-json",
        ),
        pytest.param(
            '{\\"password\\":\\"' + SYNTHETIC_PASSWORD + '\\",\\"user\\":\\"svc\\"}',
            '{\\"password\\":***,\\"user\\":\\"svc\\"}',
            id="escaped-quote-json",
        ),
        pytest.param(
            "mysql --user root --password " + SYNTHETIC_PASSWORD + " failed",
            "mysql --user root --password *** failed",
            id="password-flag",
        ),
        pytest.param(
            "Command '['mysql', '--password', '" + SYNTHETIC_PASSWORD + "']' returned 1",
            "Command '['mysql', '--password', ***]' returned 1",
            id="password-flag-in-a-command-list",
        ),
        pytest.param(
            "curl -u admin:" + SYNTHETIC_PASSWORD + " https://x.example.com failed",
            "curl -u *** https://x.example.com failed",
            id="user-flag",
        ),
        pytest.param(
            "args=-u svc-account:" + SYNTHETIC_PASSWORD + " failed",
            "args=-u *** failed",
            id="user-flag-after-an-equals-sign-with-a-hyphenated-user-name",
        ),
        pytest.param("token ghp_" + "a" * 36 + " expired", "token *** expired", id="github-token"),
        pytest.param("token github_pat_" + "a" * 30 + " expired", "token *** expired", id="github-fine-grained-token"),
        pytest.param("token glpat-" + "Ab1" * 7 + " expired", "token *** expired", id="gitlab-token"),
        pytest.param("key " + "AKIA" + "ABCDEFGHIJKLMNOP" + " denied", "key *** denied", id="access-key"),
        pytest.param("key AIza" + "b" * 35 + " denied", "key *** denied", id="google-api-key"),
        pytest.param("token hf_" + "c" * 30 + " expired", "token *** expired", id="hugging-face-token"),
        pytest.param("token npm_" + "d" * 36 + " expired", "token *** expired", id="npm-token"),
        pytest.param("key nvapi-" + SYNTHETIC_KEY + " denied", "key *** denied", id="nvidia-api-key"),
        pytest.param("key sk-" + SYNTHETIC_KEY + " denied", "key *** denied", id="sk-api-key"),
        pytest.param(
            "key sk-" + "0123456789abcdef" * 2 + " denied", "key *** denied", id="sk-key-of-32-lowercase-hex-digits"
        ),
        pytest.param(
            "token xoxb-" + "123456789012" + "-" + "AbCdEfGhIjKl" + " expired", "token *** expired", id="slack-token"
        ),
        pytest.param(
            "post to https://hooks.slack.com/services/" + "T000/B000/XXXX" + " failed",
            "post to https://*** failed",
            id="slack-webhook",
        ),
        pytest.param(
            "jwt " + "eyJhbGciOiJIUzI1NiJ9" + "." + "eyJzdWIiOiIxMjMifQ.c2lnbmF0dXJl" + " rejected",
            "jwt *** rejected",
            id="json-web-token",
        ),
        pytest.param(
            "client-key-data: " + "LS0tLS1CRUdJTi" + "BSU0EgUFJJVkFURSBLRVktLS0tLQ==",
            "client-key-data: ***",
            id="base64-private-key",
        ),
    ],
)
def test_redact_text_masks_each_credential_form_and_keeps_the_message(raw, redacted):
    assert redact_text(raw) == redacted


@pytest.mark.parametrize("text", PASSWORDS_PAST_THE_AUTHORITY)
def test_redact_text_removes_a_message_whose_url_password_runs_past_the_authority(text):
    assert redact_text(text) == "[message removed: it may contain a credential]"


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
def test_redact_text_removes_secrets_from_query_strings_passphrases_and_disguised_names(raw, secret):
    assert secret not in redact_text(raw)


@pytest.mark.parametrize(
    ("raw", "redacted"),
    [
        pytest.param(
            "1 validation error [type=string_type, input_value=[{'body': 'rank 3 alice'}], input_type=list]",
            "1 validation error [type=string_type, input_value=***, input_type=list]",
            id="list",
        ),
        pytest.param(
            "1 validation error [type=model_type, "
            "input_value=[{'nodes': ['node-1']}, {'line': 'rank 3 alice'}], input_type=list]",
            "1 validation error [type=model_type, input_value=***, input_type=list]",
            id="nested-list",
        ),
        pytest.param(
            "invalid input_value=[['node-1'], 'rank 3 alice']\nnext line",
            "invalid input_value=*** next line",
            id="no-input-type",
        ),
    ],
)
def test_redact_text_masks_the_whole_input_that_validation_errors_quote(raw, redacted):
    assert redact_text(raw) == redacted


def test_redact_text_cuts_a_huge_input_to_200_characters_quickly():
    started = time.perf_counter()
    redacted = redact_text("response body: " + "x" * 1_000_000 + " password=" + "hunter2")

    assert time.perf_counter() - started < 1.0
    assert len(redacted) <= 200
    assert "hunter2" not in redacted


def test_redact_text_examines_at_most_4096_characters_after_folding_look_alikes(monkeypatch):
    examined = []

    def record_length(text):
        examined.append(len(text))
        return text

    monkeypatch.setattr(records_module, "_mask", record_length)

    redact_text("\ufdfa " * 2000)  # 4000 characters, each U+FDFA folding into 18

    assert examined
    assert max(examined) <= 4096


# Units that made an earlier pattern read the rest of the text again from each position in it, so its time grew with
# the square of the length: at 32,768 characters it took seconds. A linear pattern takes milliseconds.
ADVERSARIAL_UNITS = [
    "?",
    "a://",
    "eyJ-",
    ",a:@",
    "glpat-",
    "nvapi-",
    "sk-",
    "--pass",
    "-u ",
    "-u=",
    "--user=",
    ",-u=",
    'password="',
    "input_value=",
]


def _seconds_to_scan(pattern: re.Pattern[str], text: str) -> float:
    started = time.perf_counter()
    pattern.sub("", text)
    return time.perf_counter() - started


@pytest.mark.parametrize("unit", ADVERSARIAL_UNITS)
def test_every_pattern_reads_adversarial_text_in_linear_time(unit):
    text = unit * (32_768 // len(unit))
    patterns = [*records_module._CREDENTIAL_PATTERNS, *(pattern for pattern, _ in records_module._REDACTIONS)]

    assert [pattern.pattern for pattern in patterns if _seconds_to_scan(pattern, text) > 0.1] == []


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
    # The secret is quoted, so text follows its mask and the cut can fall inside the mask.
    redacted = redact_text("x" * prefix + " password='" + "Synthetic123" + "' trailing text")

    assert redacted != "[message removed: it may contain a credential]"
    assert "Synthetic123" not in redacted
    assert not contains_credential(redacted)


@pytest.mark.parametrize(
    ("raw", "redacted"),
    [
        ("login failed: password='" + "Synthetic123" + "'. retrying", "login failed: password=***. retrying"),
        ('auth failed: token="' + "Synthetic123" + '": expired', "auth failed: token=***: expired"),
        ("login failed: password='" + "Synthetic123" + "'& retrying", "login failed: password=***& retrying"),
    ],
    ids=["period", "colon", "ampersand"],
)
def test_a_quoted_secret_before_punctuation_is_masked_without_removing_the_message(raw, redacted):
    assert redact_text(raw) == redacted


def test_redact_text_drops_a_message_that_still_looks_like_a_credential(monkeypatch):
    monkeypatch.setattr(records_module, "_REDACTIONS", ())

    assert redact_text("login failed: password=" + "hunter2") == "[message removed: it may contain a credential]"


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

    assert safe_reason("exception", error) == {"code": "exception", "details": {"error_type": "RuntimeError"}}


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


def test_safe_reason_leaves_out_an_endpoint_that_looks_like_a_credential():
    # A Kubernetes Service named "authorization" looks like an Authorization header.
    reason = safe_reason("http_error", _http_error("x", url="http://authorization:8080/v1/check"))

    assert reason == {"code": "http_error", "details": {"error_type": "HTTPError", "http_status": 503}}
    assert validate_record(_evidence(status="collection_failed", reason=reason)) == []


def test_safe_reason_leaves_out_an_error_type_that_looks_like_a_token():
    token_class = type("ghp_" + "a" * 36, (Exception,), {})

    assert safe_reason("exception", token_class()) == {"code": "exception"}


class Unset(Exception):
    """An error whose request must not be read, because it is not a requests error."""

    @property
    def request(self):
        raise AssertionError("safe_reason must not probe attributes of other exception types")


class LookAlike(Exception):
    """An error that holds a requests response but is not a requests error."""

    def __init__(self):
        super().__init__("x")
        self.response = _http_error().response


@pytest.mark.parametrize(
    ("code", "error", "reason"),
    [
        pytest.param(
            "connection_failed",
            Unset("x"),
            {"code": "connection_failed", "details": {"error_type": "Unset"}},
            id="request-that-must-not-be-read",
        ),
        pytest.param(
            "http_error",
            LookAlike(),
            {"code": "http_error", "details": {"error_type": "LookAlike"}},
            id="response-on-another-error",
        ),
    ],
)
def test_safe_reason_reads_http_details_only_from_requests_errors(code, error, reason):
    assert safe_reason(code, error) == reason


def test_safe_reason_builds_the_example_verdict_failure_from_the_service_client_error():
    # Blueprint's generated API client raises ServiceException for a 5xx response, so the producer passes its status.
    error = ServiceException(status=500, reason="Internal Server Error")
    example = dict(_examples())["example_records-09"]

    assert safe_reason("http_error", error, operation="attribute", http_status=error.status) == example["reason"]


def test_safe_reason_with_only_a_code_gives_only_the_code():
    assert safe_reason("no_observations") == {"code": "no_observations"}


def test_safe_reason_without_an_error_keeps_the_details_it_is_given():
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


@pytest.mark.parametrize(
    ("code", "details", "reason"),
    [
        pytest.param("http_error", {"http_status": 0}, {"code": "http_error"}, id="status-below-100"),
        pytest.param("http_error", {"operation": "upload"}, {"code": "http_error"}, id="undocumented-operation"),
        pytest.param("http_error", {"attempts": -1}, {"code": "http_error"}, id="negative-attempts"),
        pytest.param("timeout", {"attempts": True}, {"code": "timeout"}, id="boolean-attempts"),
    ],
)
def test_safe_reason_leaves_out_explicit_details_that_do_not_fit(code, details, reason):
    assert safe_reason(code, **details) == reason


def test_an_explicit_status_that_does_not_fit_does_not_hide_the_status_of_the_error():
    assert safe_reason("http_error", _http_error("x", url=None), http_status=700) == {
        "code": "http_error",
        "details": {"error_type": "HTTPError", "http_status": 503},
    }


def test_safe_reason_keeps_port_0_in_the_endpoint():
    # A request to port 0 always fails, so the endpoint must show the port that caused the failure.
    assert safe_reason("http_error", _http_error("x", url="https://logs.example.com:0/select")) == {
        "code": "http_error",
        "details": {"error_type": "HTTPError", "http_status": 503, "endpoint": "https://logs.example.com:0"},
    }


def test_safe_reason_reads_the_endpoint_of_a_request_without_a_response():
    url = "https://svc:" + "hunter2pw" + "@api.example.com:8443/v1/attributor?token=abc"
    error = requests.ConnectionError("connection refused", request=requests.Request("GET", url).prepare())

    assert safe_reason("connection_failed", error) == {
        "code": "connection_failed",
        "details": {"error_type": "ConnectionError", "endpoint": "https://api.example.com:8443"},
    }


def test_importing_the_record_format_does_not_import_requests():
    # safe_reason still reads requests errors, as the tests above show, by looking the library up once loaded.
    result = subprocess.run(
        [sys.executable, "-c", "import sys, attribution_blueprint.operations; print('requests' in sys.modules)"],
        capture_output=True,
        text=True,
        check=True,
    )

    assert result.stdout == "False\n"


# Timestamps


class NoOffset(tzinfo):
    """A time zone that gives no UTC offset, which leaves a datetime naive."""

    def utcoffset(self, moment):
        return None

    def dst(self, moment):
        return None

    def tzname(self, moment):
        return "none"


@pytest.mark.parametrize(
    ("moment", "stamp"),
    [
        pytest.param(
            datetime(2026, 11, 10, 13, 30, tzinfo=timezone(timedelta(hours=5, minutes=30))),
            "2026-11-10T08:00:00.000Z",
            id="india-standard-time",
        ),
        pytest.param(
            datetime(2026, 11, 10, 8, 0, 0, 123456, tzinfo=UTC), "2026-11-10T08:00:00.123Z", id="microseconds"
        ),
    ],
)
def test_utc_timestamp_converts_to_utc_with_millisecond_precision(moment, stamp):
    assert utc_timestamp(moment) == stamp


@pytest.mark.parametrize(
    "moment",
    [
        pytest.param(datetime(2026, 11, 10, 8, 0), id="naive"),
        pytest.param(datetime(2026, 11, 10, 8, 0, tzinfo=NoOffset()), id="time-zone-without-a-utc-offset"),
    ],
)
def test_utc_timestamp_rejects_a_time_without_a_utc_offset(moment):
    with pytest.raises(InvalidTimestampError):
        utc_timestamp(moment)
