# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Check pass metrics. The session reader keeps the points of every test, so each test has its own installation."""

import time
from unittest.mock import DEFAULT, MagicMock

import pytest
from nvidia_attribution_client import IngestSummaryV2

from attribution_blueprint import cli, operational_metrics, reporting
from attribution_blueprint.connectors.attribution import ObservationRejectedError
from attribution_blueprint.connectors.execution_contexts import DiscoveryResult
from attribution_blueprint.operational_metrics import PassMetrics, RetainedGauge
from attribution_blueprint.operations import is_label
from attribution_blueprint.types import Source

from .test_orchestrator import _ingest_response, _make_ctx, _make_obs
from .test_reporting import (
    IDS,
    STATS,
    WINDOW,
    _break_reporting,
    _Clock,
    _configs,
    _http_error,
    _incomplete_discovery,
    _mixed_outcomes,
    _reporter,
    _slurm_pass,
    _StubbedRun,
    _tick,
    cli_env as cli_env,  # the fixture, imported under its own name so pytest finds it here
)

PASSES = "attribution.passes"
LAST_STARTED = "attribution.pass.last_started.timestamp"
LAST_FINISHED = "attribution.pass.last_finished.timestamp"
LAST_PROGRESS = "attribution.pass.last_progress.timestamp"
DISCOVERED = "attribution.contexts.discovered"
STARTED = "attribution.contexts.started"
FINISHED = "attribution.contexts.finished"
SUCCEEDED = "attribution.contexts.succeeded"
REMAINING = "attribution.contexts.remaining"
OLDEST = "attribution.contexts.oldest_remaining_age"
SKIPPED_EVENTS = "attribution.discovery.skipped_events"
RUNNING = "attribution.pass.running"
STAGE_DURATION = "attribution.stage.duration"
COLLECTIONS = "attribution.evidence.collections"
LAST_COLLECTED = "attribution.evidence.last_collected.timestamp"
INGESTIONS = "attribution.evidence.ingestions"
LAST_INGESTED = "attribution.evidence.last_ingested.timestamp"
OBSERVATIONS = "attribution.evidence.observations"
ENTRIES = "attribution.evidence.entries"
EVIDENCE_METRICS = {COLLECTIONS, LAST_COLLECTED, INGESTIONS, LAST_INGESTED, OBSERVATIONS, ENTRIES}
COUNT_METRICS = {"discovered": DISCOVERED, "started": STARTED, "succeeded": SUCCEEDED, "remaining": REMAINING}
SACCT_SECONDS = 0.1  # how long the stand-in sacct of a pass runs
VERDICT = {"verdict": {"attribution_outcome": "Fail User"}}
NONE_STARTED = {"started": 0, "attributed": 0, "succeeded": 0, "failed": 0, "conflicted": 0}
SKIPS = {"filtered": 1, "malformed": 2, "redeliveries": 3, "superseded": 4}


def _counts_shown(metric_points, installation: str) -> dict[str, float]:
    """Return the value of each count metric of ``installation`` by its count name, and of finished by outcome."""
    shown = {
        count: point.value
        for count, name in COUNT_METRICS.items()
        for point in metric_points(name, installation=installation)
    }
    return shown | {
        point.attributes["outcome"]: point.value for point in metric_points(FINISHED, installation=installation)
    }


