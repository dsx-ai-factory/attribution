# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Check installation expectations and the Prometheus and Loki rules rendered from them."""

import re
from pathlib import Path

import pytest
import yaml

from attribution_blueprint.monitoring import (
    DEFAULT_TIERS,
    Expectations,
    ExpectationsError,
    RuleRenderer,
    cli as monitoring_cli,
)
from attribution_blueprint.operations import catalog
from attribution_blueprint.operations.catalog import Instrument

EXAMPLE = Path(__file__).parents[1] / "deploy" / "observability" / "expectations.example.yaml"


def _rules(document=None):
    expectations = Expectations.load(EXAMPLE) if document is None else Expectations.parse(document)
    renderer = RuleRenderer(expectations, "https://runbooks.example/")
    return renderer.prometheus(), renderer.loki()


def _all(rules_file):
    return [rule for group in rules_file["groups"] for rule in group["rules"]]


def _prometheus_names() -> set[str]:
    """Return the Prometheus names of every catalog metric, as an OpenTelemetry exporter writes them."""
    names = set()
    for metric in catalog.CATALOG:
        base = metric.name.replace(".", "_")
        unit = {"s": "_seconds", "By": "_bytes"}.get(metric.unit, "")
        base = base if base.endswith(unit) else base + unit
        if metric.instrument is Instrument.COUNTER:
            names.add(base if base.endswith("_total") else base + "_total")
        elif metric.instrument is Instrument.HISTOGRAM:
            names.update({base + "_bucket", base + "_sum", base + "_count"})
        else:
            names.add(base)
    return names


def test_the_example_is_valid_and_renders():
    prometheus, loki = _rules()
    names = [g["name"] for g in prometheus["groups"]]
    assert names == [
        "attribution-expectations",
        "attribution-state",
        "attribution-alerts-global",
        "attribution-alerts-M1",
        "attribution-alerts-M3",
        "attribution-alerts-M4",
    ]
    assert [g["name"] for g in loki["groups"]] == [
        "attribution-records-M1",
        "attribution-records-M3",
        "attribution-records-M4",
    ]


def test_every_metric_the_rules_read_is_in_the_catalog():
    prometheus, _loki = _rules()
    used = set()
    for rule in _all(prometheus):
        unquoted = re.sub(r'"[^"]*"', '""', rule["expr"])
        used.update(re.findall(r"\battribution_[a-z_]+\b", unquoted))
    assert used <= _prometheus_names(), used - _prometheus_names()


def test_every_expression_has_balanced_brackets_and_quotes():
    prometheus, loki = _rules()
    for rule in _all(prometheus) + _all(loki):
        expr = rule["expr"]
        for opening, closing in ("()", "[]", "{}"):
            assert expr.count(opening) == expr.count(closing), (rule.get("alert") or rule.get("record"), expr)
        assert expr.count('"') % 2 == 0, expr


def test_alerts_carry_severity_runbook_dedup_key_and_tier_timing():
    prometheus, loki = _rules()
    for group in prometheus["groups"][2:] + loki["groups"]:
        for rule in group["rules"]:
            assert rule["labels"]["severity"] in {"page", "ticket", "info", "heartbeat"}
            assert rule["annotations"]["runbook_url"].startswith("https://runbooks.example/")
            if rule["alert"] != "AttributionMaintenance":
                assert rule["annotations"]["dedup_key"].startswith("attribution:")
    m3 = next(g for g in prometheus["groups"] if g["name"] == "attribution-alerts-M3")
    assert m3["interval"] == "300s"
    assert {r["for"] for r in m3["rules"]} == {f"{DEFAULT_TIERS['M3'].for_seconds}s"} == {"900s"}


def test_expectations_become_series_and_on_demand_has_no_deadline():
    prometheus, _loki = _rules()
    series = [r for r in prometheus["groups"][0]["rules"]]
    deadlines = {
        (r["labels"]["installation"], r["labels"]["config"]): r["expr"]
        for r in series
        if r["record"].endswith("deadline_seconds")
    }
    assert deadlines == {
        ("example-slurm", "hourly"): "vector(7200)",
        ("example-slurm", "ci-faults"): "vector(86400)",
        ("example-events", "events"): "vector(900)",
        ("example-old", "nightly"): "vector(86400)",
    }
    alerting = {
        r["labels"]["config"]: r["labels"]["alerts"] for r in series if r["record"] == "attribution:check_alerting"
    }
    assert alerting["ci-faults"] == "none" and alerting["hourly"] == "page"
    assert {"record": "attribution:retired", "expr": "vector(1)", "labels": {"installation": "example-old"}} in series
    (maintenance,) = [r for r in series if r["record"] == "attribution:maintenance"]
    assert "1796083200" in maintenance["expr"] and "1796104800" in maintenance["expr"]


