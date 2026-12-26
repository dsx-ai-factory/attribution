# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Check atomic discovery and delivery across SQLite connection and poller restarts."""

import sqlite3
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock

import pytest

from attribution_blueprint.polling import DiscoveryBatch, Poller
from attribution_blueprint.polling.store import PollingStateError, SQLitePollingStore

START = datetime(2026, 1, 1, tzinfo=UTC)
STEP = timedelta(seconds=30)
LIVE = DiscoveryBatch((), ("pod",), complete=True)
DONE = DiscoveryBatch(("first", "second"), (), complete=True)


def store(path: Path, scope: str = "example") -> SQLitePollingStore[str, str]:
    return SQLitePollingStore(
        path, scope=scope, attempt_type=str, observation_type=str, execution_id=str, observation_key=str
    )


def test_restart_resumes_with_overlap_and_deduplicates_repeated_writes(tmp_path: Path) -> None:
    path = tmp_path / "state.db"
    first = store(path)
    source = Mock()
    source.scan.side_effect = [LIVE, DONE, DONE]
    assert first.checkpoint() is None
    Poller(source=source, start=START, interval=STEP, commit=first.commit).poll_once(START + STEP)
    second = store(path)
    assert second.observations("pod") == ("pod",)
    poller = Poller(
        source=source, start=START, checkpoint=second.checkpoint(), interval=STEP, overlap=STEP, commit=second.commit
    )
    poller.poll_once(START + 2 * STEP)
    source.scan.assert_called_with(START, START + 2 * STEP)
    poller.poll_once(START + 3 * STEP)
    assert store(path).checkpoint() == START + 3 * STEP
    assert [item.run for item in store(path).pending()] == ["first", "second"]


def test_partial_progress_preserves_data_without_advancing_or_regressing(tmp_path: Path) -> None:
    db = store(tmp_path / "state.db")
    partial = DiscoveryBatch(("one",), ("pod",), complete=False)
    db.commit(partial, START.astimezone(timezone(timedelta(hours=-8))))
    db.commit(partial, START)
    assert db.checkpoint() == START
    assert store(tmp_path / "state.db").discovery_incomplete()
    assert db.checkpoint().tzinfo is UTC
    assert db.observations("pod") == ("pod",)
    assert db.pending()[0].run == "one"
    with pytest.raises(PollingStateError):
        db.commit(partial, START + STEP)
    db.commit(DiscoveryBatch((), (), complete=True), START + STEP)
    with pytest.raises(PollingStateError):
        db.commit(DONE, START)
    assert not db.discovery_incomplete()
    assert db.checkpoint() == START + STEP
    assert len(db.pending()) == 1


def test_sql_error_rolls_back_observations_outbox_and_checkpoint(tmp_path: Path) -> None:
    path = tmp_path / "state.db"
    db = store(path)
    db.commit(LIVE, START)
    connection = sqlite3.connect(path)
    try:
        connection.execute(
            """CREATE TRIGGER reject_second BEFORE INSERT ON poll_outbox
               WHEN NEW.execution_id = 'second' BEGIN SELECT RAISE(ABORT, 'injected failure'); END"""
        )
    finally:
        connection.close()
    with pytest.raises(sqlite3.IntegrityError, match="injected failure"):
        db.commit(DiscoveryBatch(DONE.attempts, ("new",), complete=True), START + STEP)
    restarted = store(path)
    assert restarted.checkpoint() == START
    assert not restarted.pending()
    assert not restarted.observations("new")
    assert restarted.observations("pod") == ("pod",)


def test_outbox_survives_restart_before_and_after_acknowledgement(tmp_path: Path) -> None:
    path = tmp_path / "state.db"
    db = store(path)
    db.commit(DONE, START)
    (first,) = db.pending(limit=1)
    assert first.event is None
    (second,) = db.pending(after=first.sequence)
    assert second.execution_id == "second"
    with pytest.raises(PollingStateError):
        db.acknowledge("second", b"event")
    db.prepare("second", b"event")
    restarted = store(path)
    assert restarted.pending(after=first.sequence)[0].event == b"event"
    restarted.prepare("second", b"event")
    with pytest.raises(PollingStateError):
        restarted.prepare("second", b"different")
    with pytest.raises(PollingStateError):
        restarted.acknowledge("second", b"different")
    restarted.acknowledge("second", b"event")
    restarted.acknowledge("second", b"event")
    db.commit(DONE, START + STEP)
    assert store(path).pending() == [first]
    with pytest.raises(PollingStateError):
        db.prepare("second", b"event")


def test_coexisting_scopes_have_independent_progress_and_delivery(tmp_path: Path) -> None:
    path = tmp_path / "state.db"
    left, right = store(path, "first"), store(path, "second")
    left.commit(LIVE, START)
    left.commit(DONE, START + STEP)
    left.prepare("first", b"event")
    assert right.checkpoint() is None
    assert not right.observations("pod")
    right.commit(DONE, START)
    with pytest.raises(PollingStateError):
        right.acknowledge("first", b"event")
    assert right.pending()[0].event is None
    assert left.pending()[0].event == b"event"


def test_store_rejects_in_memory_database() -> None:
    with pytest.raises(PollingStateError, match="persistent"):
        store(Path(":memory:"))


def test_store_rejects_blank_scope(tmp_path: Path) -> None:
    with pytest.raises(PollingStateError, match="scope"):
        store(tmp_path / "state.db", scope=" ")


def test_commit_rejects_blank_execution_id_without_advancing_checkpoint(tmp_path: Path) -> None:
    db = store(tmp_path / "state.db")
    with pytest.raises(sqlite3.IntegrityError):
        db.commit(DiscoveryBatch((" ",), (), complete=True), START)
    assert db.checkpoint() is None


def test_commit_rejects_naive_checkpoint(tmp_path: Path) -> None:
    db = store(tmp_path / "state.db")
    with pytest.raises(ValueError, match="tz-aware"):
        db.commit(LIVE, START.replace(tzinfo=None))


@pytest.mark.parametrize("limit", [0, -1], ids=["zero", "negative"])
def test_pending_rejects_nonpositive_limit(tmp_path: Path, limit: int) -> None:
    db = store(tmp_path / "state.db")
    with pytest.raises(PollingStateError, match="limit"):
        db.pending(limit=limit)


def test_prepare_rejects_empty_event(tmp_path: Path) -> None:
    db = store(tmp_path / "state.db")
    db.commit(DONE, START)
    with pytest.raises(PollingStateError, match="empty"):
        db.prepare("first", b"")
