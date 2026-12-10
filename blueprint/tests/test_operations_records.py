# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import json
import re
import time
from datetime import UTC, datetime, timedelta, timezone, tzinfo
from enum import Enum
from pathlib import Path
from types import MappingProxyType

import pytest

from attribution_blueprint.operations import (
    STATUSES_BY_KIND,
    Component,
    Count,
    EvidenceCount,
    InvalidRecordError,
    InvalidTimestampError,
    Kind,
    OperationalRecord,
    ReasonCode,
    SignalSource,
    SkippedEventReason,
    Stage,
    error_reason,
    new_record,
    records as records_module,
    utc_timestamp,
    validate_record,
)

from .test_operations_credentials import PASSWORD, TOKENS

REFERENCE = Path(__file__).parents[1] / "docs" / "operational_status.md"
PROBE = {
    "schema_version": "1",
    "record_id": "0b4f1c3e9a6d4e0f8c2b5a7d1e3f9a04",
    "kind": "probe",
    "installation_id": "example-slurm",
    "component": "blueprint",
    "path": "production",
    "source": "probe",
    "status": "ok",
    "observed_at": "2026-11-10T08:00:00.000Z",
}
PASS_STARTED = PROBE | {
    "kind": "pass_started",
    "source": "report",
    "status": "started",
    "pass_id": "p1",
    "seq": 0,
    "config": "hourly",
}
# The source of node metrics answered that it could not serve the request.
EVIDENCE = PASS_STARTED | {
    "kind": "evidence",
    "status": "collection_failed",
    "seq": 1,
    "execution": {"context_id": "4242"},
    "evidence_source": "node_metrics",
    "counts": {"observations_collected": 0},
    "reason": {"code": "unavailable", "details": {"error_type": "HTTPError", "http_status": 503}},
}
INGESTION = {key: value for key, value in EVIDENCE.items() if key != "reason"} | {
    "kind": "ingestion",
    "status": "partial",
    "counts": dict(zip(EvidenceCount, [5, 1, 1, 1, 0, 1200, 30, 4], strict=True)),
}
COUNTS = {"discovered": None, "started": 1, "attributed": 0, "succeeded": 0, "failed": 0, "conflicted": 0}
SKIPPED = {"filtered": 1, "malformed": 0, "redeliveries": 2, "superseded": 0}
# Discovery did not complete, and then an error stopped the first execution in its attribute stage.
PASS_FINISHED = PASS_STARTED | {
    "kind": "pass_finished",
    "status": "failed",
    "seq": 1,
    "stage": "attribute",
    "stage_ms": {"discover": 500, "collect": 600, "attribute": 400},
    "duration_ms": 1500,
    "counts": COUNTS,
    "reason": {"code": "exception", "details": {"error_type": "OSError"}},
}
HEARTBEAT = PASS_STARTED | {
    "kind": "heartbeat",
    "status": "running",
    "seq": 1,
    "stage": "collect",
    "progress_at": "2026-11-10T07:59:59.000Z",
}
EXECUTION = {"context_id": "4242", "scheduler": "slurm", "job_id": "4242", "attempt_id": "a-1", "cluster": "west"}
# The execution stopped in its attribute stage, without a verdict.
CONTEXT_FINISHED = PASS_STARTED | {
    "kind": "context_finished",
    "status": "failed",
    "seq": 2,
    "execution": EXECUTION,
    "stage": "attribute",
    "stage_ms": {"collect": 30, "attribute": 20},
    "duration_ms": 50,
    "reason": {"code": "verdict_failed"},
}
# The arguments of new_record for a valid heartbeat.
RUNNING = {
    "installation_id": "example-slurm",
    "component": Component.BLUEPRINT,
    "status": "running",
    "pass_id": "p1",
    "seq": 1,
    "stage": "discover",
}
UNKNOWN_KIND_PROBLEM = (
    "kind must be one of ['context_finished', 'context_started', 'delivery', 'evidence', 'heartbeat', 'ingestion', "
    "'pass_finished', 'pass_started', 'probe']"
)
LABEL_FORMAT = "must match [A-Za-z0-9][A-Za-z0-9._-]{0,63}"
# The problem of each field of EVIDENCE that validate_record checks by value, in the order that it reports them.
EVIDENCE_PROBLEMS = {
    "schema_version": "schema_version must be '1'",
    "status": "status must be one of ['collection_failed', 'empty', 'ok', 'partial'] for evidence records",
    "source": "source must be one of ['report'] for evidence records",
    "component": "component must be one of ['attribution_service', 'blueprint', 'kubernetes_daemon']",
    "installation_id": f"installation_id {LABEL_FORMAT}",
    "path": f"path {LABEL_FORMAT}",
    "record_id": "record_id must match [!-~]{1,512}",
    "observed_at": "observed_at must be a YYYY-MM-DDTHH:MM:SS.mmmZ timestamp",
}
PASS_ID_PROBLEM = "pass_id must match [!-~]{1,512}"
SEQ_PROBLEM = "seq must be an integer from 0 to 9007199254740991"
DURATION_PROBLEM = "duration_ms must be an integer from 0 to 9007199254740991"
STARTED_PROBLEM = "counts.started must be an integer from 0 to 9007199254740991"
REASON_PROBLEM = "reason must be an object with code and, optionally, details"
REASON_CODE_PROBLEM = (
    "reason.code must be one of ['configuration', 'contexts_failed', 'discovery_incomplete', 'exception', "
    "'missing_file', 'no_output_accepted', 'not_queried', 'permission_denied', 'session_conflict', 'timeout', "
    "'truncated', 'unavailable', 'verdict_failed']"
)
DETAILS_PROBLEM = "reason.details must be an object with error_type and, optionally, http_status"
ERROR_TYPE_PROBLEM = "reason.details.error_type must match [A-Za-z_][A-Za-z0-9_]{0,127}"
HTTP_STATUS_PROBLEM = "reason.details.http_status must be an integer from 400 to 599"
TOKEN = TOKENS["github-token"]
PASSWORD_PAIR = "password=" + PASSWORD


