# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Check the metric catalog against the code, the label rules and the series budget."""

import ast
from pathlib import Path

import pytest

from attribution_blueprint import telemetry
from attribution_blueprint.operations import STAGES, STATUSES_BY_KIND, Kind, catalog
from attribution_blueprint.operations.catalog import Area, Instrument, Label, Metric, Status

_PACKAGE = Path(catalog.__file__).parents[1]
_DOCS = Path(__file__).parents[1] / "docs" / "observability.md"
_INSTRUMENTS = {
    "create_counter": Instrument.COUNTER,
    "create_histogram": Instrument.HISTOGRAM,
    "create_observable_gauge": Instrument.GAUGE,
    "create_gauge": Instrument.GAUGE,
    "_RetainedGauge": Instrument.GAUGE,  # an observable gauge that keeps each last value
}


def _instruments_in_code() -> dict[str, tuple[Instrument, str, tuple[float, ...]]]:
    """Return every instrument the Blueprint package creates, by name."""
    found = {}
    for path in _PACKAGE.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if not isinstance(node, ast.Call):
                continue
            called = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", None)
            kind = _INSTRUMENTS.get(called)
            if kind is None or not node.args or not isinstance(node.args[0], ast.Constant):
                continue
            keywords = {keyword.arg: keyword.value for keyword in node.keywords}
            unit = ast.literal_eval(keywords["unit"]) if "unit" in keywords else ""
            bounds = keywords.get("explicit_bucket_boundaries_advisory")
            found[node.args[0].value] = (kind, unit, tuple(ast.literal_eval(bounds)) if bounds else ())
    return found


def _blueprint(status: Status) -> dict[str, Metric]:
    return {m.name: m for m in catalog.CATALOG if m.component == "blueprint" and m.status is status}


def test_catalog_follows_the_rules():
    assert catalog.violations() == []


def test_existing_entries_match_the_code():
    code = _instruments_in_code()
    existing = _blueprint(Status.EXISTING)
    assert set(code) == set(existing), "every instrument in the code is catalogued as existing, and only those"
    for name, (kind, unit, bounds) in code.items():
        metric = existing[name]
        assert (metric.instrument, metric.unit, metric.boundaries) == (kind, unit, bounds), name


def test_planned_entries_are_not_in_the_code_yet():
    assert not set(_instruments_in_code()) & set(_blueprint(Status.PLANNED))


def test_blueprint_stays_within_the_series_budget():
    samples = sum(m.samples() for m in catalog.CATALOG if m.component == "blueprint")
    assert samples <= catalog.SERIES_BUDGET


@pytest.mark.parametrize(
    "label",
    [
        "job_id",
        "attempt_id",
        "run_id",
        "pass_id",
        "context.id",
        "url",
        "endpoint",
        "host",
        "node",
        "pod",
        "message",
        "exception",
        "user",
    ],
)
def test_identity_location_and_text_labels_are_rejected(label):
    metric = Metric(
        "attribution.test", Instrument.COUNTER, "1", (Label(label, 1),), Area.EXECUTION, "blueprint", "Test."
    )
    assert any(repr(label) in problem for problem in metric.violations())


def test_bounded_labels_are_accepted():
    labels = (catalog.CONNECTOR, catalog.STAGE, catalog.ERROR_TYPE, catalog.CLUSTER, catalog.OUTPUT)
    metric = Metric("attribution.test", Instrument.COUNTER, "1", labels, Area.EXECUTION, "blueprint", "Test.")
    assert list(metric.violations()) == []


@pytest.mark.parametrize(
    ("metric", "problem"),
    [
        (
            Metric("attribution.h", Instrument.HISTOGRAM, "s", (), Area.PROGRESS, "blueprint", "Test."),
            "bucket boundaries",
        ),
        (
            Metric("attribution.c", Instrument.COUNTER, "1", (), Area.PROGRESS, "blueprint", "T.", boundaries=(1,)),
            "only a histogram",
        ),
        (Metric("other.c", Instrument.COUNTER, "1", (), Area.PROGRESS, "blueprint", "Test."), "start with"),
        (
            Metric(
                "attribution.c",
                Instrument.COUNTER,
                "1",
                (Label("a", 2),),
                Area.PROGRESS,
                "blueprint",
                "T.",
                max_series=3,
            ),
            "max_series",
        ),
        (
            Metric(
                "attribution.c",
                Instrument.COUNTER,
                "1",
                (Label("a", 1), Label("a", 1)),
                Area.PROGRESS,
                "blueprint",
                "T.",
            ),
            "repeated",
        ),
        (
            Metric("attribution.c", Instrument.COUNTER, "1", (Label("a", 0),), Area.PROGRESS, "blueprint", "T."),
            "positive limit",
        ),
        (
            Metric(
                "attribution.c",
                Instrument.COUNTER,
                "1",
                (Label("a", 1, frozenset({"x", "y"})),),
                Area.PROGRESS,
                "blueprint",
                "T.",
            ),
            "more values",
        ),
    ],
)
def test_metric_rule_violations(metric, problem):
    assert any(problem in message for message in metric.violations())


def test_budget_violation_is_reported():
    wide = Metric(
        "attribution.wide",
        Instrument.COUNTER,
        "1",
        (Label("a", catalog.SERIES_BUDGET + 1),),
        Area.PROGRESS,
        "blueprint",
        "T.",
    )
    assert any("samples per scrape" in problem for problem in catalog.violations([wide]))


def test_duplicate_name_is_reported():
    metric = catalog.CATALOG[0]
    assert any("listed twice" in problem for problem in catalog.violations([metric, metric]))


def test_histogram_samples_count_buckets_sum_and_count():
    metric = Metric(
        "attribution.h",
        Instrument.HISTOGRAM,
        "s",
        (Label("a", 2),),
        Area.PROGRESS,
        "blueprint",
        "T.",
        boundaries=(1, 2),
    )
    assert metric.samples() == 2 * (2 + 3)


def test_every_area_has_a_signal():
    for area in Area:
        assert catalog.metrics_for(area) or catalog.RECORDS_BY_AREA[area], area


def test_label_values_match_the_code():
    assert catalog.STAGE.values == frozenset(STAGES)
    assert catalog.TRUNCATION.values == frozenset(telemetry.QueryTruncation)
    assert catalog.PASS_STATUS.values <= frozenset(STATUSES_BY_KIND[Kind.PASS_FINISHED])
    for records in catalog.RECORDS_BY_AREA.values():
        assert set(records) <= {str(kind) for kind in Kind}


def test_every_metric_is_documented():
    text = _DOCS.read_text()
    missing = [m.name for m in catalog.CATALOG if f"`{m.name}`" not in text]
    assert missing == []


def test_every_progress_state_is_documented():
    text = _DOCS.read_text()
    assert [state for state in catalog.ProgressState if f"`{state}`" not in text] == []
