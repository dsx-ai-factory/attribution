# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Check pass metrics. The session reader keeps the points of every test, so each test has its own installation."""

import time

import pytest

from attribution_blueprint import cli
from attribution_blueprint.operational_metrics import RetainedGauge
from attribution_blueprint.operations import is_label

from .test_orchestrator import _make_ctx
from .test_reporting import (
    IDS,
    METRICS_FAILED,
    NO_CONFIG_WARNING,
    WINDOW,
    _break_metrics,
    _break_reporting,
    _mixed_outcomes,
    _slurm_pass,
    _StubbedRun,
    cli_env as cli_env,  # the fixture, imported under its own name so pytest finds it here
)

PASSES = "attribution.passes"
LAST_STARTED = "attribution.pass.last_started.timestamp"
LAST_FINISHED = "attribution.pass.last_finished.timestamp"
SACCT_SECONDS = 0.1  # how long the stand-in sacct of a pass runs


def _labelled(reader, installation: str) -> list[tuple[str, dict]]:
    """Return the metric name and attributes of every point whose installation is ``installation``."""
    return [
        (metric.name, dict(point.attributes))
        for resource in reader.get_metrics_data().resource_metrics
        for scope in resource.scope_metrics
        for metric in scope.metrics
        for point in metric.data.data_points
        if point.attributes.get("installation") == installation
    ]


@pytest.mark.parametrize(
    ("sacct", "installation", "ended"),
    [
        pytest.param(
            "exit 0", "no-work", {"status": "no_work", "reason": "none", "stage": "none"}, id="no-matching-jobs"
        ),
        pytest.param(
            None, "no-sacct", {"status": "failed", "reason": "missing_file", "stage": "discover"}, id="sacct-missing"
        ),
    ],
)
def test_each_discovery_outcome_is_counted_once_under_the_status_reason_and_stage_of_its_pass_record(
    cli_env, metric_points, tmp_path, sacct, installation, ended
):
    _slurm_pass(tmp_path, sacct, section=f'[reporting]\ninstallation_id = "{installation}"')

    assert [point.value for point in metric_points(PASSES, installation=installation, config="p", **ended)] == [1]


@pytest.mark.parametrize(
    ("configs", "settings", "installation", "ended"),
    [
        pytest.param(
            {"p": WINDOW},
            lambda: {"eca.discovery_incomplete": True},
            "incomplete",
            {"status": "failed", "reason": "discovery_incomplete", "stage": "discover"},
            id="discovery-incomplete",
        ),
        pytest.param(
            {"p": IDS},
            _mixed_outcomes,
            "mixed",
            {"status": "partial", "reason": "contexts_failed", "stage": "none"},
            id="mixed-outcomes",
        ),
    ],
)
def test_incomplete_discovery_and_mixed_outcomes_are_counted_once_under_the_status_reason_and_stage_of_the_pass(
    cli_env, metric_points, tmp_path, mocker, configs, settings, installation, ended
):
    section = f'[reporting]\ninstallation_id = "{installation}"'
    cli.main(_StubbedRun(mocker, tmp_path / "configs", configs, section, settings()).argv)

    assert [point.value for point in metric_points(PASSES, installation=installation, config="p", **ended)] == [1]


def test_a_pass_sets_when_it_last_started_and_when_it_last_ended_under_its_status(cli_env, metric_points, tmp_path):
    before = time.time()
    _slurm_pass(tmp_path, f"sleep {SACCT_SECONDS}", section='[reporting]\ninstallation_id = "times"')
    after = time.time()

    [started] = metric_points(LAST_STARTED, installation="times")
    [finished] = metric_points(LAST_FINISHED, installation="times")
    assert (started.attributes, finished.attributes) == (
        {"installation": "times", "config": "p"},
        {"installation": "times", "config": "p", "status": "no_work"},
    )
    assert before <= started.value
    assert started.value + SACCT_SECONDS <= finished.value <= after  # the start is set before discovery, the end after