def _with_http_status(status: object) -> dict:
    """Return EVIDENCE with ``status`` as the HTTP status of its reason."""
    return EVIDENCE | {"reason": {"code": "unavailable", "details": {"error_type": "HTTPError", "http_status": status}}}


def _section(heading: str) -> str:
    return REFERENCE.read_text().split(heading, 1)[1].split("\n#", 1)[0]


def _documented_values(heading: str, field: str | None) -> list[str]:
    """The names in the first column of the section's table, or in the first sentence of ``field``'s row."""
    if field is None:
        return re.findall(r"^\| `(\w+)` \|", _section(heading), flags=re.M)
    meaning = re.search(rf"^\| `{field}` \| (.*) \|$", _section(heading), flags=re.M).group(1)
    return re.findall(r"`(\w+)`", meaning.split(". ", 1)[0])


# The reference page


def test_the_reference_page_examples_are_records_of_the_documented_format():
    examples = re.findall(r"```json\n(.*?)```", REFERENCE.read_text(), flags=re.S)

    assert [validate_record(json.loads(example)) for example in examples] == [[], [], [], [], [], []]


def test_reference_page_record_fields_match_the_record_type():
    assert set(_documented_values("## Record fields", None)) == set(OperationalRecord.__annotations__)


def test_reference_page_fields_by_kind_match_the_fields_that_each_kind_requires_and_allows():
    rows = re.findall(r"^\| (Every kind|`\w+`) \| (.*?) \| (.*?) \|$", _section("## Fields by kind"), flags=re.M)

    documented = {
        kind.strip("`"): (tuple(re.findall(r"`(\w+)`", required)), tuple(re.findall(r"`(\w+)`", optional)))
        for kind, required, optional in rows
    }

    expected = {"Every kind": (records_module._REQUIRED, records_module._OPTIONAL)} | records_module._FIELDS_BY_KIND
    assert documented == expected


def test_reference_page_record_kinds_match_the_statuses_of_each_kind():
    rows = re.findall(r"^\| `(\w+)` \| .*? \| (.*?) \|$", _section("## Record kinds"), flags=re.M)

    documented = {kind: set(re.findall(r"`(\w+)`", statuses)) for kind, statuses in rows}

    assert documented == {kind: set(statuses) for kind, statuses in STATUSES_BY_KIND.items()}


def test_reference_page_status_meanings_match_the_statuses_of_each_kind():
    # A meaning can wrap onto more indented lines, so only the indented lines that start an item name a status.
    kinds = re.findall(r"^- `(\w+)`:.*\n((?:  .*\n)*)", _section("## Record kinds"), flags=re.M)

    documented = {kind: set(re.findall(r"^  - `(\w+)`:", meanings, flags=re.M)) for kind, meanings in kinds}
    documented["pass_finished"] = set(_documented_values("## How a pass ends", None))  # the list links to it
    documented["context_finished"] = set(
        re.findall(r"^\| [^|]+ \| `(\w+)` \|", _section("## What execution records cover"), flags=re.M)
    )

    assert documented == {kind: set(statuses) for kind, statuses in STATUSES_BY_KIND.items()}


