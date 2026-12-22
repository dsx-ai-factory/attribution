# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Exercise the polling contract without a scheduler, network or wall-clock sleeps."""

from datetime import UTC, datetime, timedelta
from threading import Event
from unittest.mock import Mock, call, patch
from zoneinfo import ZoneInfo

import pytest

from attribution_blueprint.polling import DiscoveryBatch, Poller, PollingSource

START = datetime(2026, 1, 1, tzinfo=UTC)
INTERVAL = timedelta(seconds=30)
FIRST = START + INTERVAL
SECOND = FIRST + INTERVAL
EMPTY = DiscoveryBatch((), (), complete=True)
LIVE = DiscoveryBatch((), ("active",), complete=True)
CLOSED = DiscoveryBatch(("ended",), (), complete=True)


def test_commits_observations_and_empty_scans_before_advancing() -> None:
    source = Mock(spec=PollingSource)
    source.scan.side_effect = [LIVE, EMPTY, CLOSED]
    commit = Mock()
    poller = Poller(source=source, commit=commit, start=START, interval=INTERVAL)
    third = SECOND + INTERVAL
    for end in (FIRST, SECOND, third):
        poller.poll_once(end)
        assert poller.checkpoint == end
    assert source.scan.call_args_list == [call(START, FIRST), call(FIRST, SECOND), call(SECOND, third)]
    assert commit.call_args_list == [call(LIVE, FIRST), call(EMPTY, SECOND), call(CLOSED, third)]


def test_resume_applies_overlap_without_reading_before_start() -> None:
    source = Mock(spec=PollingSource)
    source.scan.return_value = EMPTY
    poller = Poller(
        source=source, commit=Mock(), start=START, checkpoint=FIRST, interval=INTERVAL, overlap=timedelta(seconds=40)
    )
    poller.poll_once(SECOND)
    poller.poll_once(SECOND + INTERVAL)
    assert source.scan.call_args_list == [
        call(START, SECOND),
        call(SECOND - timedelta(seconds=40), SECOND + INTERVAL),
    ]


def test_clock_rollback_or_unchanged_time_does_not_reopen_a_window() -> None:
    source = Mock(spec=PollingSource)
    commit = Mock()
    poller = Poller(source=source, commit=commit, start=START, checkpoint=FIRST, interval=INTERVAL, overlap=INTERVAL)
    poller.poll_once(START)
    poller.poll_once(FIRST)
    source.scan.assert_not_called()
    commit.assert_not_called()
    assert poller.checkpoint == FIRST


def test_dst_fall_back_uses_elapsed_time_and_utc_checkpoints() -> None:
    zone = ZoneInfo("America/New_York")
    start = datetime(2026, 11, 1, 1, 45, tzinfo=zone)
    end = datetime(2026, 11, 1, 1, 15, tzinfo=zone, fold=1)
    source = Mock(spec=PollingSource)
    source.scan.return_value = CLOSED
    poller = Poller(source=source, commit=Mock(), start=start, interval=INTERVAL)
    poller.poll_once(end)
    source.scan.assert_called_once_with(start.astimezone(UTC), end.astimezone(UTC))
    assert poller.checkpoint.tzinfo is UTC


def test_partial_history_keeps_observations_and_retries_the_uncovered_range() -> None:
    partial = DiscoveryBatch(("ended",), ("active",), complete=False)
    source = Mock(spec=PollingSource)
    source.scan.side_effect = [partial, CLOSED]
    commit = Mock()
    poller = Poller(source=source, commit=commit, start=START, interval=INTERVAL)
    poller.poll_once(FIRST)
    commit.assert_called_once_with(partial, START)
    assert poller.checkpoint == START
    poller.poll_once(SECOND)
    assert source.scan.call_args_list == [call(START, FIRST), call(START, SECOND)]
    commit.assert_called_with(CLOSED, SECOND)
    assert poller.checkpoint == SECOND


