# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Check installation expectations and the Prometheus and Loki rules rendered from them."""

import re
from pathlib import Path

import pytest
import yaml

from attribution_blueprint.exceptions import BlueprintComponentError
from attribution_blueprint.monitoring import (
    DEFAULT_TIERS,
    Expectations,
    ExpectationsError,
    Installation,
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


def test_the_example_names_processing_paths_apart_from_environments():
    """A path is a processing path within a deployment, not the deployment's environment, so the example keeps
    them apart."""
    for inst in Expectations.load(EXAMPLE).installations:
        paths = {check.path for check in inst.checks if check.path is not None}
        assert inst.environment is None or inst.environment not in paths, inst.installation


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


def _uncatalogued(expr: str) -> set[str]:
    """Return the Blueprint metric names an expression reads that the catalog lacks.

    Names in positive ``__name__`` matchers (``=`` or ``=~``, with or without spaces) count too: an optional
    suffix group such as ``(_ratio)?`` is an exporter's variant and is dropped, and each branch of one alternative
    group such as ``(errors|commit_errors)`` must exist.
    """
    used = set(re.findall(r"\battribution_[a-z_]+\b", re.sub(r'"[^"]*"', '""', expr)))
    for pattern in re.findall(r'__name__\s*=~?\s*"(attribution_[^"]*)"', expr):
        pattern = re.sub(r"\([^()]*\)\?", "", pattern)
        group = re.search(r"\(([^()]*)\)", pattern)
        branches = group.group(1).split("|") if group else [""]
        used.update(pattern.replace(group.group(0), b) if group else pattern for b in branches)
    return used - _prometheus_names()


def test_every_metric_the_rules_read_is_in_the_catalog():
    prometheus, _loki = _rules()
    assert set().union(*(_uncatalogued(rule["expr"]) for rule in _all(prometheus))) == set()


@pytest.mark.parametrize(
    ("expr", "missing"),
    [
        ('last_over_time({__name__=~"attribution_buld_info(_ratio)?"}[7d])', {"attribution_buld_info"}),
        (
            'increase({__name__=~"attribution_kafka_consumer_(errors|comit_errors)_total"}[5m])',
            {"attribution_kafka_consumer_comit_errors_total"},
        ),
        ('last_over_time({__name__="attribution_buld_info"}[7d])', {"attribution_buld_info"}),
        ('last_over_time({__name__ =~ "attribution_buld_info(_ratio)?"}[7d])', {"attribution_buld_info"}),
        ('last_over_time({__name__ = "attribution_buld_info"}[7d])', {"attribution_buld_info"}),
        ('last_over_time({__name__=~"attribution_build_info(_ratio)?"}[7d])', set()),
        ('last_over_time({__name__ = "attribution_build_info"}[7d])', set()),
    ],
    ids=[
        "misspelled-name-matcher",
        "misspelled-branch",
        "misspelled-equality-matcher",
        "misspelled-matcher-with-spaces",
        "misspelled-equality-matcher-with-spaces",
        "catalogued",
        "catalogued-equality-matcher-with-spaces",
    ],
)
def test_metric_names_inside_name_matchers_are_checked_against_the_catalog(expr, missing):
    assert _uncatalogued(expr) == missing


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


def test_overlapping_maintenance_windows_record_one_series_per_installation():
    windows = [
        {"start": "2026-12-01T00:00:00Z", "end": "2026-12-01T06:00:00Z"},
        {"start": "2026-12-01T04:00:00Z", "end": "2026-12-01T08:00:00Z"},
    ]
    prometheus, _loki = _rules({"installations": [{"installation": "m", "owner": "o", "maintenance": windows}]})
    (maintenance,) = [r for r in prometheus["groups"][0]["rules"] if r["record"] == "attribution:maintenance"]
    assert maintenance == {
        "record": "attribution:maintenance",
        "expr": "vector(1) and on() (((vector(time()) >= 1796083200) and on() (vector(time()) < 1796104800))"
        " or ((vector(time()) >= 1796097600) and on() (vector(time()) < 1796112000)))",
        "labels": {"installation": "m"},
    }


def test_record_alerts_cover_required_sources_and_outputs_and_skip_retired_installations():
    _prometheus, loki = _rules()
    alerts = _all(loki)
    by_name = {(a["alert"], a["labels"]["installation"]): a for a in alerts}
    assert '| (evidence_source="syslog") |' in by_name[("AttributionRequiredEvidenceFailing", "example-slurm")]["expr"]
    assert '| (destination="db") |' in by_name[("AttributionRequiredOutputFailing", "example-slurm")]["expr"]
    assert not any(a["labels"]["installation"] == "example-old" for a in alerts)
    assert all("owner" in a["labels"] for a in alerts)


def test_the_rule_files_are_plain_yaml_without_anchors(tmp_path):
    assert monitoring_cli.main([str(EXAMPLE), "--out-dir", str(tmp_path)]) == 0
    for name in (monitoring_cli.PROMETHEUS_RULES, monitoring_cli.LOKI_RULES):
        text = (tmp_path / name).read_text()
        assert "&id" not in text and "*id" not in text
        assert yaml.safe_load(text)["groups"]


def test_a_failed_write_leaves_both_rule_files_unchanged(tmp_path, monkeypatch):
    for name in (monitoring_cli.PROMETHEUS_RULES, monitoring_cli.LOKI_RULES):
        (tmp_path / name).write_text("old")
    write_text = Path.write_text

    def fail_on_loki(path, text):
        if monitoring_cli.LOKI_RULES in path.name:
            raise OSError("no space left on device")
        return write_text(path, text)

    monkeypatch.setattr(Path, "write_text", fail_on_loki)
    with pytest.raises(OSError, match="no space"):
        monitoring_cli.main([str(EXAMPLE), "--out-dir", str(tmp_path)])
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted(
        [monitoring_cli.PROMETHEUS_RULES, monitoring_cli.LOKI_RULES]
    )
    assert {p.read_text() for p in tmp_path.iterdir()} == {"old"}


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


@pytest.mark.parametrize(
    "content",
    [b"installations:\n  - installation: caf\xe9\n", b"tiers: {M3: {window: 2026-02-30}}\n"],
    ids=["not-utf-8", "impossible-date"],
)
def test_an_undecodable_file_exits_1_as_invalid_yaml(tmp_path, capsys, content):
    bad = tmp_path / "bad.yaml"
    bad.write_bytes(content)
    assert monitoring_cli.main([str(bad), "--check"]) == 1
    assert "not valid YAML" in capsys.readouterr().err


_ALERTS_TWICE = """installations:
  - installation: a
    owner: o
    checks:
      - config: c
        deadline: 1h
        alerts: page
{second}"""


@pytest.mark.parametrize(
    ("second", "status"),
    [("        alerts: none\n", 1), ("", 0)],
    ids=["duplicate-alerts-key", "one-alerts-key"],
)
def test_a_repeated_key_is_rejected_with_its_line(tmp_path, capsys, second, status):
    path = tmp_path / "expectations.yaml"
    path.write_text(_ALERTS_TWICE.format(second=second))
    assert monitoring_cli.main([str(path), "--check"]) == status
    if status:
        assert "found duplicate key 'alerts'" in capsys.readouterr().err


def test_expectations_errors_are_blueprint_errors():
    assert issubclass(ExpectationsError, BlueprintComponentError)


def test_a_directly_built_installation_with_an_unknown_tier_is_rejected():
    with pytest.raises(ExpectationsError, match="tiers with no timing: Q9"):
        Expectations((Installation("a", "o", "Q9"),), DEFAULT_TIERS)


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
    expr = drop["expr"]
    # Each execution attempt counts once, so a retried execution never inflates coverage, and an attributed one
    # counts only when it also started in the window.
    assert expr.count("count by (installation_id, config, execution_context_id, execution_attempt_id)") == 4
    assert 'kind="context_started"' in expr and 'status="attributed"' in expr
    # With no attributed execution, coverage is 0 rather than no result.
    assert " or count by (installation_id, config)" in expr and expr.endswith("< 0.9")
    assert drop["labels"]["installation"] == "example-slurm"


@pytest.mark.parametrize(
    ("document", "message"),
    [
        ({"tiers": [], "installations": [{"installation": "a", "owner": "o"}]}, "tiers must be a mapping"),
        (
            {
                "tiers": {"T": {"window": "1h", "interval": "1m", "consecutive_checks": True}},
                "installations": [{"installation": "a", "owner": "o"}],
            },
            "consecutive_checks must be a positive whole number",
        ),
        ({"installations": [{"installation": "a", "owner": "o", "tier": ["M3"]}]}, "tier must be one of"),
        (
            {"installations": [{"installation": "a", "owner": "o", "target_versions": False}]},
            "target_versions must map",
        ),
        (
            {
                "installations": [
                    {"installation": "a", "owner": "o", "checks": [{"config": "c", "path": "p", "deadline": "1h"}] * 2}
                ]
            },
            "check 'c' on path 'p' is listed twice",
        ),
    ],
    ids=[
        "tiers-list",
        "boolean-consecutive-checks",
        "tier-list",
        "target-versions-false",
        "check-twice",
    ],
)
def test_malformed_values_are_reported_not_defaulted(document, message):
    with pytest.raises(ExpectationsError, match=message):
        Expectations.parse(document)


@pytest.mark.parametrize(
    "document",
    [
        {"tiers": None, "installations": [{"installation": "a", "owner": "o"}]},
        {
            "tiers": {"T": {"window": "1h", "interval": "1m", "consecutive_checks": 1}},
            "installations": [{"installation": "a", "owner": "o", "tier": "T"}],
        },
        {
            "installations": [
                {
                    "installation": "a",
                    "owner": "o",
                    "checks": [{"config": "c", "path": "p", "deadline": "1h"}, {"config": "c", "deadline": "1h"}],
                }
            ]
        },
    ],
    ids=["empty-tiers-key", "one-consecutive-check", "one-config-on-two-paths"],
)
def test_edge_values_that_stay_valid(document):
    assert Expectations.parse(document).installations[0].installation == "a"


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
    selector = 'installation="example-events", consumer_group="attribution-events"'
    assert all(selector in r["expr"] for r in kafka.values())
    assert all("by (installation, consumer_group, topic)" in r["expr"] for r in kafka.values())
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
    assert (
        '| (config!="ci-faults" or path!="test") |'
        in by_name[("AttributionRequiredEvidenceFailing", "example-slurm")]["expr"]
    )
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


@pytest.mark.parametrize(
    ("selector", "valid"),
    [
        ('{job=~"app[0-9]{2}"}', True),
        ('{job="syslog", host!~"test-.*"}', True),
        ("{job=}", False),
        ('{job="a"} |= "x"', False),
        ('{job="a"', False),
        ('{job=~"["}', False),
        ('{job!~"(?=a)"}', False),
        ('{job=~"\\\\d+"}', True),
        ('{job="["}', True),
    ],
    ids=[
        "quantifier",
        "two-matchers",
        "no-value",
        "line-filter",
        "unclosed",
        "malformed-regex",
        "lookahead",
        "escaped-class",
        "bracket-in-equality",
    ],
)
def test_a_log_flood_selector_must_be_one_logql_stream_selector(selector, valid):
    document = {
        "installations": [
            {"installation": "x", "owner": "o", "log_flood": {"selector": selector, "max_lines_per_minute": 1}}
        ]
    }
    if valid:
        assert Expectations.parse(document).installations[0].log_flood.selector == selector
    else:
        with pytest.raises(ExpectationsError, match="selector"):
            Expectations.parse(document)


@pytest.mark.parametrize("host_label", ["owner", "installation", "severity"])
def test_a_log_flood_host_label_cannot_be_an_alert_label(host_label):
    flood = {"selector": '{a="b"}', "host_label": host_label, "max_lines_per_minute": 1}
    with pytest.raises(ExpectationsError, match="host_label must be a label name other than"):
        Expectations.parse({"installations": [{"installation": "x", "owner": "o", "log_flood": flood}]})


def test_silencing_one_check_keeps_the_same_config_on_another_path_and_matches_literally():
    checks = [
        {"config": "batch.v1", "path": "test", "deadline": "1h", "alerts": "none"},
        {"config": "batch.v1", "path": "production", "deadline": "1h"},
        {"config": "nightly", "deadline": "1d", "alerts": "none"},
    ]
    _prometheus, loki = _rules(
        {"installations": [{"installation": "s", "owner": "o", "checks": checks, "required_outputs": ["db"]}]}
    )
    (read_back,) = [a for a in _all(loki) if a["alert"] == "AttributionReadBackFailing"]
    assert read_back["expr"].startswith(
        'sum by (installation_id, destination) (count_over_time({service_name="attribution-records"} | json'
        ' | installation_id="s" | (config!="batch.v1" or path!="test") | (config!="nightly" or path!="") | kind='
    )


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


def test_two_installations_may_share_a_consumer_group_name():
    document = {
        "installations": [
            {"installation": "a", "owner": "o", "kafka": {"consumer_group": "g"}},
            {"installation": "b", "owner": "o", "kafka": {"consumer_group": "g"}},
        ]
    }
    assert [i.kafka.consumer_group for i in Expectations.parse(document).installations] == ["g", "g"]


def test_each_feature_is_configured_not_configured_or_not_applicable():
    prometheus, _loki = _rules()
    states = {
        (r["labels"]["installation"], r["labels"]["feature"]): r["labels"]["state"]
        for r in prometheus["groups"][0]["rules"]
        if r["record"] == "attribution:feature_state"
    }
    # An optional feature left off is not configured: Kafka on the Slurm installation, which reads none.
    assert states["example-slurm", "kafka"] == "not_configured"
    assert states["example-events", "kafka"] == "configured"
    assert states["example-slurm", "evidence_delay"] == "configured"
    # A component the installation does not run, and everything of a retired installation, is not applicable.
    assert states["example-slurm", "kubernetes_daemon"] == "not_applicable"
    assert states["example-adhoc", "attribution_service"] == "not_applicable"
    assert {state for (inst, _f), state in states.items() if inst == "example-old"} == {"not_applicable"}


def test_a_shared_service_and_an_evidence_delay_become_series():
    prometheus, _loki = _rules()
    series = prometheus["groups"][0]["rules"]
    shared = {r["labels"]["installation"] for r in series if r["record"] == "attribution:installation_service"}
    assert shared == {"example-slurm", "example-events"}
    (delay,) = [r for r in series if r["record"] == "attribution:evidence_delay_seconds"]
    assert delay == {
        "record": "attribution:evidence_delay_seconds",
        "expr": "vector(600)",
        "labels": {"installation": "example-slurm"},
    }


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("service", "two words", "service must be a label"),
        ("evidence_delay", "soon", "evidence_delay must be a duration"),
    ],
)
def test_a_bad_service_or_evidence_delay_is_reported(field, value, message):
    with pytest.raises(ExpectationsError, match=message):
        Expectations.parse({"installations": [{"installation": "x", "owner": "o", field: value}]})