def _stage_times(metric_points, installation: str) -> dict[str, tuple[int, float]]:
    """Return the number and the total seconds of the stage visits of ``installation``, by stage."""
    return {
        point.attributes["stage"]: (point.count, point.sum)
        for point in metric_points(STAGE_DURATION, installation=installation)
    }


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
        pytest.param("exit 0", "no-work", {"status": "no_work", "reason": "", "stage": ""}, id="no-matching-jobs"),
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
            _incomplete_discovery,
            "incomplete",
            {"status": "failed", "reason": "discovery_incomplete", "stage": "discover"},
            id="discovery-incomplete",
        ),
        pytest.param(
            {"p": IDS},
            _mixed_outcomes,
            "mixed",
            {"status": "partial", "reason": "contexts_failed", "stage": ""},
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


def test_a_pass_whose_heartbeat_thread_cannot_start_still_sets_its_start_time(cli_env, metric_points, tmp_path, mocker):
    mocker.patch.object(reporting._Heartbeat, "start", side_effect=RuntimeError("no thread"))

    _slurm_pass(tmp_path, "exit 0", section='[reporting]\ninstallation_id = "no-thread"')

    assert len(metric_points(LAST_STARTED, installation="no-thread")) == 1


def test_pass_metrics_carry_only_bounded_labels_and_no_identifier_or_unlabelled_configuration_name(
    cli_env, reader, tmp_path, mocker
):
    section = '[reporting]\ninstallation_id = "labels"\npath = "test"'
    cli.main(_StubbedRun(mocker, tmp_path / "configs", {"nightly run": WINDOW}, section, {}).argv)

    labelled = _labelled(reader, "labels")
    names, keys = {name for name, _ in labelled}, {key for _, attributes in labelled for key in attributes}
    assert names == {
        PASSES,
        LAST_STARTED,
        LAST_FINISHED,
        LAST_PROGRESS,
        DISCOVERED,
        STARTED,
        FINISHED,
        SUCCEEDED,
        REMAINING,
        RUNNING,
        STAGE_DURATION,
        *EVIDENCE_METRICS,
    }
    assert keys == {"installation", "config", "evidence_source", "status", "reason", "outcome", "stage"}
    assert {attributes["config"] for _, attributes in labelled} == {""}
    unlabelled = {
        (key, value) for _, attributes in labelled for key, value in attributes.items() if not is_label(value)
    }
    assert unlabelled == {("config", ""), ("reason", ""), ("stage", "")}  # the records of the pass have none of them


def test_passes_whose_records_cannot_be_built_set_no_pass_metric(cli_env, reader, tmp_path, mocker):
    _break_reporting(mocker)
    section = '[reporting]\ninstallation_id = "unbuilt"'
    discovery_raises = {"eca.discover_by_time_range.side_effect": RuntimeError("sacct failed")}

    cli.main(_StubbedRun(mocker, tmp_path / "configs", {"a": WINDOW, "b": WINDOW}, section, discovery_raises).argv)

    assert _labelled(reader, "unbuilt") == []


def test_a_configuration_that_never_ran_is_counted_skipped_and_moves_no_time(cli_env, metric_points, tmp_path, mocker):
    section = '[reporting]\ninstallation_id = "never-ran"'
    discovery_raises = {"eca.discover_by_time_range.side_effect": RuntimeError("sacct failed")}
    run = _StubbedRun(mocker, tmp_path / "configs", {"a": WINDOW, "b": WINDOW}, section, discovery_raises)

    assert cli.main(run.argv) == 1

    never_ran = {"installation": "never-ran", "config": "b"}
    [skipped] = metric_points(PASSES, **never_ran)
    assert (skipped.attributes, skipped.value) == (
        {"installation": "never-ran", "config": "b", "status": "skipped", "reason": "", "stage": ""},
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
    cli.main(_StubbedRun(mocker, tmp_path / "second", {"p": WINDOW}, section, _incomplete_discovery()).argv)

    [started] = metric_points(LAST_STARTED, installation="two-passes")
    [succeeded] = metric_points(LAST_FINISHED, installation="two-passes", status="succeeded")
    [failed] = metric_points(LAST_FINISHED, installation="two-passes", status="failed")
    assert succeeded.value <= between <= started.value <= failed.value


def test_mid_pass_the_metrics_show_ten_discovered_four_attributed_one_failed_and_five_remaining(
    cli_env, metric_points, tmp_path, mocker
):
    section = '[reporting]\ninstallation_id = "ten"'
    contexts = [_make_ctx(str(number)) for number in range(1, 11)]
    contexts[1]["state"] = "FAILED"  # a training job that failed, which can still be attributed
    shown = []

    def collect(_ctx: dict) -> object:
        shown.append(_counts_shown(metric_points, "ten"))
        return DEFAULT

    settings = {
        "eca.discover_by_time_range.return_value": DiscoveryResult(contexts),
        "collector.collect.side_effect": collect,
        "attribution.get_attribution.side_effect": [VERDICT, VERDICT, None, *[VERDICT] * 7],  # the third has none
        "output.write.side_effect": [None, None, OSError("disk full"), *[None] * 6],  # the fourth reaches no output
    }
    cli.main(_StubbedRun(mocker, tmp_path / "configs", {"p": WINDOW}, section, settings).argv)

    assert shown[5] == {  # while the sixth is collected
        "discovered": 10,
        "started": 6,
        "attributed": 4,
        "failed": 1,
        "conflicted": 0,
        "succeeded": 3,
        "remaining": 5,
    }


def test_executions_of_an_incomplete_discovery_are_counted_while_discovered_and_remaining_have_no_series(
    cli_env, metric_points, tmp_path, mocker
):
    section = '[reporting]\ninstallation_id = "incomplete-work"'
    settings = {
        "eca.discover_by_time_range.return_value": DiscoveryResult([_make_ctx("1"), _make_ctx("2")], incomplete=True)
    }
    cli.main(_StubbedRun(mocker, tmp_path / "configs", {"p": WINDOW}, section, settings).argv)

    shown = _counts_shown(metric_points, "incomplete-work")
    assert shown == {**NONE_STARTED, "started": 2, "attributed": 2, "succeeded": 2}


def test_a_pass_whose_discovery_returns_nothing_shows_0_discovered_and_0_remaining(
    cli_env, metric_points, tmp_path, mocker
):
    section = '[reporting]\ninstallation_id = "nothing-found"'
    settings = {"eca.discover_by_time_range.return_value": DiscoveryResult([])}
    cli.main(_StubbedRun(mocker, tmp_path / "configs", {"p": WINDOW}, section, settings).argv)

    assert _counts_shown(metric_points, "nothing-found") == {**NONE_STARTED, "discovered": 0, "remaining": 0}


def test_the_oldest_remaining_age_is_the_time_since_discovery_returned_while_work_remains_under_the_pass_labels(
    metric_points, mocker
):
    clock = mocker.patch.object(operational_metrics, "monotonic", return_value=90.0)
    pass_metrics = PassMetrics(installation="oldest-age", config="p")
    pass_metrics.started()
    clock.return_value = 100.0
    pass_metrics.progressed({**NONE_STARTED, "discovered": 3}, 1000.0)
    clock.return_value = 130.0
    [discovery_returned] = metric_points(OLDEST, installation="oldest-age")
    clock.return_value = 150.0
    pass_metrics.progressed({**NONE_STARTED, "discovered": 3, "started": 1, "attributed": 1, "succeeded": 1}, 1010.0)
    clock.return_value = 160.0
    [one_finished] = metric_points(OLDEST, installation="oldest-age")

    assert (discovery_returned.value, one_finished.value, one_finished.attributes) == (
        30.0,
        60.0,
        {"installation": "oldest-age", "config": "p"},
    )


def test_the_oldest_remaining_age_has_no_value_once_nothing_remains(metric_points):
    pass_metrics = PassMetrics(installation="all-finished", config="p")
    pass_metrics.started()
    pass_metrics.progressed({**NONE_STARTED, "discovered": 2}, 1000.0)
    all_finished = {**NONE_STARTED, "discovered": 2, "started": 2, "attributed": 1, "succeeded": 1, "conflicted": 1}
    pass_metrics.progressed(all_finished, 1001.0)

    [remaining] = metric_points(REMAINING, installation="all-finished")
    assert (remaining.value, metric_points(OLDEST, installation="all-finished")) == (0, [])


def test_a_pass_that_ends_with_work_left_shows_it_as_remaining_with_no_oldest_remaining_age(metric_points, tmp_path):
    stats = {"attempted": 3, "started": 0, "attributed": 0, "succeeded": 0, "failed": 0, "conflicted": 0}
    reporter = _reporter(tmp_path / "records.jsonl", "work-left")
    reporter.discovered(stats, incomplete=False)
    stats.update(started=2, attributed=1, succeeded=1)  # two started and one finished, with no progress reported

    reporter.pass_finished(stats, error=KeyboardInterrupt())

    [remaining] = metric_points(REMAINING, installation="work-left")
    assert (remaining.value, metric_points(OLDEST, installation="work-left")) == (2, [])


def test_progress_time_is_the_instant_of_the_last_progress_by_the_clock_of_the_records(metric_points, tmp_path, mocker):
    _tick(mocker)
    reporter = _reporter(tmp_path / "records.jsonl", "progress-time")

    reporter.discovered(STATS, incomplete=False)
    [discovery_returned] = metric_points(LAST_PROGRESS, installation="progress-time")
    reporter.context_started(_make_ctx("1"))
    [execution_started] = metric_points(LAST_PROGRESS, installation="progress-time")
    reporter.context_finished("attributed")
    [execution_finished] = metric_points(LAST_PROGRESS, installation="progress-time")

    assert [discovery_returned.value, execution_started.value, execution_finished.value] == [
        1794297600.0,  # 2026-11-10T08:00:00Z, the progress_at of the heartbeat written when discovery returns
        1794297601.0,
        1794297602.0,
    ]


def test_progress_time_stays_put_across_heartbeats_metric_collections_and_the_end_of_the_pass(
    metric_points, tmp_path, mocker
):
    _tick(mocker)
    reporter = _reporter(tmp_path / "records.jsonl", "no-progress")

    reporter.discovered(STATS, incomplete=False)
    first = metric_points(LAST_PROGRESS, installation="no-progress")
    reporter.beat()
    reporter.beat()
    second = metric_points(LAST_PROGRESS, installation="no-progress")
    third = metric_points(LAST_PROGRESS, installation="no-progress")
    reporter.pass_finished(STATS)
    ended = metric_points(LAST_PROGRESS, installation="no-progress")

    assert [point.value for point in first + second + third + ended] == [1794297600.0] * 4


def test_while_an_execution_is_collected_last_progress_is_its_start_and_the_age_counts_from_when_discovery_returned(
    cli_env, metric_points, tmp_path, mocker
):
    _tick(mocker)
    clock = mocker.patch.object(operational_metrics, "monotonic", return_value=100.0)  # when discovery returns
    shown = []

    def collect(_ctx: dict) -> object:
        clock.return_value = 130.0
        shown.extend(metric_points(name, installation="collecting") for name in (LAST_PROGRESS, OLDEST))
        return DEFAULT

    section = '[reporting]\ninstallation_id = "collecting"'
    settings = {"collector.collect.side_effect": collect}
    cli.main(_StubbedRun(mocker, tmp_path / "configs", {"p": WINDOW}, section, settings).argv)

    [[progress], [age]] = shown
    assert (progress.value, age.value) == (1794297601.0, 30.0)  # 2026-11-10T08:00:01Z, when the execution started


def test_a_pass_shows_counts_of_0_and_none_of_an_earlier_passes_values_under_the_same_labels_while_it_discovers(
    cli_env, reader, metric_points, tmp_path, mocker
):
    section = '[reporting]\ninstallation_id = "same-labels"'
    discoveries = MagicMock(
        side_effect=[DiscoveryResult([_make_ctx("1"), _make_ctx("2")]), RuntimeError("sacct failed")]
    )
    shown = []

    def discover(*args: object) -> object:
        shown.append(
            (_counts_shown(metric_points, "same-labels"), {name for name, _ in _labelled(reader, "same-labels")})
        )
        return discoveries(*args)

    settings = {
        "eca.discover_by_time_range.side_effect": discover,
        "eca.last_discovery_stats": SKIPS,
    }
    run = _StubbedRun(mocker, tmp_path / "first", {"p": WINDOW}, section, settings)
    cli.main([*run.argv, *_configs(tmp_path / "second", {"p": WINDOW}, section)])

    assert shown[1] == (  # while the second pass of p discovers
        NONE_STARTED,
        {PASSES, LAST_STARTED, LAST_FINISHED, STARTED, FINISHED, SUCCEEDED, RUNNING, STAGE_DURATION, *EVIDENCE_METRICS},
    )


def test_a_pass_shows_no_oldest_remaining_age_of_an_earlier_pass_whose_end_was_not_reported(metric_points):
    earlier = PassMetrics(installation="unreported-end", config="p")
    earlier.started()
    earlier.progressed({**NONE_STARTED, "discovered": 1}, 1000.0)  # its pass_finished record is never built
    PassMetrics(installation="unreported-end", config="p").started()

    assert metric_points(OLDEST, installation="unreported-end") == []


def test_a_pass_shows_each_reason_of_the_events_that_its_discovery_skipped_with_its_count_under_only_its_labels(
    cli_env, metric_points, tmp_path, mocker
):
    section = '[reporting]\ninstallation_id = "skips"'
    settings = {
        "eca.last_discovery_stats": SKIPS,
        # The discovery of q raises, so its pass_finished record gives each skip reason as null, and q shows none.
        "eca.discover_by_time_range.side_effect": [DiscoveryResult([_make_ctx("1")]), RuntimeError("sacct failed")],
    }
    cli.main(_StubbedRun(mocker, tmp_path / "configs", {"p": WINDOW, "q": WINDOW}, section, settings).argv)

    shown = {
        point.attributes["reason"]: point.value
        for point in metric_points(SKIPPED_EVENTS, installation="skips", config="p")
    }
    assert shown == {"filtered": 1, "malformed": 2, "redeliveries": 3, "superseded": 4}
    assert metric_points(SKIPPED_EVENTS, installation="skips", config="q") == []
    labels = {frozenset(point.attributes) for point in metric_points(SKIPPED_EVENTS, installation="skips")}
    assert labels == {frozenset({"installation", "config", "reason"})}


def test_a_running_pass_shows_1_for_the_stage_it_is_in_and_0_for_the_others_and_0_for_all_once_it_ends(
    cli_env, metric_points, tmp_path, mocker
):
    shown = []

    def snapshot(*_args: object) -> object:
        shown.append(
            {point.attributes["stage"]: point.value for point in metric_points(RUNNING, installation="stages")}
        )
        return DEFAULT

    section = '[reporting]\ninstallation_id = "stages"'
    settings = {
        "eca.discover_by_time_range.return_value": DiscoveryResult([_make_ctx("1"), _make_ctx("2")]),
        "eca.discover_by_time_range.side_effect": snapshot,
        "collector.collect.side_effect": snapshot,
        "attribution.get_attribution.side_effect": [VERDICT, None],  # the second gets no verdict and ends in attribute
        "attribution.delete_attributor.side_effect": snapshot,
        "output.write.side_effect": snapshot,
        "output.close.side_effect": snapshot,
    }
    cli.main(_StubbedRun(mocker, tmp_path / "configs", {"p": WINDOW}, section, settings).argv)
    snapshot()

    assert shown == [
        {"discover": 1, "collect": 0, "attribute": 0, "output": 0},
        {"discover": 0, "collect": 1, "attribute": 0, "output": 0},  # the first execution
        {"discover": 0, "collect": 0, "attribute": 1, "output": 0},
        {"discover": 0, "collect": 0, "attribute": 0, "output": 1},
        {"discover": 0, "collect": 1, "attribute": 0, "output": 0},  # the second execution
        {"discover": 0, "collect": 0, "attribute": 1, "output": 0},
        {"discover": 0, "collect": 0, "attribute": 0, "output": 1},  # while the pass closes its outputs
        {"discover": 0, "collect": 0, "attribute": 0, "output": 0},  # after the pass ended
    ]


def test_each_stage_an_execution_entered_and_each_discovery_are_timed_with_the_milliseconds_of_the_records(
    cli_env, metric_points, tmp_path, mocker
):
    clock = _Clock(mocker)
    timed = {
        "eca.discover_by_time_range.return_value": DiscoveryResult([_make_ctx("1"), _make_ctx("2")]),
        "eca.discover_by_time_range.side_effect": clock.advance(5_000),
        "collector.collect.side_effect": clock.advance(30_000),
        "attribution.get_attribution.side_effect": [VERDICT, None],  # the second gets no verdict and ends in attribute
        "attribution.delete_attributor.side_effect": clock.advance(20_000),
        "output.write.side_effect": clock.advance(10_000),
        "output.close.side_effect": clock.advance(40_000),  # in the output stage of the pass, not of an execution
    }
    section = '[reporting]\ninstallation_id = "stage-times"'
    cli.main(_StubbedRun(mocker, tmp_path / "configs", {"p": WINDOW}, section, timed).argv)

    assert _stage_times(metric_points, "stage-times") == {
        "discover": (1, pytest.approx(0.005)),
        "collect": (2, pytest.approx(0.06)),
        "attribute": (2, pytest.approx(0.04)),
        "output": (1, pytest.approx(0.01)),
    }


def test_a_pass_whose_discovery_raised_still_times_its_discovery(cli_env, metric_points, tmp_path, mocker):
    advance = _Clock(mocker).advance(5_000)

    def discovery_fails(*args: object) -> object:
        advance(*args)
        raise RuntimeError("sacct failed")

    section = '[reporting]\ninstallation_id = "discovery-timed"'
    settings = {"eca.discover_by_time_range.side_effect": discovery_fails}
    cli.main(_StubbedRun(mocker, tmp_path / "configs", {"p": WINDOW}, section, settings).argv)

    assert _stage_times(metric_points, "discovery-timed") == {"discover": (1, pytest.approx(0.005))}


def test_an_execution_whose_records_cannot_be_built_times_no_stage(cli_env, metric_points, tmp_path, mocker):
    _break_reporting(mocker)
    section = '[reporting]\ninstallation_id = "unbuilt-stages"'
    cli.main(_StubbedRun(mocker, tmp_path / "configs", {"p": WINDOW}, section, {}).argv)

    assert metric_points(STAGE_DURATION, installation="unbuilt-stages") == []


def test_stage_visits_are_counted_in_buckets_from_a_tenth_of_a_second_to_an_hour(metric_points):
    PassMetrics(installation="stage-buckets", config="p").timed({"collect": 4200})

    [collected] = metric_points(STAGE_DURATION, installation="stage-buckets")
    assert collected.explicit_bounds == (0.1, 0.5, 1, 2.5, 5, 10, 30, 60, 120, 300, 600, 1800, 3600)


@pytest.mark.parametrize(
    ("installation", "settings", "status", "reason"),
    [
        pytest.param("collect-ok", {}, "ok", "", id="no-reason"),
        pytest.param(
            "collect-unavailable",
            {"collector.collect.side_effect": _http_error(503)},
            "collection_failed",
            "unavailable",
            id="reason",
        ),
    ],
)
def test_each_collection_is_counted_under_its_evidence_source_status_and_reason_and_sets_when_it_ended(
    cli_env, metric_points, tmp_path, mocker, installation, settings, status, reason
):
    section = f'[reporting]\ninstallation_id = "{installation}"'
    before = time.time()
    cli.main(_StubbedRun(mocker, tmp_path / "configs", {"p": WINDOW}, section, settings).argv)
    after = time.time()

    [collections] = metric_points(COLLECTIONS, installation=installation)
    [last] = metric_points(LAST_COLLECTED, installation=installation)
    labels = {"installation": installation, "config": "p", "evidence_source": "applog", "status": status}
    assert (collections.attributes, collections.value, last.attributes) == ({**labels, "reason": reason}, 1, labels)
    assert before <= last.value <= after


@pytest.mark.parametrize(
    ("installation", "settings", "status", "observations", "entries"),
    [
        pytest.param(
            "ingest-partial",
            {
                "collector.collect.return_value": [_make_obs(Source.APPLOG), _make_obs(Source.APPLOG)],
                "attribution.ingest_observation.side_effect": [
                    _ingest_response(IngestSummaryV2(accepted=3, dropped={"pre_filtered": 2, "outside_window": 1})),
                    ObservationRejectedError(422),
                ],
            },
            "partial",
            {"answered": 1, "invalid": 0, "rejected": 1, "duplicate": 0, "uncertain": 0},
            {"accepted": 3, "filtered": 2, "dropped": 1},
            id="one-answered-and-one-rejected",
        ),
        pytest.param(
            "ingest-uncertain",
            {"attribution.ingest_observation.side_effect": RuntimeError("HTTP 503 Service Unavailable")},
            "failed",
            {"answered": 0, "invalid": 0, "rejected": 0, "duplicate": 0, "uncertain": 1},
            {},
            id="null-entry-counts-add-no-entries",
        ),
        pytest.param(
            "ingest-not-sent",
            {"attribution.create_attributor.side_effect": TimeoutError("service timed out")},
            "not_sent",
            {"not_sent": 1},
            {"accepted": 0, "filtered": 0, "dropped": 0},
            id="session-never-opened",
        ),
    ],
)
def test_each_ingestion_is_counted_by_status_and_its_observations_and_entries_by_what_became_of_them(
    cli_env, metric_points, tmp_path, mocker, installation, settings, status, observations, entries
):
    section = f'[reporting]\ninstallation_id = "{installation}"'
    before = time.time()
    cli.main(_StubbedRun(mocker, tmp_path / "configs", {"p": WINDOW}, section, settings).argv)
    after = time.time()

    source = {"installation": installation, "config": "p", "evidence_source": "applog"}
    [ingestions] = metric_points(INGESTIONS, **source)
    [last] = metric_points(LAST_INGESTED, **source)
    assert (
        (ingestions.attributes["status"], ingestions.value, last.attributes["status"]),
        {point.attributes["outcome"]: point.value for point in metric_points(OBSERVATIONS, **source)},
        {point.attributes["outcome"]: point.value for point in metric_points(ENTRIES, **source)},
    ) == ((status, 1, status), observations, entries)
    assert before <= last.value <= after