@pytest.mark.parametrize(
    ("enum", "heading", "field"),
    [
        pytest.param(Component, "## Record fields", "component", id="components"),
        pytest.param(Count, "## Counts", None, id="counts"),
        pytest.param(EvidenceCount, "## Evidence and ingestion counts", None, id="evidence-counts"),
        pytest.param(Kind, "## Record kinds", None, id="kinds"),
        pytest.param(ReasonCode, "## Reason codes", None, id="reason-codes"),
        pytest.param(SignalSource, "## Record fields", "source", id="signal-sources"),
        pytest.param(SkippedEventReason, "## Skipped events", None, id="skipped-event-reasons"),
        pytest.param(Stage, "## Stages", None, id="stages"),
    ],
)
def test_reference_page_documents_exactly_the_values_of_each_enum_in_order(enum, heading, field):
    assert _documented_values(heading, field) == [member.value for member in enum]


# The tables keyed by kind


@pytest.mark.parametrize("table", ["STATUSES_BY_KIND", "SOURCES_BY_KIND"])
def test_each_table_of_kinds_names_exactly_the_kinds_of_the_kind_type(table):
    assert set(getattr(records_module, table)) == set(Kind)


def test_the_kinds_allow_exactly_the_signal_sources_of_the_signal_source_type():
    assert set().union(*records_module.SOURCES_BY_KIND.values()) == set(SignalSource)


def test_the_kinds_allow_exactly_the_fields_of_the_record_type():
    assert set().union(*records_module._ALLOWED_BY_KIND.values()) == set(OperationalRecord.__annotations__)


def test_reference_page_sources_match_the_sources_of_each_kind():
    section = _section("## Record fields")
    default = re.search(r"Every kind allows only `(\w+)`", section).group(1)
    rows = re.findall(r"a `(\w+)` record is `(\w+)` or `(\w+)`", section)
    other_sources = {kind: sources for kind, sources in records_module.SOURCES_BY_KIND.items() if sources != {default}}

    assert {kind: {first, second} for kind, first, second in rows} == other_sources


# Building records


def test_new_record_generates_the_envelope_and_adds_no_path():
    before = datetime.now(UTC)

    first, second = new_record(Kind.HEARTBEAT, **RUNNING), new_record(Kind.HEARTBEAT, **RUNNING)
    record_id, observed_at = first.pop("record_id"), first.pop("observed_at")

    # The enum members dump as their values.
    assert json.dumps(first) == (
        '{"schema_version": "1", "kind": "heartbeat", "installation_id": "example-slurm", "component": "blueprint", '
        '"source": "report", "status": "running", "pass_id": "p1", "seq": 1, "stage": "discover"}'
    )
    assert re.fullmatch(r"[0-9a-f]{32}", record_id)
    assert record_id != second["record_id"]
    # The stamp keeps whole milliseconds, so it can be up to a millisecond before the call.
    assert before - timedelta(milliseconds=1) <= datetime.fromisoformat(observed_at) <= datetime.now(UTC)


@pytest.mark.parametrize(
    ("kind", "given"),
    [
        pytest.param(
            Kind.PASS_FINISHED,
            {
                "status": "failed",
                "path": "test",
                "observed_at": "2026-01-02T03:04:05.006Z",
                "pass_id": "p1",
                "seq": 0,
                "config": "hourly",
                "stage": Stage.ATTRIBUTE,
                "stage_ms": {Stage.DISCOVER: 0},
                "counts": COUNTS,
                "skipped_events": SKIPPED,
                "duration_ms": 0,
                "reason": {"code": ReasonCode.EXCEPTION},
            },
            id="pass-finished",
        ),
        pytest.param(Kind.HEARTBEAT, RUNNING | {"progress_at": "2026-11-10T07:59:59.000Z"}, id="heartbeat"),
    ],
)
def test_new_record_keeps_the_optional_fields_it_is_given(kind, given):
    producer = {"installation_id": "example-slurm", "component": Component.BLUEPRINT}

    assert new_record(kind, **producer | given).items() >= given.items()


def test_new_record_raises_the_problems_of_the_fields_it_is_given():
    given = {"source": "probe", "status": "ok", "path": "", "observed_at": ""}

    with pytest.raises(InvalidRecordError) as raised:
        new_record("heartbeat", **RUNNING | given)

    assert str(raised.value) == (
        "status must be one of ['running'] for heartbeat records; "
        "source must be one of ['report'] for heartbeat records; "
        f"path {LABEL_FORMAT}; observed_at must be a YYYY-MM-DDTHH:MM:SS.mmmZ timestamp"
    )


