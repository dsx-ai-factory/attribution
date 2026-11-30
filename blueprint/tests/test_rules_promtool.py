# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Evaluate the rendered Prometheus rules with promtool over simulated series.

Set PROMTOOL to a promtool binary, or put one on PATH, to run these tests; without one they are skipped.
"""

import os
import shutil
import subprocess

import pytest
import yaml

from attribution_blueprint.monitoring import Expectations, RuleRenderer
from tests.test_monitoring import EXAMPLE

PROMTOOL = os.environ.get("PROMTOOL") or shutil.which("promtool")
pytestmark = pytest.mark.skipif(PROMTOOL is None, reason="promtool is not available")
RUNBOOKS = "https://runbooks.example"
SLURM = {"installation": "example-slurm", "path": "production", "config": "hourly"}


@pytest.fixture
def rules(tmp_path):
    return _rules_file(tmp_path, Expectations.load(EXAMPLE))


def _rules_file(tmp_path, expectations):
    path = tmp_path / "rules.yaml"
    path.write_text(yaml.safe_dump(RuleRenderer(expectations, RUNBOOKS).prometheus(), sort_keys=False))
    return path


def _series(name: str, labels: dict[str, str], values: str) -> dict[str, str]:
    inner = ", ".join(f'{key}="{value}"' for key, value in labels.items())
    return {"series": f"{name}{{{inner}}}", "values": values}


def _alert(name: str, slug: str, summary: str, labels: dict[str, str], dedup: str) -> dict:
    return {
        "exp_labels": {"severity": labels.pop("severity"), **labels},
        "exp_annotations": {"summary": summary, "runbook_url": f"{RUNBOOKS}/{slug}.md", "dedup_key": dedup},
    }


def _run(tmp_path, rules, series, tests, *, collector=True, exprs=(), interval="1m"):
    """Evaluate alert tests, and PromQL tests given as ``exprs``, over the series; the collector is up by default.

    Groups evaluate in file order, expectation series before the state that reads them, so values at an
    evaluation boundary do not depend on which group promtool happens to run first.
    """
    series = [*series, _collector_up()] if collector else series
    test = {"interval": interval, "input_series": series, "alert_rule_test": tests}
    if exprs:
        test["promql_expr_test"] = list(exprs)
    order = [group["name"] for group in yaml.safe_load(rules.read_text())["groups"]]
    test_file = tmp_path / "test.yaml"
    test_file.write_text(
        yaml.safe_dump(
            {"rule_files": [str(rules)], "evaluation_interval": interval, "group_eval_order": order, "tests": [test]},
            sort_keys=False,
        )
    )
    result = subprocess.run([PROMTOOL, "test", "rules", str(test_file)], capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr


def _collector_up():
    """The collector is scraped, so the monitoring path works and checks are judged."""
    return _series("up", {"job": "attribution-collector", "instance": "collector:8888"}, "1x400")


def _fresh_events():
    """example-events keeps reporting, so only the check under test can alert."""
    return _series(
        "attribution_pass_last_finished_timestamp_seconds",
        {"installation": "example-events", "config": "events", "status": "succeeded"},
        "0+60x400",
    )


def test_a_check_past_its_deadline_is_not_reporting_after_its_tier_wait(tmp_path, rules):
    series = [
        _series("attribution_pass_last_finished_timestamp_seconds", {**SLURM, "status": "succeeded"}, "0x400"),
        _fresh_events(),
    ]
    labels = {**SLURM, "severity": "page", "alerts": "page", "owner": "example-team", "tier": "M3"}
    fired = _alert(
        "AttributionNotReporting",
        "not-reporting",
        "No pass of hourly on example-slurm finished within its reporting deadline.",
        labels,
        "attribution:example-slurm:production:hourly:not-reporting",
    )
    _run(
        tmp_path,
        rules,
        series,
        [
            {"eval_time": "2h", "alertname": "AttributionNotReporting", "exp_alerts": []},
            {"eval_time": "2h20m", "alertname": "AttributionNotReporting", "exp_alerts": [fired]},
        ],
    )


def test_a_check_whose_passes_are_all_skipped_is_not_reporting(tmp_path, rules):
    # A skipped configuration never ran, because an earlier one in the same invocation failed; it is no report.
    series = [
        _series("attribution_pass_last_finished_timestamp_seconds", {**SLURM, "status": "succeeded"}, "0x400"),
        _series("attribution_pass_last_finished_timestamp_seconds", {**SLURM, "status": "skipped"}, "60+60x400"),
        _fresh_events(),
    ]
    labels = {**SLURM, "severity": "page", "alerts": "page", "owner": "example-team", "tier": "M3"}
    fired = _alert(
        "AttributionNotReporting",
        "not-reporting",
        "No pass of hourly on example-slurm finished within its reporting deadline.",
        labels,
        "attribution:example-slurm:production:hourly:not-reporting",
    )
    _run(
        tmp_path,
        rules,
        series,
        [
            {"eval_time": "2h", "alertname": "AttributionNotReporting", "exp_alerts": []},
            {"eval_time": "2h20m", "alertname": "AttributionNotReporting", "exp_alerts": [fired]},
        ],
    )


def test_an_expected_check_that_never_reported_alerts_and_a_retired_one_does_not(tmp_path, rules):
    series = [_series("attribution_pass_last_finished_timestamp_seconds", {**SLURM, "status": "succeeded"}, "0+60x400")]
    labels = {
        "installation": "example-events",
        "config": "events",
        "severity": "page",
        "alerts": "page",
        "owner": "example-team",
        "tier": "M4",
    }
    fired = _alert(
        "AttributionNotReporting",
        "not-reporting",
        "No pass of events on example-events finished within its reporting deadline.",
        labels,
        "attribution:example-events::events:not-reporting",
    )
    _run(tmp_path, rules, series, [{"eval_time": "30m", "alertname": "AttributionNotReporting", "exp_alerts": [fired]}])


def test_the_latest_pass_failing_alerts_and_a_later_success_clears_it(tmp_path, rules):
    series = [
        _series("attribution_pass_last_finished_timestamp_seconds", {**SLURM, "status": "succeeded"}, "0x120 7200x300"),
        _series("attribution_pass_last_finished_timestamp_seconds", {**SLURM, "status": "failed"}, "_x10 600x400"),
        _fresh_events(),
    ]
    labels = {**SLURM, "severity": "page", "alerts": "page", "owner": "example-team", "tier": "M3"}
    fired = _alert(
        "AttributionPassFailing",
        "pass-failing",
        "The latest pass of hourly on example-slurm failed or was partial.",
        labels,
        "attribution:example-slurm:production:hourly:pass-failing",
    )
    _run(
        tmp_path,
        rules,
        series,
        [
            {"eval_time": "40m", "alertname": "AttributionPassFailing", "exp_alerts": [fired]},
            {"eval_time": "3h", "alertname": "AttributionPassFailing", "exp_alerts": []},
        ],
    )


def test_pending_work_without_progress_is_stalled(tmp_path, rules):
    series = [
        _series("attribution_pass_last_finished_timestamp_seconds", {**SLURM, "status": "succeeded"}, "0+60x400"),
        _series("attribution_contexts_pending", SLURM, "5x200"),
        _series("attribution_last_progress_timestamp_seconds", SLURM, "0x200"),
        _fresh_events(),
    ]
    labels = {**SLURM, "severity": "page", "alerts": "page", "owner": "example-team", "tier": "M3"}
    fired = _alert(
        "AttributionStalled",
        "stalled",
        "5 executions of hourly on example-slurm are pending and none has finished within the stall threshold.",
        labels,
        "attribution:example-slurm:production:hourly:stalled",
    )
    _run(
        tmp_path,
        rules,
        series,
        [
            {"eval_time": "20m", "alertname": "AttributionStalled", "exp_alerts": []},
            {"eval_time": "50m", "alertname": "AttributionStalled", "exp_alerts": [fired]},
        ],
    )


def test_a_pass_whose_first_execution_hangs_is_stalled_from_its_start(tmp_path, rules):
    # The pass started at 10m with work pending and has finished nothing, so it has no progress gauge yet.
    series = [
        _series("attribution_pass_last_finished_timestamp_seconds", {**SLURM, "status": "succeeded"}, "0x400"),
        _series("attribution_pass_last_started_timestamp_seconds", SLURM, "600x400"),
        _series("attribution_contexts_pending", SLURM, "3x400"),
        _fresh_events(),
    ]
    labels = {**SLURM, "severity": "page", "alerts": "page", "owner": "example-team", "tier": "M3"}
    fired = _alert(
        "AttributionStalled",
        "stalled",
        "3 executions of hourly on example-slurm are pending and none has finished within the stall threshold.",
        labels,
        "attribution:example-slurm:production:hourly:stalled",
    )
    state = (
        'attribution:progress_state{config="hourly", installation="example-slurm", path="production", state="stalled"}'
    )
    _run(
        tmp_path,
        rules,
        series,
        [
            {"eval_time": "45m", "alertname": "AttributionStalled", "exp_alerts": []},
            {"eval_time": "60m", "alertname": "AttributionStalled", "exp_alerts": [fired]},
            {"eval_time": "60m", "alertname": "AttributionPassHung", "exp_alerts": []},
        ],
        exprs=[
            {"expr": f'{state.split("{")[0]}{{state="stalled"}}', "eval_time": "35m", "exp_samples": []},
            {
                "expr": f'{state.split("{")[0]}{{state="stalled"}}',
                "eval_time": "45m",
                "exp_samples": [{"labels": state, "value": 1}],
            },
        ],
    )


def test_kafka_lag_of_another_installation_with_the_same_group_name_does_not_alert(tmp_path, rules):
    def lag(installation: str, values: str) -> dict[str, str]:
        labels = {"installation": installation, "consumer_group": "attribution-events", "topic": "jobs"}
        return _series("attribution_kafka_consumer_lag", {**labels, "partition": "0"}, values)

    fired = {
        "exp_labels": {
            "severity": "page",
            "installation": "example-events",
            "owner": "example-team",
            "consumer_group": "attribution-events",
            "topic": "jobs",
        },
        "exp_annotations": {
            "summary": "60000 records of jobs wait for consumer group attribution-events.",
            "runbook_url": f"{RUNBOOKS}/kafka-lag-high.md",
            "dedup_key": "attribution:example-events:attribution-events:jobs:kafka-lag-high",
        },
    }
    test = {"eval_time": "30m", "alertname": "AttributionKafkaLagHigh"}
    other = lag("another-site", "100000x60")
    _run(tmp_path, rules, [lag("example-events", "10x60"), other, _fresh_events()], [{**test, "exp_alerts": []}])
    _run(
        tmp_path, rules, [lag("example-events", "60000x60"), other, _fresh_events()], [{**test, "exp_alerts": [fired]}]
    )


def _kafka_installation(schedule: str) -> Expectations:
    check = {"config": "c", "schedule": schedule, "deadline": "2h"}
    kafka = {"consumer_group": "g", "max_lag": 50000}
    return Expectations.parse(
        {"installations": [{"installation": "k", "owner": "o", "tier": "M3", "checks": [check], "kafka": kafka}]}
    )


def _kafka_lag(values: str) -> dict[str, str]:
    labels = {"installation": "k", "consumer_group": "g", "topic": "jobs", "partition": "0"}
    return _series("attribution_kafka_consumer_lag", labels, values)


def _passes_reporting(minutes: int) -> dict[str, str]:
    """The check reports every ``minutes`` minutes, so only the lag alert can fire."""
    return _series(
        "attribution_pass_last_finished_timestamp_seconds",
        {"installation": "k", "config": "c", "status": "succeeded"},
        f"0+60x{minutes}",
    )


def test_an_hourly_pass_that_leaves_a_backlog_pages_although_each_lag_sample_is_its_last(tmp_path):
    """Each hourly pass exports its final lag once, at exit; the latest sample within the deadline still counts."""
    rules = _rules_file(tmp_path, _kafka_installation("scheduled"))
    fired = {
        "exp_labels": {"severity": "page", "installation": "k", "owner": "o", "consumer_group": "g", "topic": "jobs"},
        "exp_annotations": {
            "summary": "80000 records of jobs wait for consumer group g.",
            "runbook_url": f"{RUNBOOKS}/kafka-lag-high.md",
            "dedup_key": "attribution:k:g:jobs:kafka-lag-high",
        },
    }
    # One sample an hour: each pass leaves 80,000 records against a limit of 50,000, then a pass clears it.
    lag = _kafka_lag("80000 _x59 80000 _x59 80000 _x59 10 _x59")
    tests = [
        {"eval_time": "30m", "alertname": "AttributionKafkaLagHigh", "exp_alerts": [fired]},
        {"eval_time": "150m", "alertname": "AttributionKafkaLagHigh", "exp_alerts": [fired]},
        {"eval_time": "190m", "alertname": "AttributionKafkaLagHigh", "exp_alerts": []},
    ]
    _run(tmp_path, rules, [lag, _passes_reporting(400)], tests)


def test_the_lag_of_a_scheduled_pass_that_stops_reporting_expires_after_the_deadline(tmp_path):
    rules = _rules_file(tmp_path, _kafka_installation("scheduled"))
    lag = _kafka_lag("80000 _x400")
    tests = [{"eval_time": "125m", "alertname": "AttributionKafkaLagHigh", "exp_alerts": []}]
    _run(tmp_path, rules, [lag, _passes_reporting(400)], tests)


def test_the_lag_of_a_continuous_consumer_is_read_only_while_it_is_fresh(tmp_path):
    rules = _rules_file(tmp_path, _kafka_installation("continuous"))
    lag = _kafka_lag("80000 _x400")
    tests = [{"eval_time": "30m", "alertname": "AttributionKafkaLagHigh", "exp_alerts": []}]
    _run(tmp_path, rules, [lag, _passes_reporting(400)], tests)


def _shared_service_user() -> Expectations:
    return Expectations.parse(
        {
            "installations": [
                {
                    "installation": "user",
                    "owner": "o",
                    "tier": "M3",
                    "components": ["blueprint", "attribution_service"],
                    "target_versions": {"attribution_service": "1.2.0"},
                    "service": "shared",
                }
            ]
        }
    )


def test_a_shared_service_scraped_by_its_name_alone_is_monitored_and_runs_its_target(tmp_path):
    rules = _rules_file(tmp_path, _shared_service_user())
    shared = {"job": "attribution-service", "component": "attribution_service", "service": "shared"}
    series = [
        _series("up", shared, "1x60"),
        _series("nvidia_attribution_service_version_info", {**shared, "version": "1.2.0"}, "1x60"),
    ]
    tests = [
        {"eval_time": "30m", "alertname": name, "exp_alerts": []}
        for name in ("AttributionComponentNotMonitored", "AttributionVersionMismatch", "AttributionComponentDown")
    ]
    _run(tmp_path, rules, series, tests)


def test_a_shared_service_scraped_by_its_name_alone_alerts_when_down_or_off_target(tmp_path):
    rules = _rules_file(tmp_path, _shared_service_user())
    shared = {"job": "attribution-service", "component": "attribution_service", "service": "shared"}
    series = [
        _series("up", shared, "0x60"),
        _series("nvidia_attribution_service_version_info", {**shared, "version": "1.1.0"}, "1x60"),
    ]
    labels = {"installation": "user", "component": "attribution_service", "owner": "o", "tier": "M3"}

    def fired(severity: str, summary: str, slug: str, extra: dict[str, str] | None = None) -> dict:
        return {
            "exp_labels": {"severity": severity, **labels, **(extra or {})},
            "exp_annotations": {
                "summary": summary,
                "runbook_url": f"{RUNBOOKS}/{slug}.md",
                "dedup_key": f"attribution:user:attribution_service:{slug}",
            },
        }

    tests = [
        {
            "eval_time": "30m",
            "alertname": "AttributionComponentDown",
            "exp_alerts": [fired("page", "attribution_service of user cannot be scraped.", "component-down")],
        },
        {
            "eval_time": "30m",
            "alertname": "AttributionVersionMismatch",
            "exp_alerts": [
                fired(
                    "ticket",
                    "attribution_service of user does not run target version 1.2.0.",
                    "version-mismatch",
                    {"version": "1.2.0"},
                )
            ],
        },
    ]
    _run(tmp_path, rules, series, tests)


def test_promtool_accepts_every_rendered_rule(rules):
    result = subprocess.run([PROMTOOL, "check", "rules", str(rules)], capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "SUCCESS" in result.stdout


def _global(name: str, slug: str, summary: str, severity: str, labels: dict[str, str], dedup: str) -> dict:
    return {
        "exp_labels": {"severity": severity, **labels},
        "exp_annotations": {"summary": summary, "runbook_url": f"{RUNBOOKS}/{slug}.md", "dedup_key": dedup},
    }


def _described(alert: dict, description: str) -> dict:
    """An outage alert's description. promtool does not answer template queries, and failed records exports
    leave no check unknown, so the description is empty there."""
    alert["exp_annotations"]["description"] = description
    return alert


def _running_pass(pending: str) -> list[dict[str, str]]:
    """A pass of hourly that started at 10 minutes and never finished, with the given pending gauge."""
    return [
        _series("attribution_pass_last_finished_timestamp_seconds", {**SLURM, "status": "succeeded"}, "0x400"),
        _series("attribution_pass_last_started_timestamp_seconds", SLURM, "600x400"),
        _series("attribution_last_progress_timestamp_seconds", SLURM, "0x400"),
        _series("attribution_contexts_pending", SLURM, pending),
        _series("attribution_contexts_in_stage", {**SLURM, "stage": "discover"}, "1x400"),
        _fresh_events(),
    ]


def test_a_pass_that_discovers_nothing_past_the_stall_threshold_is_hung(tmp_path, rules):
    labels = {**SLURM, "severity": "page", "alerts": "page", "owner": "example-team", "tier": "M3"}
    fired = _alert(
        "AttributionPassHung",
        "pass-hung",
        "A pass of hourly on example-slurm has run for 1h 0m 0s without discovering or finishing any work.",
        labels,
        "attribution:example-slurm:production:hourly:pass-hung",
    )
    _run(
        tmp_path,
        rules,
        _running_pass("0x400"),
        [
            {"eval_time": "30m", "alertname": "AttributionPassHung", "exp_alerts": []},
            {"eval_time": "70m", "alertname": "AttributionPassHung", "exp_alerts": [fired]},
        ],
        exprs=[
            {
                "expr": "attribution:current_stage",
                "eval_time": "30m",
                "exp_samples": [
                    {
                        "labels": 'attribution:current_stage{config="hourly", installation="example-slurm",'
                        ' path="production", stage="discover"}',
                        "value": 1,
                    }
                ],
            },
            {
                "expr": "attribution:pass_running_seconds",
                "eval_time": "30m",
                "exp_samples": [
                    {
                        "labels": 'attribution:pass_running_seconds{config="hourly",'
                        ' installation="example-slurm", path="production"}',
                        "value": 1200,
                    }
                ],
            },
        ],
    )


def test_a_running_pass_with_pending_work_is_stalled_not_hung(tmp_path, rules):
    labels = {**SLURM, "severity": "page", "alerts": "page", "owner": "example-team", "tier": "M3"}
    stalled = _alert(
        "AttributionStalled",
        "stalled",
        "5 executions of hourly on example-slurm are pending and none has finished within the stall threshold.",
        labels,
        "attribution:example-slurm:production:hourly:stalled",
    )
    _run(
        tmp_path,
        rules,
        _running_pass("5x400"),
        [
            {"eval_time": "70m", "alertname": "AttributionPassHung", "exp_alerts": []},
            {"eval_time": "70m", "alertname": "AttributionStalled", "exp_alerts": [stalled]},
        ],
    )


def test_a_long_running_pass_that_keeps_finishing_executions_is_neither_stalled_nor_hung(tmp_path, rules):
    """A pass that runs far past the stall threshold is healthy while executions keep finishing, with work pending
    and after its last pending execution, until its reporting deadline."""
    series = [
        _series("attribution_pass_last_finished_timestamp_seconds", {**SLURM, "status": "succeeded"}, "0x400"),
        _series("attribution_pass_last_started_timestamp_seconds", SLURM, "600x400"),
        _series("attribution_last_progress_timestamp_seconds", SLURM, "_x10 600+60x390"),
        _series("attribution_contexts_pending", SLURM, "5x60 0x340"),
        _series("attribution_contexts_in_stage", {**SLURM, "stage": "attribute"}, "1x400"),
        _fresh_events(),
    ]
    quiet = [
        {"eval_time": at, "alertname": name, "exp_alerts": []}
        for at in ("50m", "1h", "1h30m", "1h55m")
        for name in ("AttributionStalled", "AttributionPassHung", "AttributionNotReporting")
    ]
    _run(tmp_path, rules, series, quiet)


def test_discovery_that_falls_further_behind_alerts_and_catching_up_does_not(tmp_path, rules):
    labels = {**SLURM, "severity": "page", "alerts": "page", "owner": "example-team", "tier": "M3"}
    fired = _alert(
        "AttributionFallingBehind",
        "falling-behind",
        "Discovery of hourly on example-slurm is behind and fell a further 1h 0m 0s behind over the last window;"
        " it is not catching up.",
        labels,
        "attribution:example-slurm:production:hourly:falling-behind",
    )
    behind = [
        _series("attribution_pass_last_finished_timestamp_seconds", {**SLURM, "status": "succeeded"}, "0+60x400"),
        _series("attribution_discovery_watermark_timestamp_seconds", SLURM, "0x400"),
        _fresh_events(),
    ]
    _run(
        tmp_path, rules, behind, [{"eval_time": "270m", "alertname": "AttributionFallingBehind", "exp_alerts": [fired]}]
    )
    catching_up = [
        *behind[:1],
        _series("attribution_discovery_watermark_timestamp_seconds", SLURM, "-36000+120x400"),
        behind[2],
    ]
    _run(
        tmp_path, rules, catching_up, [{"eval_time": "120m", "alertname": "AttributionFallingBehind", "exp_alerts": []}]
    )


_STATE = 'attribution:report_state{{config="hourly", installation="example-slurm", path="production", state="{}"}}'
_STATE_QUERY = 'attribution:report_state{installation="example-slurm", config="hourly"}'


def _state_at(eval_time: str, state: str) -> dict:
    return {"expr": _STATE_QUERY, "eval_time": eval_time, "exp_samples": [{"labels": _STATE.format(state), "value": 1}]}


def test_a_healthy_check_stays_current_through_an_outage_and_after_it(tmp_path, rules):
    series = [
        _series("attribution_pass_last_finished_timestamp_seconds", {**SLURM, "status": "succeeded"}, "0+60x400"),
        _series("up", {"job": "attribution-collector", "instance": "collector:8888"}, "1x30 0x10 1x360"),
    ]
    _run(
        tmp_path,
        rules,
        series,
        [],
        collector=False,
        exprs=[
            *(_state_at(f"{minute}m", "current") for minute in (10, 11, 12, 13)),
            _state_at("35m", "unknown"),
            *(_state_at(f"{minute}m", "current") for minute in (45, 46, 47)),
        ],
    )


@pytest.mark.parametrize(
    "newer",
    ["_x60 1x5", "_x61 1 stale"],
    ids=["reports-across-steps", "goes-stale-between-steps"],
)
def test_a_blueprint_moved_off_its_target_version_mismatches_and_one_that_runs_rarely_does_not(tmp_path, rules, newer):
    """The newer version wins even when its only sample goes stale before the next 5-minute step."""

    def build(version: str, values: str) -> dict[str, str]:
        return _series(
            "attribution_build_info",
            {"installation": "example-slurm", "component": "blueprint", "version": version},
            values,
        )

    labels = {
        "installation": "example-slurm",
        "component": "blueprint",
        "version": "0.2.0",
        "severity": "ticket",
        "owner": "example-team",
        "tier": "M3",
    }
    mismatch = _alert(
        "AttributionVersionMismatch",
        "version-mismatch",
        "blueprint of example-slurm does not run target version 0.2.0.",
        labels,
        "attribution:example-slurm:blueprint:version-mismatch",
    )
    running = 'attribution:running_version{component="blueprint", installation="example-slurm", version="{}"}'
    _run(
        tmp_path,
        rules,
        [build("0.2.0", "1x10 _x30 1x5"), build("0.3.0", newer), _fresh_events()],
        [
            {"eval_time": "50m", "alertname": "AttributionVersionMismatch", "exp_alerts": []},
            {"eval_time": "90m", "alertname": "AttributionVersionMismatch", "exp_alerts": [mismatch]},
        ],
        exprs=[
            {
                "expr": "attribution:running_version",
                "eval_time": "50m",
                "exp_samples": [{"labels": running.replace("{}", "0.2.0"), "value": 1}],
            },
            {
                "expr": "attribution:running_version",
                "eval_time": "90m",
                "exp_samples": [{"labels": running.replace("{}", "0.3.0"), "value": 1}],
            },
        ],
    )


def test_a_build_seen_only_since_the_last_5_minute_step_is_running_and_wins_over_the_one_it_replaced(tmp_path, rules):
    def build(version: str, values: str) -> dict[str, str]:
        return _series(
            "attribution_build_info",
            {"installation": "example-slurm", "component": "blueprint", "version": version},
            values,
        )

    running = 'attribution:running_version{component="blueprint", installation="example-slurm", version="{}"}'

    def running_at(eval_time: str, version: str) -> dict:
        labels = running.replace("{}", version)
        return {
            "expr": "attribution:running_version",
            "eval_time": eval_time,
            "exp_samples": [{"labels": labels, "value": 1}],
        }

    # 0.2.0, the target, first reports at minute 7; 0.1.0 stops at minute 60 and 0.2.0 replaces it at minute 61.
    _run(
        tmp_path,
        rules,
        [build("0.2.0", "_x7 1x3"), _fresh_events()],
        [{"eval_time": "9m", "alertname": "AttributionVersionMismatch", "exp_alerts": []}],
        exprs=[running_at("8m", "0.2.0")],
    )
    _run(
        tmp_path,
        rules,
        [build("0.1.0", "1x60"), build("0.2.0", "_x61 1x5"), _fresh_events()],
        [{"eval_time": "63m", "alertname": "AttributionVersionMismatch", "exp_alerts": []}],
        exprs=[running_at("62m", "0.2.0")],
    )


def test_overlapping_maintenance_windows_keep_maintenance_until_the_last_one_ends(tmp_path):
    windows = [
        {"start": "1970-01-01T00:10:00Z", "end": "1970-01-01T00:30:00Z"},
        {"start": "1970-01-01T00:20:00Z", "end": "1970-01-01T00:40:00Z"},
    ]
    rules = _rules_file(
        tmp_path, Expectations.parse({"installations": [{"installation": "m", "owner": "o", "maintenance": windows}]})
    )
    present = [{"labels": 'attribution:maintenance{installation="m"}', "value": 1}]
    _run(
        tmp_path,
        rules,
        [],
        [],
        exprs=[
            {"expr": "attribution:maintenance", "eval_time": f"{minute}m", "exp_samples": samples}
            for minute, samples in ((5, []), (15, present), (29, present), (30, present), (31, present), (40, []))
        ],
    )


def test_a_check_keeps_its_last_known_state_through_an_outage_longer_than_the_lookback(tmp_path, rules):
    # 4-minute steps keep a week short; the collector goes down at 80m and stays down for over a week.
    series = [
        _series(
            "attribution_pass_last_finished_timestamp_seconds", {**SLURM, "status": "succeeded"}, "0+240x15 3600x2600"
        ),
        _series("up", {"job": "attribution-collector", "instance": "collector:8888"}, "1x20 0x2600"),
    ]
    known = 'attribution:report_last_known_state{config="hourly", installation="example-slurm", last_known="{}",'
    known += ' path="production"}'
    _run(
        tmp_path,
        rules,
        series,
        [],
        collector=False,
        interval="4m",
        exprs=[
            {
                "expr": 'attribution:report_last_known_state{installation="example-slurm", config="hourly"}',
                "eval_time": "170h",
                "exp_samples": [{"labels": known.replace("{}", "current"), "value": 1}],
            }
        ],
    )


def test_while_the_collector_is_down_checks_are_unknown_and_do_not_alert(tmp_path, rules):
    late = [_series("attribution_pass_last_finished_timestamp_seconds", {**SLURM, "status": "succeeded"}, "0x400")]
    state = 'attribution:report_state{{config="hourly", installation="example-slurm", path="production", state="{}"}}'
    query = 'attribution:report_state{installation="example-slurm", config="hourly"}'
    _run(
        tmp_path,
        rules,
        late,
        [{"eval_time": "3h", "alertname": "AttributionNotReporting", "exp_alerts": []}],
        collector=False,
        exprs=[{"expr": query, "eval_time": "3h", "exp_samples": [{"labels": state.format("unknown"), "value": 1}]}],
    )
    _run(
        tmp_path,
        rules,
        late,
        [],
        exprs=[
            {"expr": query, "eval_time": "3h", "exp_samples": [{"labels": state.format("not_reporting"), "value": 1}]}
        ],
    )


def test_an_unknown_check_says_why_what_it_was_and_whether_it_is_already_late(tmp_path, rules):
    # Reports until 60m, the collector goes down at 90m, the 2h deadline passes at 180m.
    series = [
        _series(
            "attribution_pass_last_finished_timestamp_seconds", {**SLURM, "status": "succeeded"}, "0+60x60 3600x340"
        ),
        _series("up", {"job": "attribution-collector", "instance": "collector:8888"}, "1x90 0x310"),
    ]
    query = 'attribution:unknown_check{installation="example-slurm", config="hourly"}'
    labels = {**SLURM, "reason": "collector_down", "last_known": "current", "last_result": "succeeded"}
    due = 'attribution:unknown_check_deadline_in_seconds{installation="example-slurm", config="hourly"}'
    due_labels = (
        'attribution:unknown_check_deadline_in_seconds{config="hourly", installation="example-slurm",'
        ' last_result="succeeded", path="production"}'
    )
    _run(
        tmp_path,
        rules,
        series,
        [],
        collector=False,
        exprs=[
            {
                "expr": query,
                "eval_time": "120m",
                "exp_samples": [{"labels": _labels(labels, "not_passed"), "value": 3600}],
            },
            {"expr": query, "eval_time": "200m", "exp_samples": [{"labels": _labels(labels, "passed"), "value": 8400}]},
            # Due in an hour at 120m; 20 minutes late at 200m.
            {"expr": due, "eval_time": "120m", "exp_samples": [{"labels": due_labels, "value": 3600}]},
            {"expr": due, "eval_time": "200m", "exp_samples": [{"labels": due_labels, "value": -1200}]},
            {"expr": "attribution:unknown_check_deadline_in_seconds", "eval_time": "80m", "exp_samples": []},
            {
                "expr": "attribution:monitoring_path_unknown_seconds",
                "eval_time": "120m",
                "exp_samples": [{"labels": "attribution:monitoring_path_unknown_seconds", "value": 1800}],
            },
            {"expr": "attribution:unknown_check", "eval_time": "80m", "exp_samples": []},
        ],
    )


def test_a_check_unknown_from_the_start_has_no_known_state_and_no_report(tmp_path, rules):
    query = 'attribution:unknown_check{installation="example-slurm", config="hourly"}'
    labels = {**SLURM, "reason": "collector_down", "last_known": "none", "last_result": "none"}
    _run(
        tmp_path,
        rules,
        [],
        [],
        collector=False,
        exprs=[
            {
                "expr": query,
                "eval_time": "30m",
                "exp_samples": [{"labels": _labels(labels, "passed"), "value": float("inf")}],
            }
        ],
    )


def test_an_unknown_check_keeps_the_result_of_its_latest_pass(tmp_path, rules):
    # A success at 30m, a failure at 60m, the collector down from 90m.
    finished = "attribution_pass_last_finished_timestamp_seconds"
    series = [
        _series(finished, {**SLURM, "status": "succeeded"}, "1800x400"),
        _series(finished, {**SLURM, "status": "failed"}, "_x60 3600x340"),
        _series("up", {"job": "attribution-collector", "instance": "collector:8888"}, "1x90 0x310"),
    ]
    labels = {**SLURM, "reason": "collector_down", "last_known": "current", "last_result": "failed"}
    _run(
        tmp_path,
        rules,
        series,
        [],
        collector=False,
        exprs=[
            {
                "expr": 'attribution:unknown_check{installation="example-slurm", config="hourly"}',
                "eval_time": "120m",
                "exp_samples": [{"labels": _labels(labels, "not_passed"), "value": 3600}],
            }
        ],
    )


def _labels(labels: dict[str, str], deadline: str) -> str:
    inner = ", ".join(f'{key}="{value}"' for key, value in sorted({**labels, "deadline": deadline}.items()))
    return f"attribution:unknown_check{{{inner}}}"


def test_monitoring_stack_problems_alert(tmp_path, rules):
    monitoring = {"job": "attribution-monitoring"}
    series = [
        _series("up", {**monitoring, "monitoring_component": "loki", "instance": "loki:3100"}, "0x30"),
        _series("up", {**monitoring, "monitoring_component": "grafana", "instance": "grafana:3000"}, "0x30"),
        _series("prometheus_config_last_reload_successful", {"job": "prometheus", "instance": "p"}, "0x30"),
        _series(
            "alertmanager_notifications_failed_total",
            {"integration": "webhook", "reason": "other", "job": "a"},
            "0+1x30",
        ),
        _series("otelcol_exporter_send_failed_log_records_total", {"exporter": "otlphttp/loki", "job": "c"}, "0+5x30"),
    ]

    def down(component, severity):
        return _global(
            "AttributionMonitoringDown",
            "monitoring-down",
            f"{component} of the monitoring stack cannot be scraped.",
            severity,
            {"monitoring_component": component},
            f"attribution:{component}:monitoring-down",
        )

    _run(
        tmp_path,
        rules,
        series,
        [
            {
                "eval_time": "10m",
                "alertname": "AttributionMonitoringDown",
                "exp_alerts": [down("grafana", "ticket"), down("loki", "page")],
            },
            {
                "eval_time": "10m",
                "alertname": "AttributionMonitoringConfigFailing",
                "exp_alerts": [
                    _global(
                        "AttributionMonitoringConfigFailing",
                        "monitoring-config-failing",
                        "prometheus failed to evaluate a rule or to load its rules or configuration; alerts that depend on it"
                        " can stay silent.",
                        "page",
                        {"job": "prometheus"},
                        "attribution:prometheus:monitoring-config-failing",
                    )
                ],
            },
            {
                "eval_time": "10m",
                "alertname": "AttributionNotificationsFailing",
                "exp_alerts": [
                    _global(
                        "AttributionNotificationsFailing",
                        "notifications-failing",
                        "Alertmanager failed to deliver notifications through webhook in the last 15 minutes.",
                        "page",
                        {"integration": "webhook"},
                        "attribution:webhook:notifications-failing",
                    )
                ],
            },
            {
                "eval_time": "10m",
                "alertname": "AttributionExportFailing",
                "exp_alerts": [
                    _described(
                        _global(
                            "AttributionExportFailing",
                            "export-failing",
                            "The collector failed to export records in the last 15 minutes.",
                            "page",
                            {"signal": "records"},
                            "attribution:records:export-failing",
                        ),
                        "",
                    )
                ],
            },
        ],
    )


def test_the_watchdog_always_fires(tmp_path, rules):
    watchdog = {
        "exp_labels": {"severity": "heartbeat"},
        "exp_annotations": {
            "summary": "Always firing while rules evaluate and notifications flow; its absence at the heartbeat"
            " receiver means the alert path itself is down.",
            "runbook_url": f"{RUNBOOKS}/watchdog.md",
            "dedup_key": "attribution:watchdog",
        },
    }
    _run(tmp_path, rules, [], [{"eval_time": "1m", "alertname": "AttributionWatchdog", "exp_alerts": [watchdog]}])


def test_every_dashboard_query_is_valid_promql(tmp_path):
    from attribution_blueprint.monitoring.dashboards import dashboards

    exprs = []
    for dashboard in dashboards().values():
        sources = [*dashboard["panels"], *dashboard["annotations"]["list"]]
        for item in sources:
            if item["datasource"]["type"] != "prometheus":
                continue
            for expr in [t["expr"] for t in item.get("targets", [])] or [item["expr"]]:
                exprs.append(
                    expr.replace("$__interval", "1m").replace("$installation", "a|b").replace("$consumer_group", ".*")
                )
    rules = {
        "groups": [
            {"name": "dashboards", "rules": [{"record": f"dashboard:q{i}", "expr": e} for i, e in enumerate(exprs)]}
        ]
    }
    path = tmp_path / "dashboards.yaml"
    path.write_text(yaml.safe_dump(rules))
    result = subprocess.run([PROMTOOL, "check", "rules", str(path)], capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr


def test_a_shared_service_that_is_not_ready_alerts_every_installation_that_uses_it(tmp_path, rules):
    # Scraped with the installation that hosts it as well: a named Service is judged as shared only, so no
    # installation gets two alerts for one Service.
    shared = {"job": "attribution-service", "installation": "example-slurm", "service": "shared-service"}

    def fired(installation: str, tier: str) -> dict:
        return {
            "exp_labels": {
                "severity": "page",
                "installation": installation,
                "service": "shared-service",
                "owner": "example-team",
                "tier": tier,
            },
            "exp_annotations": {
                "summary": "The Attribution Service shared-service, which several installations may share, of"
                f" {installation} answers but cannot attribute; its /readyz names the failing check.",
                "runbook_url": f"{RUNBOOKS}/service-not-ready.md",
                "dedup_key": f"attribution:{installation}:service-not-ready",
            },
        }

    test = {"eval_time": "30m", "alertname": "AttributionServiceNotReady"}
    ready = _series("nvidia_attribution_service_ready", shared, "1x60")
    _run(tmp_path, rules, [ready, _fresh_events()], [{**test, "exp_alerts": []}])
    not_ready = _series("nvidia_attribution_service_ready", shared, "0x60")
    _run(
        tmp_path,
        rules,
        [not_ready, _fresh_events()],
        [{**test, "exp_alerts": [fired("example-slurm", "M3"), fired("example-events", "M4")]}],
    )


@pytest.mark.parametrize(("bounds", "fires"), [(("7000", "7500"), False), (("8000", "9000"), True)])
def test_latency_counts_only_the_time_beyond_the_evidence_delay(tmp_path, rules, bounds, fires):
    """example-slurm expects 2 h beyond a 10-minute evidence delay: a 95th percentile of 7475 s is within it."""
    empty, full = bounds
    series = [
        _series("attribution_latency_seconds_bucket", {"installation": "example-slurm", "le": le}, values)
        for le, values in ((empty, "0x120"), (full, "0+10x120"), ("+Inf", "0+10x120"))
    ]
    alert = {
        "exp_labels": {"severity": "ticket", "installation": "example-slurm", "owner": "example-team", "tier": "M3"},
        "exp_annotations": {
            "summary": "Over the last window, 5% of results on example-slurm took more than the objective from job"
            " end to output, beyond the evidence delay the installation expects.",
            "runbook_url": f"{RUNBOOKS}/latency-above-objective.md",
            "dedup_key": "attribution:example-slurm:latency-above-objective",
        },
    }
    test = {
        "eval_time": "100m",
        "alertname": "AttributionLatencyAboveObjective",
        "exp_alerts": [alert] if fires else [],
    }
    _run(tmp_path, rules, [*series, _fresh_events()], [test])


def test_the_oldest_waiting_job_and_the_checks_whose_alerts_reach_no_one(tmp_path, rules):
    oldest = _series("attribution_contexts_oldest_pending_end_timestamp_seconds", SLURM, "60x20")
    finished = _series(
        "attribution_contexts_oldest_pending_end_timestamp_seconds",
        {**SLURM, "config": "ci-faults", "path": "test"},
        "0x20",
    )
    exprs = [
        {
            "expr": "attribution:oldest_pending_age_seconds",
            "eval_time": "10m",
            # 0 means nothing waits, so the finished pass of ci-faults shows no age.
            "exp_samples": [{"labels": _labels_of("attribution:oldest_pending_age_seconds", SLURM), "value": 540}],
        },
        {
            "expr": "attribution:muted_check",
            "eval_time": "10m",
            "exp_samples": [
                {
                    "labels": _labels_of(
                        "attribution:muted_check",
                        {
                            "installation": "example-slurm",
                            "path": "test",
                            "config": "ci-faults",
                            "reason": "alerts_none",
                        },
                    ),
                    "value": 1,
                },
                {
                    "labels": _labels_of(
                        "attribution:muted_check",
                        {"installation": "example-old", "config": "nightly", "reason": "retired"},
                    ),
                    "value": 1,
                },
            ],
        },
    ]
    _run(tmp_path, rules, [oldest, finished], [], exprs=exprs)


def test_a_check_in_maintenance_reaches_no_one_until_the_window_ends(tmp_path):
    expectations = Expectations.parse(
        {
            "installations": [
                {
                    "installation": "m",
                    "owner": "o",
                    "checks": [{"config": "c", "deadline": "1h"}],
                    "maintenance": [{"start": "1970-01-01T00:05:00Z", "end": "1970-01-01T00:15:00Z"}],
                }
            ]
        }
    )
    muted = _labels_of("attribution:muted_check", {"installation": "m", "config": "c", "reason": "maintenance"})
    exprs = [
        {"expr": "attribution:muted_check", "eval_time": "10m", "exp_samples": [{"labels": muted, "value": 1}]},
        {"expr": "attribution:muted_check", "eval_time": "20m", "exp_samples": []},
    ]
    _run(tmp_path, _rules_file(tmp_path, expectations), [], [], exprs=exprs)


def _labels_of(name: str, labels: dict[str, str]) -> str:
    inner = ", ".join(f'{key}="{value}"' for key, value in sorted(labels.items()))
    return f"{name}{{{inner}}}"


def test_one_isolated_drop_alerts_and_resolves_an_hour_later(tmp_path, rules):
    """A short run that drops records pushes one sample at exit; that alone fires the alert."""
    dropped = _series(
        "attribution_reporting_last_dropped_timestamp_seconds", {"job": "attribution-blueprint"}, "_x2 120 _x120"
    )
    alert = {
        "exp_labels": {"severity": "ticket"},
        "exp_annotations": {
            "summary": "Operational records were dropped 8m 0s ago; their history is incomplete.",
            "runbook_url": f"{RUNBOOKS}/reporting-dropped.md",
            "dedup_key": "attribution:reporting-dropped",
        },
    }
    tests = [
        {"eval_time": "10m", "alertname": "AttributionReportingDropped", "exp_alerts": [alert]},
        {"eval_time": "63m", "alertname": "AttributionReportingDropped", "exp_alerts": []},
    ]
    _run(tmp_path, rules, [dropped, _fresh_events()], tests)


def test_one_isolated_kafka_error_alerts_and_resolves_after_the_window(tmp_path, rules):
    """A short run that fails once pushes one sample of the last error's time; that alone raises the ticket."""
    labels = {"installation": "example-events", "consumer_group": "attribution-events", "topic": "jobs"}
    error = _series("attribution_kafka_consumer_last_error_timestamp_seconds", labels, "_x4 300 _x100")
    alert = {
        "exp_labels": {"severity": "ticket", "owner": "example-team", **labels},
        "exp_annotations": {
            "summary": "Consumer group attribution-events saw a poll or commit error on jobs 20m 0s ago.",
            "runbook_url": f"{RUNBOOKS}/kafka-errors.md",
            "dedup_key": "attribution:example-events:attribution-events:jobs:kafka-errors",
        },
    }
    tests = [
        {"eval_time": "25m", "alertname": "AttributionKafkaErrors", "exp_alerts": [alert]},
        {"eval_time": "40m", "alertname": "AttributionKafkaErrors", "exp_alerts": []},
    ]
    _run(tmp_path, rules, [error, _fresh_events()], tests)


