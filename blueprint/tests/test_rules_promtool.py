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
    path = tmp_path / "rules.yaml"
    path.write_text(yaml.safe_dump(RuleRenderer(Expectations.load(EXAMPLE), RUNBOOKS).prometheus()))
    return path


def _series(name: str, labels: dict[str, str], values: str) -> dict[str, str]:
    inner = ", ".join(f'{key}="{value}"' for key, value in labels.items())
    return {"series": f"{name}{{{inner}}}", "values": values}


def _alert(name: str, slug: str, summary: str, labels: dict[str, str], dedup: str) -> dict:
    return {
        "exp_labels": {"severity": labels.pop("severity"), **labels},
        "exp_annotations": {"summary": summary, "runbook_url": f"{RUNBOOKS}/{slug}.md", "dedup_key": dedup},
    }


def _run(tmp_path, rules, series, tests):
    test_file = tmp_path / "test.yaml"
    test_file.write_text(
        yaml.safe_dump(
            {
                "rule_files": [str(rules)],
                "evaluation_interval": "1m",
                "tests": [{"interval": "1m", "input_series": series, "alert_rule_test": tests}],
            },
            sort_keys=False,
        )
    )
    result = subprocess.run([PROMTOOL, "test", "rules", str(test_file)], capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr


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


def test_promtool_accepts_every_rendered_rule(rules):
    result = subprocess.run([PROMTOOL, "check", "rules", str(rules)], capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "SUCCESS" in result.stdout