@pytest.mark.parametrize("keyword", ["schema_version", "record_id", "colour"])
def test_new_record_raises_type_error_for_a_generated_field_or_a_keyword_that_is_not_a_field(keyword):
    ok = {"installation_id": "example-slurm", "component": Component.BLUEPRINT, "status": "ok"}

    with pytest.raises(TypeError, match=f"unexpected keyword argument '{keyword}'"):
        new_record(Kind.EVIDENCE, **ok, **{keyword: "1"})


# Valid and rejected records


@pytest.mark.parametrize(
    "record",
    [
        pytest.param(PROBE | {"source": "scrape"}, id="scraped-probe"),
        pytest.param(EVIDENCE | {"record_id": "blueprint/host-1/" + "4" * 495}, id="512-character-record-id"),
        pytest.param(EVIDENCE | {"installation_id": "a" * 64, "path": "t" * 63 + "2"}, id="64-character-labels"),
        pytest.param(EVIDENCE | {"path": "test_2.b-c"}, id="label-punctuation"),
        pytest.param(EVIDENCE | {"observed_at": "0001-01-01T00:00:00.000Z"}, id="first-moment"),
        pytest.param(EVIDENCE | {"observed_at": "9999-12-31T23:59:59.999Z"}, id="last-moment"),
        pytest.param(PASS_STARTED | {"seq": 2**53 - 1}, id="largest-seq"),
        pytest.param(PASS_FINISHED | {"skipped_events": SKIPPED}, id="pass-finished-with-every-field"),
        pytest.param(PASS_FINISHED | {"duration_ms": 2**53 - 1}, id="largest-duration"),
        pytest.param(
            {k: v for k, v in PASS_FINISHED.items() if k != "reason"} | {"status": "interrupted"},
            id="interrupted-pass-without-a-reason",
        ),
        pytest.param(
            PASS_FINISHED | {"counts": dict.fromkeys(COUNTS), "skipped_events": dict.fromkeys(SKIPPED)},
            id="no-count-measured",
        ),
        pytest.param(PASS_STARTED | {"kind": "pass_finished", "status": "skipped"}, id="skipped-pass-without-counts"),
        pytest.param(
            PASS_FINISHED | {"stage": "discover", "reason": {"code": "discovery_incomplete"}},
            id="reason-without-details",
        ),
        pytest.param(
            PASS_FINISHED | {"reason": {"code": "exception", "details": {"error_type": "E" * 128}}},
            id="128-character-error-type",
        ),
        pytest.param(
            CONTEXT_FINISHED | {"stage_ms": {"discover": 0, "collect": 30, "attribute": 20, "output": 0}},
            id="context-finished-with-full-identity-and-every-stage",
        ),
        pytest.param(
            PASS_STARTED | {"kind": "context_started", "execution": {"context_id": "4242"}},
            id="context-started-with-only-a-context-id",
        ),
        pytest.param(INGESTION, id="ingestion-with-every-count"),
        pytest.param(_with_http_status(400), id="http-status-400"),
        pytest.param(_with_http_status(599), id="http-status-599"),
    ],
)
def test_a_record_at_the_edges_of_the_format_is_valid(record):
    assert validate_record(record) == []