def test_passes_of_a_check_the_expectations_do_not_list_raise_a_ticket_until_they_are_a_day_old(tmp_path, rules):
    """An unlisted installation, or an unlisted configuration of a listed one, is watched by no check."""
    stranger = {"installation": "example-unlisted", "config": "nightly"}
    renamed = {"installation": "example-slurm", "path": "production", "config": "renamed"}
    series = [
        _series("attribution_pass_last_finished_timestamp_seconds", {**SLURM, "status": "succeeded"}, "0+60x1500"),
        _series("attribution_pass_last_finished_timestamp_seconds", {**stranger, "status": "failed"}, "0+60x30"),
        _series("attribution_pass_last_finished_timestamp_seconds", {**renamed, "status": "skipped"}, "0+60x1500"),
        _series("attribution_pass_last_finished_timestamp_seconds", {**SLURM, "status": "skipped"}, "0+60x1500"),
        _series(
            "attribution_pass_last_finished_timestamp_seconds",
            {"installation": "example-events", "config": "events", "status": "succeeded"},
            "0+60x1500",
        ),
    ]

    def alert(labels: dict[str, str], dedup: str) -> dict:
        return {
            "exp_labels": {"severity": "ticket", **labels},
            "exp_annotations": {
                "summary": f"{labels['installation']} reports passes of {labels['config']}, which the expectations"
                " file does not list; no check watches them.",
                "runbook_url": f"{RUNBOOKS}/unexpected-reporter.md",
                "dedup_key": f"attribution:{dedup}:unexpected-reporter",
            },
        }

    tests = [
        {
            "eval_time": "1h",
            "alertname": "AttributionUnexpectedReporter",
            "exp_alerts": [
                alert(stranger, "example-unlisted::nightly"),
                alert(renamed, "example-slurm:production:renamed"),
            ],
        },
        # A pass more than a day old no longer counts, so a check removed from the expectations stops alerting.
        {
            "eval_time": "1d1h",
            "alertname": "AttributionUnexpectedReporter",
            "exp_alerts": [alert(renamed, "example-slurm:production:renamed")],
        },
    ]
    _run(tmp_path, rules, series, tests)