def test_record_alerts_cover_required_sources_and_outputs_and_skip_retired_installations():
    _prometheus, loki = _rules()
    alerts = _all(loki)
    by_name = {(a["alert"], a["labels"]["installation"]): a for a in alerts}
    assert 'evidence_source=~"syslog"' in by_name[("AttributionRequiredEvidenceFailing", "example-slurm")]["expr"]
    assert 'destination=~"db"' in by_name[("AttributionRequiredOutputFailing", "example-slurm")]["expr"]
    assert not any(a["labels"]["installation"] == "example-old" for a in alerts)
    assert all("owner" in a["labels"] for a in alerts)


def test_the_rule_files_are_plain_yaml_without_anchors(tmp_path):
    assert monitoring_cli.main([str(EXAMPLE), "--out-dir", str(tmp_path)]) == 0
    for name in (monitoring_cli.PROMETHEUS_RULES, monitoring_cli.LOKI_RULES):
        text = (tmp_path / name).read_text()
        assert "&id" not in text and "*id" not in text
        assert yaml.safe_load(text)["groups"]


def test_check_mode_writes_nothing(tmp_path, capsys):
    assert monitoring_cli.main([str(EXAMPLE), "--check", "--out-dir", str(tmp_path / "out")]) == 0
    assert not (tmp_path / "out").exists()
    assert "4 installations, valid" in capsys.readouterr().out


def test_every_problem_is_reported_at_once():
    document = {
        "tiers": {"X1": {"window": "nope", "interval": "1m", "consecutive_checks": 0}},
        "installations": [
            {"installation": "a b", "owner": "o", "tier": "Z9"},
            {
                "installation": "dup",
                "owner": "o",
                "checks": [{"config": "c", "schedule": "weekly"}, {"config": "d"}],
                "maintenance": [{"start": "2026-12-01T06:00:00Z", "end": "2026-12-01T00:00:00Z"}, {"start": "x"}],
                "components": ["blueprint", "frontend"],
                "target_versions": {"blueprint": "not a version"},
            },
            {"installation": "dup", "owner": "o"},
        ],
    }
    with pytest.raises(ExpectationsError) as error:
        Expectations.parse(document)
    message = str(error.value)
    for fragment in (
        "tier 'X1': window",
        "consecutive_checks",
        "installations[0].installation",
        "tier must be one of",
        "schedule must be one of",
        "deadline is required",
        "end must be after start",
        "maintenance[1] needs start and end",
        "component 'frontend'",
        "target_versions",
        "'dup' is listed twice",
    ):
        assert fragment in message, fragment


@pytest.mark.parametrize("document", [None, [], {"installations": []}, {"installations": "x"}])
def test_an_empty_or_malformed_file_is_rejected(document):
    with pytest.raises(ExpectationsError):
        Expectations.parse(document)


def test_an_invalid_file_exits_1(tmp_path, capsys):
    bad = tmp_path / "bad.yaml"
    bad.write_text("installations: [")
    assert monitoring_cli.main([str(bad)]) == 1
    assert "not valid YAML" in capsys.readouterr().err
    assert monitoring_cli.main([str(tmp_path / "missing.yaml")]) == 1


def test_durations_accept_seconds_minutes_hours_and_days():
    document = {
        "installations": [
            {
                "installation": "d",
                "owner": "o",
                "latency_slo": "1d",
                "checks": [{"config": "c", "deadline": "90s", "stall_after": "45m"}],
            }
        ]
    }
    (inst,) = Expectations.parse(document).installations
    assert (inst.latency_slo_seconds, inst.checks[0].deadline_seconds, inst.checks[0].stall_seconds) == (
        86400,
        90,
        2700,
    )


def test_progress_states_are_recorded_as_series_that_read_1():
    prometheus, _loki = _rules()
    states = [r for r in prometheus["groups"][1]["rules"] if r["record"] == "attribution:progress_state"]
    assert [r["labels"]["state"] for r in states] == ["idle", "catching_up", "current", "stalled", "recovering"]
    assert all(r["expr"].endswith(") * 0 + 1") for r in states)
    recording = [r["record"] for r in prometheus["groups"][1]["rules"]]
    assert recording.index("attribution:discovery_lag_seconds") < recording.index("attribution:progress_state")


def test_catch_up_defaults_to_the_deadline_and_on_demand_has_none():
    document = {
        "installations": [
            {
                "installation": "c",
                "owner": "o",
                "checks": [{"config": "a", "deadline": "2h"}, {"config": "b", "schedule": "on_demand"}],
            }
        ]
    }
    a, b = Expectations.parse(document).installations[0].checks
    assert (a.catch_up_seconds, b.catch_up_seconds) == (7200, None)