@pytest.mark.parametrize(
    ("record", "problems"),
    [
        pytest.param(["not", "a", "record"], ["record must be a JSON object"], id="list"),
        pytest.param(MappingProxyType(EVIDENCE), ["record must be a JSON object"], id="read-only-mapping"),
        pytest.param({}, [UNKNOWN_KIND_PROBLEM], id="empty-object"),
        pytest.param(EVIDENCE | {"kind": "pass_paused", "verdict": "x"}, [UNKNOWN_KIND_PROBLEM], id="unknown-kind"),
        pytest.param(
            {k: v for k, v in EVIDENCE.items() if k in ("kind", "source", "path")},
            [
                "field 'schema_version' is required for evidence records",
                "field 'record_id' is required for evidence records",
                "field 'installation_id' is required for evidence records",
                "field 'component' is required for evidence records",
                "field 'status' is required for evidence records",
                "field 'observed_at' is required for evidence records",
                "field 'pass_id' is required for evidence records",
                "field 'seq' is required for evidence records",
                "field 'execution' is required for evidence records",
                "field 'evidence_source' is required for evidence records",
                "field 'counts' is required for evidence records",
            ],
            id="missing-fields",
        ),
        pytest.param(
            EVIDENCE | {"verdict": "x", "x" * 64: 1, "\x1b[2J": 2, "x" * 65: 3, 4: 5, "vérdict": 6},
            [
                "field 'verdict' is not allowed for evidence records",
                f"field '{'x' * 64}' is not allowed for evidence records",
                *["field <redacted name> is not allowed for evidence records"] * 4,
            ],
            id="fields-outside-the-format",
        ),
        pytest.param(
            EVIDENCE | {TOKEN: 1},
            ["field <redacted name> is not allowed for evidence records"],
            id="field-named-with-credential-like-text",
        ),
        pytest.param(
            EVIDENCE | {"installation_id": TOKEN, "record_id": PASSWORD_PAIR},
            ["installation_id contains credential-like text", "record_id contains credential-like text"],
            id="token-label-and-password-record-id",
        ),
        pytest.param(
            {k: v for k, v in PASS_STARTED.items() if k not in ("pass_id", "seq")},
            [
                "field 'pass_id' is required for pass_started records",
                "field 'seq' is required for pass_started records",
            ],
            id="pass-started-without-pass-id-and-seq",
        ),
        pytest.param(PROBE | {"seq": 0}, ["field 'seq' is not allowed for probe records"], id="seq-on-probe"),
        pytest.param(PASS_STARTED | {"config": "nightly run"}, [f"config {LABEL_FORMAT}"], id="config-with-space"),
        pytest.param(
            PASS_STARTED | {"config": TOKEN, "pass_id": PASSWORD_PAIR},
            ["config contains credential-like text", "pass_id contains credential-like text"],
            id="token-config-and-password-pass-id",
        ),
        pytest.param(PASS_STARTED | {"pass_id": "p" * 513}, [PASS_ID_PROBLEM], id="513-character-pass-id"),
        pytest.param(PASS_STARTED | {"seq": -1}, [SEQ_PROBLEM], id="negative-seq"),
        pytest.param(PASS_STARTED | {"seq": 2**53}, [SEQ_PROBLEM], id="seq-past-the-largest-exact-json-integer"),
        pytest.param(PASS_STARTED | {"seq": True}, [SEQ_PROBLEM], id="bool-seq"),
        pytest.param(PASS_STARTED | {"seq": 0.0}, [SEQ_PROBLEM], id="float-seq"),
        pytest.param(PASS_STARTED | {"seq": None}, [SEQ_PROBLEM], id="null-seq"),
        pytest.param(
            {k: v for k, v in PASS_FINISHED.items() if k not in ("pass_id", "seq")},
            [
                "field 'pass_id' is required for pass_finished records",
                "field 'seq' is required for pass_finished records",
            ],
            id="pass-finished-without-pass-id-and-seq",
        ),
        pytest.param(
            {k: v for k, v in HEARTBEAT.items() if k not in ("pass_id", "seq", "stage")},
            [
                "field 'pass_id' is required for heartbeat records",
                "field 'seq' is required for heartbeat records",
                "field 'stage' is required for heartbeat records",
            ],
            id="heartbeat-without-pass-id-seq-and-stage",
        ),
        pytest.param(
            HEARTBEAT | {"progress_at": "2026-11-10T07:59:59Z"},
            ["progress_at must be a YYYY-MM-DDTHH:MM:SS.mmmZ timestamp"],
            id="progress-at-without-milliseconds",
        ),
        pytest.param(
            PASS_FINISHED | {"stage": "deliver"},
            ["stage must be one of ['attribute', 'collect', 'discover', 'output']"],
            id="undocumented-stage",
        ),
        pytest.param(
            EVIDENCE | {"stage": "attribute"},
            ["field 'stage' is not allowed for evidence records"],
            id="stage-on-evidence",
        ),
        pytest.param(PASS_FINISHED | {"duration_ms": -1}, [DURATION_PROBLEM], id="negative-duration"),
        pytest.param(PASS_FINISHED | {"duration_ms": True}, [DURATION_PROBLEM], id="bool-duration"),
        pytest.param(PASS_FINISHED | {"counts": [1]}, ["counts must be an object"], id="counts-not-an-object"),
        pytest.param(
            PASS_FINISHED | {"counts": COUNTS | {"attempted": None}},
            ["counts has an undocumented name 'attempted'"],
            id="attempted-is-not-a-count",
        ),
        pytest.param(
            PASS_FINISHED | {"counts": COUNTS | {TOKEN: 1}},
            ["counts has an undocumented name <redacted name>"],
            id="count-named-with-credential-like-text",
        ),
        pytest.param(PASS_FINISHED | {"counts": COUNTS | {"started": -1}}, [STARTED_PROBLEM], id="negative-count"),
        pytest.param(PASS_FINISHED | {"counts": COUNTS | {"started": True}}, [STARTED_PROBLEM], id="bool-count"),
        pytest.param(
            PASS_FINISHED | {"counts": {k: v for k, v in COUNTS.items() if k != "discovered"}},
            ["counts.discovered is required"],
            id="count-left-out",
        ),
        pytest.param(
            PASS_FINISHED | {"skipped_events": SKIPPED | {"filtered": -1}},
            ["skipped_events.filtered must be an integer from 0 to 9007199254740991"],
            id="negative-skipped-count",
        ),
        pytest.param(
            PASS_FINISHED | {"skipped_events": SKIPPED | {"duplicate": 1}},
            ["skipped_events has an undocumented name 'duplicate'"],
            id="undocumented-skip-reason",
        ),
        pytest.param(
            PASS_FINISHED | {"skipped_events": {k: v for k, v in SKIPPED.items() if k != "superseded"}},
            ["skipped_events.superseded is required"],
            id="skip-reason-left-out",
        ),
        pytest.param(PASS_FINISHED | {"reason": "exception"}, [REASON_PROBLEM], id="reason-not-an-object"),
        pytest.param(
            PASS_FINISHED | {"reason": {"code": "exception", "message": "boom"}},
            [REASON_PROBLEM],
            id="reason-with-a-message",
        ),
        pytest.param(
            PASS_FINISHED | {"reason": {"details": {"error_type": "OSError"}}},
            [REASON_CODE_PROBLEM],
            id="reason-without-a-code",
        ),
        pytest.param(
            PASS_FINISHED | {"reason": {"code": "not_configured"}},
            [REASON_CODE_PROBLEM],
            id="not-configured-is-not-a-reason-code",
        ),
        pytest.param(
            PASS_FINISHED | {"reason": {"code": "exception", "details": "OSError"}},
            [DETAILS_PROBLEM],
            id="details-not-an-object",
        ),
        pytest.param(
            PASS_FINISHED | {"reason": {"code": "exception", "details": {}}},
            [DETAILS_PROBLEM],
            id="details-without-error-type",
        ),
        pytest.param(
            PASS_FINISHED | {"reason": {"code": "exception", "details": {"error_type": "OSError", "message": "boom"}}},
            [DETAILS_PROBLEM],
            id="details-with-a-message",
        ),
        pytest.param(
            PASS_FINISHED | {"reason": {"code": "exception", "details": {"error_type": "Key Error"}}},
            [ERROR_TYPE_PROBLEM],
            id="error-type-with-a-space",
        ),
        pytest.param(
            PASS_FINISHED | {"reason": {"code": "exception", "details": {"error_type": "1Error"}}},
            [ERROR_TYPE_PROBLEM],
            id="error-type-starting-with-a-digit",
        ),
        pytest.param(
            PASS_FINISHED | {"reason": {"code": "exception", "details": {"error_type": "Érror"}}},
            [ERROR_TYPE_PROBLEM],
            id="non-ascii-error-type",
        ),
        pytest.param(
            PASS_FINISHED | {"reason": {"code": "exception", "details": {"error_type": "E" * 129}}},
            [ERROR_TYPE_PROBLEM],
            id="129-character-error-type",
        ),
        pytest.param(
            PASS_FINISHED | {"reason": {"code": "exception", "details": {"error_type": TOKEN}}},
            ["reason.details.error_type contains credential-like text"],
            id="credential-like-error-type",
        ),
        pytest.param(
            PASS_STARTED | {"kind": "context_started"},
            ["field 'execution' is required for context_started records"],
            id="context-started-without-execution",
        ),
        pytest.param(
            EVIDENCE | {"status": "truncated"}, [EVIDENCE_PROBLEMS["status"]], id="truncated-is-not-an-evidence-status"
        ),
        pytest.param(
            EVIDENCE | {"evidence_source": TOKEN},
            ["evidence_source contains credential-like text"],
            id="credential-like-evidence-source",
        ),
        pytest.param(
            EVIDENCE | {"counts": {"started": 1}},
            ["counts has an undocumented name 'started'", "counts.observations_collected is required"],
            id="pass-count-on-evidence",
        ),
        pytest.param(
            INGESTION | {"counts": {k: v for k, v in INGESTION["counts"].items() if k != "entries_dropped"}},
            ["counts.entries_dropped is required"],
            id="entry-count-left-out-of-ingestion",
        ),
        pytest.param(_with_http_status(399), [HTTP_STATUS_PROBLEM], id="http-status-399"),
        pytest.param(_with_http_status(600), [HTTP_STATUS_PROBLEM], id="http-status-600"),
        pytest.param(_with_http_status(503.0), [HTTP_STATUS_PROBLEM], id="float-http-status"),
        pytest.param(
            CONTEXT_FINISHED | {"execution": "4242"}, ["execution must be an object"], id="execution-not-an-object"
        ),
        pytest.param(
            CONTEXT_FINISHED | {"execution": {"job_id": "4242"}},
            ["execution.context_id is required"],
            id="execution-without-context-id",
        ),
        pytest.param(
            CONTEXT_FINISHED | {"execution": EXECUTION | {"run_id": "r-1"}},
            ["execution has an undocumented name 'run_id'"],
            id="execution-with-an-undocumented-key",
        ),
        pytest.param(
            CONTEXT_FINISHED | {"execution": EXECUTION | {TOKEN: "r-1"}},
            ["execution has an undocumented name <redacted name>"],
            id="execution-named-with-credential-like-text",
        ),
        pytest.param(
            CONTEXT_FINISHED | {"execution": EXECUTION | {"job_id": "job 1"}},
            ["execution.job_id must match [!-~]{1,512}"],
            id="execution-value-with-a-space",
        ),
        pytest.param(
            CONTEXT_FINISHED | {"execution": EXECUTION | {"cluster": TOKEN}},
            ["execution.cluster contains credential-like text"],
            id="execution-value-with-credential-like-text",
        ),
        pytest.param(
            CONTEXT_FINISHED | {"stage_ms": [30]}, ["stage_ms must be an object"], id="stage-ms-not-an-object"
        ),
        pytest.param(
            CONTEXT_FINISHED | {"stage_ms": {"collect": 30, "deliver": 1}},
            ["stage_ms has an undocumented name 'deliver'"],
            id="stage-ms-with-a-name-that-is-not-a-stage",
        ),
        pytest.param(
            CONTEXT_FINISHED | {"stage_ms": {"collect": -1}},
            ["stage_ms.collect must be an integer from 0 to 9007199254740991"],
            id="stage-ms-negative",
        ),
        pytest.param(
            {k: v for k, v in CONTEXT_FINISHED.items() if k not in ("stage", "stage_ms", "duration_ms")},
            [
                "field 'stage' is required for context_finished records",
                "field 'stage_ms' is required for context_finished records",
                "field 'duration_ms' is required for context_finished records",
            ],
            id="context-finished-without-stage-stage-ms-and-duration",
        ),
    ],
)
def test_a_record_that_breaks_the_format_is_rejected_with_its_problems(record, problems):
    assert validate_record(record) == problems