def test_a_service_that_restarts_repeatedly_raises_a_ticket_and_one_restart_does_not(tmp_path, rules):
    """Each restart gives the Service process a new start time; three in an hour is a crash loop, one a rollout."""
    looping = {"component": "attribution_service", "service": "shared-service", "instance": "svc-a:8000"}
    rolled = {"component": "attribution_service", "installation": "example-slurm", "instance": "svc-b:8000"}
    series = [
        _series("process_start_time_seconds", looping, "100x10 700x10 1300x10 1900x60"),
        _series("process_start_time_seconds", rolled, "100x10 700x80"),
        # Another program's restarts are not the Service's.
        _series("process_start_time_seconds", {"job": "attribution-collector"}, "100x10 700x10 1300x10 1900x60"),
        _fresh_events(),
    ]
    alert = {
        "exp_labels": {"severity": "ticket", "service": "shared-service"},
        "exp_annotations": {
            "summary": "The Attribution Service shared-service restarted 3 times in the last hour.",
            "runbook_url": f"{RUNBOOKS}/service-restarting.md",
            "dedup_key": "attribution::shared-service:service-restarting",
        },
    }
    tests = [
        {"eval_time": "32m", "alertname": "AttributionServiceRestarting", "exp_alerts": []},
        {"eval_time": "40m", "alertname": "AttributionServiceRestarting", "exp_alerts": [alert]},
        {"eval_time": "1h35m", "alertname": "AttributionServiceRestarting", "exp_alerts": []},
    ]
    restarts = [
        {"labels": 'attribution:service_restarts_last_hour{service="shared-service"}', "value": 3},
        {"labels": 'attribution:service_restarts_last_hour{installation="example-slurm"}', "value": 1},
    ]
    _run(
        tmp_path,
        rules,
        series,
        tests,
        exprs=[{"expr": "attribution:service_restarts_last_hour", "eval_time": "40m", "exp_samples": restarts}],
    )