def test_pass_metrics_carry_only_bounded_labels_and_no_identifier_or_unlabelled_configuration_name(
    cli_env, reader, tmp_path, mocker
):
    section = '[reporting]\ninstallation_id = "labels"\npath = "test"'
    cli.main(_StubbedRun(mocker, tmp_path / "configs", {"nightly run": WINDOW}, section, {}).argv)

    labelled = _labelled(reader, "labels")
    assert {name for name, _ in labelled} == {PASSES, LAST_STARTED, LAST_FINISHED}
    keys = {key for _, attributes in labelled for key in attributes}
    assert keys == {"installation", "config", "status", "reason", "stage"}
    assert {attributes["config"] for _, attributes in labelled} == {""}
    assert all(is_label(value) for _, attributes in labelled for key, value in attributes.items() if key != "config")


def test_passes_whose_records_cannot_be_built_set_no_pass_metric(cli_env, reader, tmp_path, mocker):
    _break_reporting(mocker)
    section = '[reporting]\ninstallation_id = "unbuilt"'
    discovery_raises = {"eca.discover_by_time_range.side_effect": RuntimeError("sacct failed")}

    cli.main(_StubbedRun(mocker, tmp_path / "configs", {"a": WINDOW, "b": WINDOW}, section, discovery_raises).argv)

    assert _labelled(reader, "unbuilt") == []


def test_only_the_first_metrics_failure_of_each_pass_is_warned_by_its_class_and_config(cli_env, tmp_path, mocker):
    _break_metrics(mocker)  # fails for a and b, and when the configuration that never runs is counted
    section = '[reporting]\ninstallation_id = "warned"'
    then_discovery_raises = {"eca.discover_by_time_range.side_effect": [[_make_ctx("1")], RuntimeError("sacct failed")]}
    configs = {"a": WINDOW, "b": WINDOW, "never ran": WINDOW}  # the last name is not a label

    cli.main(_StubbedRun(mocker, tmp_path / "configs", configs, section, then_discovery_raises).argv)

    assert cli_env.warnings == [
        METRICS_FAILED + "RuntimeError (config: a)",
        METRICS_FAILED + "RuntimeError (config: b)",
        NO_CONFIG_WARNING,
        METRICS_FAILED + "RuntimeError (config: none)",
    ]
    assert not cli_env.mention("metrics bug")


def test_a_configuration_that_never_ran_is_counted_skipped_and_moves_no_time(cli_env, metric_points, tmp_path, mocker):
    section = '[reporting]\ninstallation_id = "never-ran"'
    discovery_raises = {"eca.discover_by_time_range.side_effect": RuntimeError("sacct failed")}
    run = _StubbedRun(mocker, tmp_path / "configs", {"a": WINDOW, "b": WINDOW}, section, discovery_raises)

    assert cli.main(run.argv) == 1

    never_ran = {"installation": "never-ran", "config": "b"}
    [skipped] = metric_points(PASSES, **never_ran)
    assert (skipped.attributes, skipped.value) == (
        {"installation": "never-ran", "config": "b", "status": "skipped", "reason": "none", "stage": "none"},
        1,
    )
    assert (metric_points(LAST_STARTED, **never_ran), metric_points(LAST_FINISHED, **never_ran)) == ([], [])


def test_a_retained_gauge_has_no_point_before_a_value_is_set():
    assert RetainedGauge("test.retained", unit="1", description="Test.")._observe(None) == []


def test_two_passes_with_different_statuses_keep_the_end_time_of_each_status_and_the_start_time_of_the_second(
    cli_env, metric_points, tmp_path, mocker
):
    section = '[reporting]\ninstallation_id = "two-passes"'
    cli.main(_StubbedRun(mocker, tmp_path / "first", {"p": WINDOW}, section, {}).argv)
    between = time.time()
    cli.main(_StubbedRun(mocker, tmp_path / "second", {"p": WINDOW}, section, {"eca.discovery_incomplete": True}).argv)

    [started] = metric_points(LAST_STARTED, installation="two-passes")
    [succeeded] = metric_points(LAST_FINISHED, installation="two-passes", status="succeeded")
    [failed] = metric_points(LAST_FINISHED, installation="two-passes", status="failed")
    assert succeeded.value <= between <= started.value <= failed.value