@pytest.mark.parametrize(
    ("field", "value"),
    [
        pytest.param("schema_version", "2", id="another-version"),
        pytest.param("component", "scheduler", id="unknown-component"),
        pytest.param("installation_id", "a" * 65, id="65-character-label"),
        pytest.param("installation_id", "slurm\n", id="label-ending-in-a-newline"),
        pytest.param("path", "-", id="label-starting-with-a-hyphen"),
        pytest.param("record_id", "a b", id="record-id-with-a-space"),
        pytest.param("record_id", PASSWORD_PAIR + " x", id="record-id-with-a-space-and-a-password"),
        pytest.param("record_id", "r" * 513, id="513-character-record-id"),
        pytest.param("observed_at", "2026-11-10T08:00:00.000+00:00", id="offset-not-z"),
        pytest.param("observed_at", "2026-11-10T08:00:00.000", id="no-utc-offset"),
        pytest.param("observed_at", "2026-11-10T08:00:00Z", id="no-milliseconds"),
        pytest.param("observed_at", "2026-11-10T08:00:00.123456Z", id="microseconds"),
        pytest.param("observed_at", "2026-11-10 08:00:00.000Z", id="space-not-t"),
        # Some Python versions read 24:00 as the next midnight.
        pytest.param("observed_at", "2026-11-10T24:00:00.000Z", id="hour-24"),
        pytest.param("observed_at", "2026-02-30T08:00:00.000Z", id="february-30"),
        pytest.param("observed_at", "９９９９-12-31T23:59:59.999Z", id="fullwidth-digits"),
    ],
)
def test_a_value_outside_the_format_of_its_field_is_rejected_with_its_problem(field, value):
    assert validate_record(EVIDENCE | {field: value}) == [EVIDENCE_PROBLEMS[field]]


