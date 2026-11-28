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
            r"\b(?:attribution[_:][a-z_:]+|nvidia_attribution_service_[a-z_]+|ALERTS|up)\b(?=\{|\[|\)|\s|$)",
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
    known = _prometheus_names() | _recorded() | {"ALERTS", "up"}
    for title, expr in [*_queries(loki=False), *_annotations(loki=False)]:
        names = _metric_names(expr)
        assert names, title
        assert names <= known, (title, names - known)


def test_record_panels_filter_on_documented_kinds_and_fields():
    kinds = {str(kind) for kind in Kind}
    for title, expr in _queries(loki=True):
        assert expr.startswith("sum by") or expr.startswith("max by"), title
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