def test_failed_write_blocks_discovery_until_retry_succeeds_then_scans_immediately() -> None:
    source = Mock(spec=PollingSource)
    source.scan.side_effect = [LIVE, CLOSED]
    commit = Mock(side_effect=[TimeoutError, TimeoutError, None, None])
    poller = Poller(source=source, commit=commit, start=START, interval=INTERVAL)
    for end in (FIRST, SECOND):
        with pytest.raises(TimeoutError):
            poller.poll_once(end)
        assert poller.checkpoint == START
    source.scan.assert_called_once_with(START, FIRST)
    poller.poll_once(SECOND)
    assert source.scan.call_args_list == [call(START, FIRST), call(FIRST, SECOND)]
    assert commit.call_args_list == [call(LIVE, FIRST)] * 3 + [call(CLOSED, SECOND)]
    assert poller.checkpoint == SECOND


def test_second_write_failure_keeps_the_successfully_retried_checkpoint() -> None:
    source = Mock(spec=PollingSource)
    source.scan.side_effect = [LIVE, CLOSED]
    commit = Mock(side_effect=[TimeoutError, None, TimeoutError, None])
    poller = Poller(source=source, commit=commit, start=START, interval=INTERVAL)
    with pytest.raises(TimeoutError):
        poller.poll_once(FIRST)
    with pytest.raises(TimeoutError):
        poller.poll_once(SECOND)
    assert poller.checkpoint == FIRST
    poller.poll_once(SECOND)
    assert poller.checkpoint == SECOND
    assert source.scan.call_args_list == [call(START, FIRST), call(FIRST, SECOND)]
    assert commit.call_args_list == [call(LIVE, FIRST)] * 2 + [call(CLOSED, SECOND)] * 2


def test_run_captures_short_lived_pod_on_the_retry_tick() -> None:
    source = Mock(spec=PollingSource)
    source.scan.side_effect = [EMPTY, LIVE, CLOSED]
    commit = Mock(side_effect=[TimeoutError, None, None, None])
    stop = Mock(spec=Event)
    stop.is_set.return_value = False
    stop.wait.side_effect = [False, False, True]
    poller = Poller(source=source, commit=commit, start=START, interval=INTERVAL)
    third = SECOND + INTERVAL
    with patch("attribution_blueprint.polling.runner.datetime") as clock:
        clock.now.side_effect = [FIRST, SECOND, third]
        poller.run(stop, retry_on=(TimeoutError,))
    assert source.scan.call_args_list == [call(START, FIRST), call(FIRST, SECOND), call(SECOND, third)]
    assert commit.call_args_list == [call(EMPTY, FIRST), call(EMPTY, FIRST), call(LIVE, SECOND), call(CLOSED, third)]
    assert stop.wait.call_args_list == [call(30)] * 3


def test_run_samples_cutoff_after_a_slow_write_retry() -> None:
    source = Mock(spec=PollingSource)
    source.scan.side_effect = [EMPTY, LIVE]
    commit = Mock(side_effect=TimeoutError)
    poller = Poller(source=source, commit=commit, start=START, interval=INTERVAL)
    with pytest.raises(TimeoutError):
        poller.poll_once(FIRST)

    stop = Mock(spec=Event)
    stop.is_set.return_value = False
    stop.wait.return_value = True
    after_retry = SECOND + timedelta(seconds=4)
    with patch("attribution_blueprint.polling.runner.datetime") as clock:
        clock.now.return_value = SECOND

        def slow_write(batch: DiscoveryBatch, checkpoint: datetime) -> None:
            clock.now.return_value = after_retry

        commit.side_effect = slow_write
        poller.run(stop, retry_on=(TimeoutError,))

    # A job submitted during the retry is visible only with the later cutoff.
    assert source.scan.call_args_list == [call(START, FIRST), call(FIRST, after_retry)]
    commit.assert_called_with(LIVE, after_retry)
    assert poller.checkpoint == after_retry


