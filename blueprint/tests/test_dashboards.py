# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Check the supplied Grafana dashboards against the generator, the catalog, the rules and the record format."""

import json
import re
from pathlib import Path

import pytest

from attribution_blueprint.monitoring import Expectations, RuleRenderer
from attribution_blueprint.monitoring.dashboards import dashboards, render
from attribution_blueprint.operations import Kind
from tests.test_monitoring import EXAMPLE, _prometheus_names

DASHBOARDS = Path(__file__).parents[1] / "deploy" / "observability" / "dashboards"
# Fields of a record after the json parser flattens it, as the panels filter on them.
RECORD_FIELDS = {
    "kind",
    "source",
    "status",
    "installation_id",
    "config",
    "execution_context_id",
    "component",
    "evidence_source",
    "destination",
    "reason_code",
    "duration_ms",
}


def _queries(loki: bool, logs: bool = False):
    for dashboard in dashboards().values():
        for panel in dashboard["panels"]:
            if (panel["datasource"]["type"] == "loki") is loki and (panel["type"] == "logs") is logs:
                for target in panel["targets"]:
                    yield panel["title"], target["expr"]


def _annotations(loki: bool):
    for dashboard in dashboards().values():
        for annotation in dashboard["annotations"]["list"]:
            if (annotation["datasource"]["type"] == "loki") is loki:
                yield annotation["name"], annotation["expr"]


def _metric_names(expr: str) -> set[str]:
    unquoted = re.sub(r'"[^"]*"', '""', expr)
    names = set(
        re.findall(
            r"\b(?:attribution[_:][a-z_:]+|nvidia_attribution_service_[a-z_]+|alertmanager_[a-z_]+|ALERTS|up)\b"
            r"(?=\{|\[|\)|\s|$)",
            unquoted,
        )
    )
    return names | set(re.findall(r'__name__=~"([a-z_:]+)', expr))


def _record_fields(expr: str) -> set[str]:
    pipeline = expr.split("| json", 1)[1]
    return set(re.findall(r"\|\s*([a-z_]+)\s*(?:=~|!=|=)", pipeline)) | set(re.findall(r"unwrap ([a-z_]+)", pipeline))


def _recorded() -> set[str]:
    renderer = RuleRenderer(Expectations.load(EXAMPLE), "https://runbooks.example")
    return {rule["record"] for group in renderer.prometheus()["groups"] for rule in group["rules"] if "record" in rule}


def test_the_committed_dashboards_match_the_generator():
    generated = dashboards()
    assert sorted(p.name for p in DASHBOARDS.glob("*.json")) == sorted(generated)
    for name, dashboard in generated.items():
        assert (DASHBOARDS / name).read_text() == render(dashboard), f"regenerate {name}"


def test_metric_panels_read_only_catalog_metrics_and_rule_series():
    # Alertmanager's own silence and suppression gauges, scraped with the monitoring stack.
    known = _prometheus_names() | _recorded() | {"ALERTS", "up", "alertmanager_silences", "alertmanager_alerts"}
    for title, expr in [*_queries(loki=False), *_annotations(loki=False)]:
        names = _metric_names(expr)
        assert names, title
        assert names <= known, (title, names - known)


def test_record_panels_filter_on_documented_kinds_and_fields():
    kinds = {str(kind) for kind in Kind}
    for title, expr in _queries(loki=True):
        # A coverage panel divides two counts of distinct executions.
        assert expr.startswith(("sum by", "max by", "(count by")), title
        assert set(re.findall(r'kind="([a-z_]+)"', expr)) <= kinds, title
        fields = _record_fields(expr)
        assert fields <= RECORD_FIELDS, (title, fields - RECORD_FIELDS)


def test_log_panels_and_annotations_read_the_records_with_documented_fields():
    kinds = {str(kind) for kind in Kind}
    for title, expr in [*_queries(loki=True, logs=True), *_annotations(loki=True)]:
        assert expr.startswith('{service_name="attribution-records"} | json'), title
        assert set(re.findall(r'kind="([a-z_]+)"', expr)) <= kinds, title
        assert _record_fields(expr) <= RECORD_FIELDS, title


