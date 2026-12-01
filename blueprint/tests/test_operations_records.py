# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import json
import re
import time
from datetime import UTC, datetime, timedelta, timezone, tzinfo
from pathlib import Path

import pytest

from attribution_blueprint.operations import (
    SCHEMA_VERSION,
    STATUSES_BY_KIND,
    Component,
    InvalidTimestampError,
    Kind,
    OperationalRecord,
    SignalSource,
    records as records_module,
    utc_timestamp,
)

REFERENCE = Path(__file__).parents[1] / "docs" / "operational_status.md"


def _section(heading: str) -> str:
    return REFERENCE.read_text().split(heading, 1)[1].split("\n#", 1)[0]


def _documented_values(heading: str, field: str | None) -> list[str]:
    """The names in the first column of the section's table, or in the first sentence of ``field``'s row."""
    if field is None:
        return re.findall(r"^\| `(\w+)` \|", _section(heading), flags=re.M)
    meaning = re.search(rf"^\| `{field}` \| (.*) \|$", _section(heading), flags=re.M).group(1)
    return re.findall(r"`(\w+)`", meaning.split(". ", 1)[0])


# The reference page


def test_the_reference_page_example_is_a_record_of_the_documented_format():
    record = json.loads(re.search(r"```json\n(.*?)```", REFERENCE.read_text(), flags=re.S).group(1))
    kind = record["kind"]

    assert OperationalRecord.__required_keys__ <= set(record) <= set(OperationalRecord.__annotations__)
    assert record["schema_version"] == SCHEMA_VERSION
    assert record["status"] in STATUSES_BY_KIND[kind]
    assert record["source"] in records_module.SOURCES_BY_KIND[kind]
    assert record["component"] in set(Component)
    assert utc_timestamp(datetime.fromisoformat(record["observed_at"])) == record["observed_at"]


def test_reference_page_record_fields_match_the_record_type():
    assert set(_documented_values("## Record fields", None)) == set(OperationalRecord.__annotations__)


def test_reference_page_names_the_required_and_optional_fields_of_the_record_type():
    text = " ".join(_section("## Record fields").split())  # the sentences wrap across lines

    required, optional = re.search(r"Every record has (.*?)\. Any record can also have (.*?)\.", text).groups()

    assert set(re.findall(r"`(\w+)`", required)) == OperationalRecord.__required_keys__
    assert set(re.findall(r"`(\w+)`", optional)) == OperationalRecord.__optional_keys__


def test_reference_page_record_kinds_match_the_statuses_of_each_kind():
    rows = re.findall(r"^\| `(\w+)` \| .*? \| (.*?) \|$", _section("## Record kinds"), flags=re.M)

    documented = {kind: set(re.findall(r"`(\w+)`", statuses)) for kind, statuses in rows}

    assert documented == {kind: set(statuses) for kind, statuses in STATUSES_BY_KIND.items()}


def test_reference_page_status_meanings_match_the_statuses_of_each_kind():
    # A meaning can wrap onto more indented lines, so only the indented lines that start an item name a status.
    kinds = re.findall(r"^- `(\w+)`:.*\n((?:  .*\n)*)", _section("## Record kinds"), flags=re.M)

    documented = {kind: set(re.findall(r"^  - `(\w+)`:", meanings, flags=re.M)) for kind, meanings in kinds}

    assert documented == {kind: set(statuses) for kind, statuses in STATUSES_BY_KIND.items()}


@pytest.mark.parametrize(
    ("enum", "heading", "field"),
    [
        pytest.param(Component, "## Record fields", "component", id="components"),
        pytest.param(Kind, "## Record kinds", None, id="kinds"),
        pytest.param(SignalSource, "## Record fields", "source", id="signal-sources"),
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


def test_reference_page_sources_match_the_sources_of_each_kind():
    section = _section("## Record fields")
    default = re.search(r"Every kind allows only `(\w+)`", section).group(1)
    rows = re.findall(r"a `(\w+)` record is `(\w+)` or `(\w+)`", section)
    other_sources = {kind: sources for kind, sources in records_module.SOURCES_BY_KIND.items() if sources != {default}}

    assert {kind: {first, second} for kind, first, second in rows} == other_sources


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