@pytest.mark.parametrize("value", [["evidence"], None], ids=["list", "null"])
def test_a_value_of_another_json_type_is_rejected_with_the_problem_of_each_field(value):
    assert validate_record(EVIDENCE | {"kind": value}) == [UNKNOWN_KIND_PROBLEM]
    assert validate_record(EVIDENCE | dict.fromkeys(EVIDENCE_PROBLEMS, value)) == list(EVIDENCE_PROBLEMS.values())


class UnhashableStr(str):
    """A str subclass that cannot be hashed, so a set or dict lookup of it raises TypeError."""

    __hash__ = None


class MixedKind(str, Enum):
    """A str subclass whose own __str__ gives 'MixedKind.EVIDENCE', while json.dumps writes its value."""

    EVIDENCE = "evidence"


@pytest.mark.parametrize(
    "record",
    [
        pytest.param({key: UnhashableStr(value) for key, value in PROBE.items()}, id="unhashable-envelope"),
        pytest.param(EVIDENCE | {"kind": MixedKind.EVIDENCE}, id="mixed-enum-kind"),
        pytest.param(PASS_FINISHED | {"reason": {"code": UnhashableStr("exception")}}, id="unhashable-reason-code"),
    ],
)
def test_a_str_subclass_is_checked_by_the_value_that_json_writes(record):
    assert validate_record(record) == []