@pytest.mark.parametrize("name", sorted(dashboards()))
def test_each_dashboard_is_importable(name):
    dashboard = json.loads((DASHBOARDS / name).read_text())
    assert dashboard["uid"] == name.removesuffix(".json")
    variables = [v["name"] for v in dashboard["templating"]["list"]]
    assert variables[:3] == ["prometheus", "loki", "installation"]
    ids = [p["id"] for p in dashboard["panels"]]
    assert len(ids) == len(set(ids))
    for panel in dashboard["panels"]:
        grid = panel["gridPos"]
        assert grid["x"] + grid["w"] <= 24, panel["title"]
        assert panel["datasource"]["uid"] in {"${prometheus}", "${loki}"}
        assert panel["targets"], panel["title"]


def test_editing_one_generated_dashboard_changes_no_other_or_later_one():
    first = dashboards()
    first["attribution-overview.json"]["links"][0]["title"] = "edited"
    first["attribution-overview.json"]["templating"]["list"][2]["multi"] = False
    later = dashboards()
    for dashboard in (first["attribution-delivery.json"], later["attribution-overview.json"]):
        assert dashboard["links"][0]["title"] == "Attribution dashboards"
        assert dashboard["templating"]["list"][2]["multi"] is True


def _panel(dashboard: str, title: str) -> dict:
    (panel,) = [p for p in dashboards()[dashboard]["panels"] if p["title"] == title]
    return panel


@pytest.mark.parametrize(
    ("dashboard", "title"),
    [
        ("attribution-delivery.json", "Time since each output last accepted a result"),
        ("attribution-installation.json", "Time since each output last accepted a result"),
        ("attribution-overview.json", "Time since the last finished execution"),
        ("attribution-installation.json", "Pending executions and time since the last finished one"),
    ],
)
def test_time_since_panels_keep_the_last_value_of_short_runs(dashboard, title):
    ages = [t["expr"] for t in _panel(dashboard, title)["targets"] if t["expr"].startswith("time() - ")]
    assert ages and all("(last_over_time(attribution_" in expr and "[7d]))" in expr for expr in ages)


def test_tables_with_several_queries_merge_them_into_one():
    for dashboard in dashboards().values():
        for panel in dashboard["panels"]:
            merged = panel.get("transformations", [{}])[-1] == {"id": "merge", "options": {}}
            assert merged is (panel["type"] == "table" and len(panel["targets"]) > 1), panel["title"]


@pytest.mark.parametrize(
    ("dashboard", "title"),
    [
        ("attribution-installation.json", "Reporting state"),
        ("attribution-installation.json", "Running pass and stage"),
        ("attribution-processing.json", "Running passes: time running and current stage"),
    ],
)
def test_tables_of_one_check_drop_the_metric_name_so_its_results_share_a_row(dashboard, title):
    """Grafana's merge joins rows only where every shared field is equal, and each query has its own metric name."""
    (panel,) = [p for p in dashboards()[dashboard]["panels"] if p["title"] == title]
    assert panel["transformations"] == [
        {"id": "filterFieldsByName", "options": {"exclude": {"names": ["__name__"]}}},
        {"id": "merge", "options": {}},
    ]


@pytest.mark.parametrize(
    ("dashboard", "match"),
    [
        ("attribution-overview.json", 'installation=~"$installation"'),
        ("attribution-installation.json", 'installation="$installation"'),
    ],
)
def test_firing_alerts_include_the_monitoring_paths_alerts_without_an_installation(dashboard, match):
    (target,) = _panel(dashboard, "Firing alerts")["targets"]
    alerts = 'ALERTS{alertname=~"Attribution.*", alertname!="AttributionWatchdog", alertstate="firing", '
    assert target["expr"] == f'{alerts}{match}}} or {alerts}installation=""}}'


def test_the_detail_dashboard_matches_its_one_installation_exactly():
    detail = dashboards()["attribution-installation.json"]
    exprs = [t["expr"] for p in detail["panels"] for t in p["targets"]] + [
        a["expr"] for a in detail["annotations"]["list"]
    ]
    assert all("$installation" not in expr or '="$installation"' in expr for expr in exprs)
    assert not any('=~"$installation"' in expr for expr in exprs)


@pytest.mark.parametrize(
    ("dashboard", "title"),
    [
        ("attribution-processing.json", "Time per stage (95th percentile)"),
        ("attribution-processing.json", "Connector errors by type"),
        ("attribution-processing.json", "Queries that may have left entries unread"),
        ("attribution-delivery.json", "Write time per output (95th percentile)"),
    ],
)
def test_panels_of_metrics_without_an_installation_label_say_they_are_stack_wide(dashboard, title):
    panel = _panel(dashboard, title)
    assert "installation" not in panel["targets"][0]["expr"]
    assert panel["description"].startswith("Totals of every installation that reports to this Prometheus")