def test_discovery_behind_and_completeness_drop_alerts():
    prometheus, loki = _rules()
    m3 = next(g for g in prometheus["groups"] if g["name"] == "attribution-alerts-M3")
    assert "AttributionDiscoveryBehind" in [r["alert"] for r in m3["rules"]]
    (drop,) = [a for a in _all(loki) if a["alert"] == "AttributionCompletenessDrop"]
    assert "unwrap counts_succeeded" in drop["expr"] and drop["expr"].endswith("< 0.9")
    assert drop["labels"]["installation"] == "example-slurm"


@pytest.mark.parametrize("value", [0, 1.5, "high", True])
def test_min_completeness_must_be_a_fraction(value):
    document = {"installations": [{"installation": "c", "owner": "o", "min_completeness": value}]}
    with pytest.raises(ExpectationsError, match="min_completeness"):
        Expectations.parse(document)


def test_kafka_alerts_select_the_installation_consumer_group():
    prometheus, _loki = _rules()
    m4 = next(g for g in prometheus["groups"] if g["name"] == "attribution-alerts-M4")
    kafka = {r["alert"]: r for r in m4["rules"] if r["alert"].startswith("AttributionKafka")}
    assert set(kafka) == {"AttributionKafkaLagHigh", "AttributionKafkaUnacknowledgedOld", "AttributionKafkaErrors"}
    assert all('consumer_group="attribution-events"' in r["expr"] for r in kafka.values())
    assert "> 50000" in kafka["AttributionKafkaLagHigh"]["expr"]
    assert "> 900" in kafka["AttributionKafkaUnacknowledgedOld"]["expr"]
    assert all(r["labels"]["installation"] == "example-events" for r in kafka.values())


@pytest.mark.parametrize(
    ("kafka", "message"),
    [
        ("x", "consumer_group"),
        ({"consumer_group": "a b"}, "consumer_group"),
        ({"consumer_group": "g", "max_lag": 0}, "max_lag"),
    ],
)
def test_kafka_limits_are_checked(kafka, message):
    document = {"installations": [{"installation": "k", "owner": "o", "kafka": kafka}]}
    with pytest.raises(ExpectationsError, match=message):
        Expectations.parse(document)


def test_silenced_checks_leave_the_record_alerts_and_floods_alert_per_host():
    _prometheus, loki = _rules()
    by_name = {(a["alert"], a["labels"]["installation"]): a for a in _all(loki)}
    assert 'config!~"ci-faults"' in by_name[("AttributionRequiredEvidenceFailing", "example-slurm")]["expr"]
    flood = by_name[("AttributionEvidenceLogFlood", "example-slurm")]
    assert flood["expr"].startswith('topk(10, sum by (host_name) (rate({service_name="syslog"} [5m])))')
    assert flood["expr"].endswith("> 20000")


@pytest.mark.parametrize(
    ("entry", "message"),
    [
        ({"checks": [{"config": "c", "deadline": "1h", "alerts": "sms"}]}, "alerts must be one of"),
        ({"log_flood": {"selector": "syslog", "max_lines_per_minute": 1}}, "selector"),
        ({"log_flood": {"selector": '{a="b"}', "host_label": "a-b", "max_lines_per_minute": 1}}, "host_label"),
        ({"log_flood": {"selector": '{a="b"}', "max_lines_per_minute": 0}}, "max_lines_per_minute"),
    ],
)
def test_alert_levels_and_log_flood_settings_are_checked(entry, message):
    with pytest.raises(ExpectationsError, match=message):
        Expectations.parse({"installations": [{"installation": "x", "owner": "o", **entry}]})


def test_state_series_are_recorded_as_often_as_the_fastest_tier_alerts(tmp_path):
    def state_interval(tiers: str) -> str:
        path = tmp_path / "expectations.yaml"
        path.write_text(
            f"tiers:\n{tiers}installations:\n  - installation: a\n    owner: o\n    tier: T\n"
            "    checks: [{config: c, deadline: 1h}]\n"
        )
        groups = RuleRenderer(Expectations.load(path), "https://runbooks.example").prometheus()["groups"]
        intervals = {g["name"]: g["interval"] for g in groups}
        assert intervals["attribution-expectations"] == intervals["attribution-state"]
        return intervals["attribution-state"]

    assert state_interval("  T: {window: 2m, interval: 15s, consecutive_checks: 2}\n") == "15s"
    assert state_interval("  T: {window: 1h, interval: 5m, consecutive_checks: 4}\n") == "60s"