def test_error_reason_keeps_the_class_name_of_the_error_and_never_its_message():
    assert error_reason(ReasonCode.EXCEPTION, ValueError("secret")) == {
        "code": "exception",
        "details": {"error_type": "ValueError"},
    }


def test_error_reason_leaves_out_a_class_name_that_records_do_not_accept():
    assert error_reason(ReasonCode.EXCEPTION, type("Ärger", (Exception,), {})()) == {"code": "exception"}


# Timestamps


class NoOffset(tzinfo):
    """A time zone that gives no UTC offset, which leaves a datetime naive."""

    def utcoffset(self, moment):
        return None

    def dst(self, moment):
        return None

    def tzname(self, moment):
        return "none"


@pytest.fixture
def local_time_not_utc(monkeypatch):
    """Set the local time zone to UTC+05:30, so a conversion to local time instead of UTC fails on any POSIX host.

    time.tzset is POSIX-only; where it is missing, the host's own time zone is kept.
    """
    if not hasattr(time, "tzset"):
        yield
        return
    monkeypatch.setenv("TZ", "IST-5:30")  # POSIX form, which needs no time zone database
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


@pytest.mark.parametrize(
    ("moment", "stamp"),
    [
        pytest.param(
            datetime(2026, 11, 10, 13, 30, tzinfo=timezone(timedelta(hours=5, minutes=30))),
            "2026-11-10T08:00:00.000Z",
            id="india-standard-time",
        ),
        pytest.param(
            datetime(2026, 11, 10, 8, 0, 0, 999_999, tzinfo=UTC), "2026-11-10T08:00:00.999Z", id="cut-not-rounded"
        ),
        pytest.param(datetime(1, 1, 1, tzinfo=UTC), "0001-01-01T00:00:00.000Z", id="first-moment"),
        pytest.param(datetime.max.replace(tzinfo=UTC), "9999-12-31T23:59:59.999Z", id="last-moment"),
    ],
)
def test_utc_timestamp_converts_to_utc_with_millisecond_precision(moment, stamp, local_time_not_utc):
    assert utc_timestamp(moment) == stamp


@pytest.mark.parametrize(
    ("moment", "message"),
    [
        pytest.param(datetime(2026, 11, 10, 8, 0), "timezone-aware", id="naive"),
        pytest.param(datetime(2026, 11, 10, 8, 0, tzinfo=NoOffset()), "timezone-aware", id="no-utc-offset"),
        pytest.param(
            datetime(1, 1, 1, tzinfo=timezone(timedelta(hours=5))), "outside the years", id="before-year-1-in-utc"
        ),
        pytest.param(
            datetime.max.replace(tzinfo=timezone(timedelta(hours=-5))), "outside the years", id="after-year-9999-in-utc"
        ),
    ],
)
def test_utc_timestamp_rejects_a_moment_that_has_no_record_timestamp(moment, message):
    with pytest.raises(InvalidTimestampError, match=message):
        utc_timestamp(moment)