def test_stop_during_retry_prevents_a_new_scan() -> None:
    source = Mock(spec=PollingSource)
    source.scan.return_value = LIVE
    stop = Event()

    def finish_retry(batch: DiscoveryBatch, checkpoint: datetime) -> None:
        stop.set()

    commit = Mock(side_effect=TimeoutError)
    poller = Poller(source=source, commit=commit, start=START, interval=INTERVAL)
    with pytest.raises(TimeoutError):
        poller.poll_once(FIRST)
    commit.side_effect = finish_retry
    with patch("attribution_blueprint.polling.runner.datetime") as clock:
        clock.now.return_value = SECOND
        poller.run(stop, retry_on=(TimeoutError,))
        clock.now.assert_not_called()
    assert poller.checkpoint == FIRST
    source.scan.assert_called_once_with(START, FIRST)


@pytest.mark.parametrize("stage", ["scan", "write"])
def test_retry_warning_omits_workload_and_exception_details(stage: str, captured_logs) -> None:
    source = Mock(spec=PollingSource)
    source.scan.return_value = DiscoveryBatch(("private-attempt",), ("private-pod",), complete=True)
    commit = Mock()
    failing_call = source.scan if stage == "scan" else commit
    failing_call.side_effect = TimeoutError("private-error-detail")
    stop = Mock(spec=Event)
    stop.is_set.return_value = False
    stop.wait.return_value = True
    poller = Poller(source=source, commit=commit, start=START, interval=INTERVAL)
    with captured_logs("WARNING") as logs, patch("attribution_blueprint.polling.runner.datetime") as clock:
        clock.now.return_value = FIRST
        poller.run(stop, retry_on=(TimeoutError,))
    (warning,) = logs
    assert "private-" not in warning
    assert "Traceback" not in warning
    assert stage in warning and "TimeoutError" in warning and str(START) in warning


def test_run_retries_transient_failure_at_configured_interval_and_stops() -> None:
    source = Mock(spec=PollingSource)
    source.scan.side_effect = [TimeoutError, LIVE]
    commit = Mock()
    stop = Mock(spec=Event)
    stop.is_set.return_value = False
    stop.wait.side_effect = [False, True]
    poller = Poller(source=source, commit=commit, start=START, interval=INTERVAL)
    with patch("attribution_blueprint.polling.runner.datetime") as clock:
        clock.now.side_effect = [FIRST, SECOND]
        poller.run(stop, retry_on=(TimeoutError,))
    assert stop.wait.call_args_list == [call(30), call(30)]
    assert [scan.args[0] for scan in source.scan.call_args_list] == [START, START]
    commit.assert_called_once_with(LIVE, SECOND)


def test_run_respects_existing_stop_and_propagates_unexpected_errors() -> None:
    stop = Event()
    stop.set()
    source = Mock(spec=PollingSource)
    source.scan.side_effect = ValueError("configuration")
    commit = Mock()
    poller = Poller(source=source, commit=commit, start=START, interval=INTERVAL)
    poller.run(stop)
    source.scan.assert_not_called()
    stop.clear()
    with patch("attribution_blueprint.polling.runner.datetime") as clock:
        clock.now.return_value = FIRST
        with pytest.raises(ValueError, match="configuration"):
            poller.run(stop, retry_on=(TimeoutError,))
    commit.assert_not_called()
    assert poller.checkpoint == START


@pytest.mark.parametrize(
    "settings",
    [
        {"interval": timedelta(0)},
        {"interval": -INTERVAL},
        {"interval": timedelta.max},
        {"overlap": -INTERVAL},
        {"checkpoint": START - INTERVAL},
        {"start": START.replace(tzinfo=None)},
        {"checkpoint": START.replace(tzinfo=None)},
    ],
)
def test_invalid_settings_fail_before_discovery(settings: dict) -> None:
    source = Mock(spec=PollingSource)
    with pytest.raises(ValueError):
        Poller(source=source, commit=Mock(), **{"start": START, "interval": INTERVAL, **settings})
    source.scan.assert_not_called()


def test_naive_end_never_reaches_source() -> None:
    source = Mock(spec=PollingSource)
    poller = Poller(source=source, commit=Mock(), start=START, interval=INTERVAL)
    with pytest.raises(ValueError, match="end"):
        poller.poll_once(FIRST.replace(tzinfo=None))
    source.scan.assert_not_called()
