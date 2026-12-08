# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import contextlib
import errno
import io
import os
import signal
import time
from functools import partial
from io import FileIO
from pathlib import Path

import pytest
from loguru import logger

from attribution_blueprint import reporting
from attribution_blueprint.operations import OperationalRecord
from attribution_blueprint.reporting import RecordLog, RecordLogs

from .test_operations_credentials import PASSWORD

RECORD: OperationalRecord = {
    "schema_version": "1",
    "record_id": "r1",
    "kind": "context_started",
    "installation_id": "site-a",
    "component": "blueprint",
    "source": "report",
    "status": "started",
    "observed_at": "2026-11-10T08:00:00.000Z",
}
SECOND: OperationalRecord = {**RECORD, "record_id": "r2"}
LINE = (
    '{"schema_version":"1","record_id":"r1","kind":"context_started","installation_id":"site-a",'
    '"component":"blueprint","source":"report","status":"started","observed_at":"2026-11-10T08:00:00.000Z"}\n'
)
SECOND_LINE = (
    '{"schema_version":"1","record_id":"r2","kind":"context_started","installation_id":"site-a",'
    '"component":"blueprint","source":"report","status":"started","observed_at":"2026-11-10T08:00:00.000Z"}\n'
)
FIRST_DROP = "operational reporting failed, records are dropped: "
UNLESS_ROOT = pytest.mark.skipif(os.geteuid() == 0, reason="root can read a file without read permission")
# logger.add, but no LOGURU_* variable in the shell changes what a sink keeps once the caller gives level and filter
_add_sink = partial(
    logger.add, format="{message}", colorize=False, serialize=False, backtrace=True, diagnose=True, enqueue=False
)


@pytest.fixture
def warnings_logged():
    messages = []
    sink = _add_sink(
        lambda message: messages.append(message.record["message"]),
        level="WARNING",
        filter=lambda record: record["level"].name == "WARNING",
    )
    yield messages
    logger.remove(sink)


def _points(reader, name):
    data = reader.get_metrics_data()
    if data is None:
        return []
    return [
        point
        for resource in data.resource_metrics
        for scope in resource.scope_metrics
        for metric in scope.metrics
        if metric.name == name
        for point in metric.data.data_points
    ]


class _FullDisk(FileIO):
    """A log file with room for 10 more bytes, as on a disk that fills up partway through a record."""

    room = 10

    def write(self, data):
        if self.room == 0:
            raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
        written = super().write(data[: self.room])
        self.room -= written
        return written


class _NoErrorCode(FileIO):
    """A log file whose writes fail with an OSError that has no error code."""

    def write(self, data):
        raise io.UnsupportedOperation("not writable")


class _FailingClose(FileIO):
    """A log file whose close reports that an earlier write failed, as NFS can."""

    def close(self):
        if not self.closed:
            super().close()
            raise OSError(errno.EIO, os.strerror(errno.EIO))


class _FullDiskFailingClose(_FullDisk, _FailingClose):
    """A log file on a full disk whose close then fails too."""


def test_each_record_is_in_the_file_at_once_as_one_compact_json_line_and_nothing_is_warned(tmp_path, warnings_logged):
    log_file = tmp_path / "records.jsonl"
    log = RecordLog(str(log_file))

    log.write(RECORD)
    assert log_file.read_text() == LINE
    log.write(SECOND)
    assert log_file.read_text() == LINE + SECOND_LINE

    log.close()
    assert warnings_logged == []


def test_records_go_to_stderr_without_a_log_file(capsys):
    RecordLog(None).write(RECORD)

    assert capsys.readouterr().err == LINE


@pytest.mark.parametrize(
    "record",
    [
        pytest.param({**RECORD, "record_id": "password=" + PASSWORD}, id="credential-like-record-id"),
        pytest.param({**RECORD, "kind": "unknown"}, id="unknown-kind"),
    ],
)
def test_a_record_that_validate_record_rejects_is_dropped_and_warned_without_its_text(
    tmp_path, warnings_logged, record
):
    log_file = tmp_path / "records.jsonl"
    log = RecordLog(str(log_file))

    log.write(record)

    assert log.dropped == 1
    assert not log_file.exists()
    assert warnings_logged == [FIRST_DROP + "InvalidRecordError"]


@pytest.mark.parametrize(
    ("value", "named"),
    [pytest.param({1}, "TypeError", id="set"), pytest.param(float("nan"), "ValueError", id="nan")],
)
def test_a_record_that_json_cannot_hold_is_dropped_instead_of_raising_or_writing_invalid_json(
    tmp_path, monkeypatch, warnings_logged, value, named
):
    # validate_record rejects these values first, so it is skipped for the record to reach json.dumps
    monkeypatch.setattr(reporting, "validate_record", lambda record: [])
    log_file = tmp_path / "records.jsonl"
    log = RecordLog(str(log_file))

    log.write({**RECORD, "observed_at": value})

    assert log.dropped == 1
    assert not log_file.exists()
    assert warnings_logged == [FIRST_DROP + named]


def test_a_type_error_from_writing_the_line_is_raised_instead_of_counted_as_a_drop(monkeypatch, warnings_logged):
    # a binary stream takes only bytes, so writing the line raises TypeError
    monkeypatch.setattr(reporting.sys, "stderr", io.BytesIO())
    log = RecordLog(None)

    with pytest.raises(TypeError):
        log.write(RECORD)

    assert log.dropped == 0
    assert warnings_logged == []


@pytest.mark.parametrize(
    ("file_class", "rotate", "dropped", "expected"),
    [
        pytest.param(
            FileIO, lambda path: (path.rename(f"{path}.1"), path.touch()), 0, SECOND_LINE, id="renamed-and-recreated"
        ),
        pytest.param(FileIO, lambda path: path.unlink(), 0, SECOND_LINE, id="removed"),
        pytest.param(_FailingClose, lambda path: path.rename(f"{path}.1"), 1, SECOND_LINE, id="renamed-failing-close"),
        pytest.param(_FullDisk, lambda path: None, 1, '{"schema_v\n' + SECOND_LINE, id="cut-short-by-a-full-disk"),
    ],
)
def test_the_next_record_opens_the_path_again_after_rotation_or_a_failed_write(
    tmp_path, monkeypatch, file_class, rotate, dropped, expected
):
    log_file = tmp_path / "records.jsonl"
    log = RecordLog(str(log_file))
    monkeypatch.setattr(reporting, "FileIO", file_class)
    log.write(RECORD)

    monkeypatch.setattr(reporting, "FileIO", FileIO)  # files opened from here on write and close as usual
    rotate(log_file)
    log.write(SECOND)
    log.close()

    assert log.dropped == dropped
    assert log_file.read_text() == expected


@pytest.mark.parametrize(
    ("existing", "mode", "expected"),
    [
        pytest.param('{"record_id":"cut-short', 0o600, '{"record_id":"cut-short\n' + LINE, id="unfinished-line"),
        pytest.param(SECOND_LINE, 0o600, SECOND_LINE + LINE, id="finished-line"),
        pytest.param(SECOND_LINE, 0o200, SECOND_LINE + LINE, id="write-permission-only", marks=UNLESS_ROOT),
    ],
)
def test_a_record_starts_a_line_of_its_own_in_an_existing_file(tmp_path, existing, mode, expected):
    log_file = tmp_path / "records.jsonl"
    log_file.write_text(existing)
    log_file.chmod(mode)
    log = RecordLog(str(log_file))

    log.write(RECORD)
    log.close()

    log_file.chmod(0o600)
    assert log_file.read_text() == expected


@pytest.fixture
def no_waiting():
    """Fail a test that waits for a FIFO for 5 seconds, instead of letting it hang the run."""
    handler = signal.signal(signal.SIGALRM, lambda *_: pytest.fail("the record waited for the FIFO"))
    signal.alarm(5)
    yield
    signal.alarm(0)
    signal.signal(signal.SIGALRM, handler)


@pytest.fixture
def fifo(request, tmp_path, no_waiting):
    """A FIFO with no reader or, when the parameter is True, one whose reader never reads and whose buffer is full."""
    path = tmp_path / "records.jsonl"
    os.mkfifo(path)
    ends = []
    if request.param:  # a reader that never reads, and a pipe buffer that another writer has filled
        ends = [os.open(path, os.O_RDONLY | os.O_NONBLOCK), os.open(path, os.O_WRONLY | os.O_NONBLOCK)]
        with contextlib.suppress(BlockingIOError):
            while True:
                os.write(ends[1], bytes(65_536))
    yield path
    for end in ends:
        os.close(end)


@pytest.mark.parametrize(
    ("fifo", "named"),
    [
        pytest.param(False, f"OSError ({os.strerror(errno.ENXIO)})", id="no-reader"),
        pytest.param(True, f"BlockingIOError ({os.strerror(errno.EAGAIN)})", id="reader-that-stopped-reading"),
    ],
    indirect=["fifo"],
)
def test_a_fifo_that_is_not_read_drops_the_record_instead_of_waiting(fifo, warnings_logged, named):
    log = RecordLog(str(fifo))

    log.write(RECORD)

    assert log.dropped == 1
    assert warnings_logged == [FIRST_DROP + named]


@pytest.mark.parametrize(
    ("make_original", "make_replacement"),
    [
        pytest.param(os.mkfifo, os.mkfifo, id="fifo-replaced-by-a-fifo-with-no-writer"),
        pytest.param(Path.touch, lambda path: path.write_text("cut-short"), id="file-replaced-by-one-ending-mid-line"),
    ],
)
def test_a_record_goes_unchanged_to_the_opened_file_when_rotation_replaces_the_path_right_after_the_open(
    tmp_path, monkeypatch, no_waiting, make_original, make_replacement
):
    log_file, replacement = tmp_path / "records.jsonl", tmp_path / "replacement"
    make_original(log_file)
    make_replacement(replacement)
    open_nonblocking = reporting._open_nonblocking

    def open_then_rotate(path, flags):  # rotation replaces the path right after the log opens it, once
        monkeypatch.setattr(reporting, "_open_nonblocking", open_nonblocking)
        opened = open_nonblocking(path, flags)
        os.replace(replacement, path)
        return opened

    monkeypatch.setattr(reporting, "_open_nonblocking", open_then_rotate)
    with open(os.open(log_file, os.O_RDONLY | os.O_NONBLOCK), "rb") as original:
        log = RecordLog(str(log_file))
        log.write(RECORD)
        log.close()

        assert original.read() == LINE.encode()


def test_each_drop_adds_to_the_counter_and_sets_the_time_of_the_last_drop(reader, tmp_path):
    counted = sum(point.value for point in _points(reader, "attribution.reporting.dropped"))
    before = time.time()
    log = RecordLog(str(tmp_path / "missing" / "records.jsonl"))

    log.write(RECORD)
    log.write(SECOND)

    (last_drop,) = _points(reader, "attribution.reporting.last_dropped.timestamp")
    assert sum(point.value for point in _points(reader, "attribution.reporting.dropped")) == counted + 2
    assert before <= last_drop.value <= time.time()


def test_the_last_drop_gauge_has_no_sample_before_the_first_drop():
    assert reporting._LastDrop().observe(None) == []


@pytest.mark.parametrize(
    ("log_name", "file_class", "dropped", "named"),
    [
        pytest.param("records.jsonl", _NoErrorCode, 2, "UnsupportedOperation", id="os-error-without-an-error-code"),
        pytest.param("null\0byte.jsonl", FileIO, 2, "ValueError", id="path-with-a-null-byte"),
        pytest.param("records.jsonl", _FailingClose, 1, f"OSError ({os.strerror(errno.EIO)})", id="failing-close"),
        pytest.param(
            "records.jsonl", _FullDiskFailingClose, 2, "OSError (No space left on device)", id="failing-write-and-close"
        ),
    ],
)
def test_only_the_first_drop_is_warned_naming_the_error_class_and_close_logs_the_count(
    tmp_path, monkeypatch, warnings_logged, log_name, file_class, dropped, named
):
    monkeypatch.setattr(reporting, "FileIO", file_class)
    log = RecordLog(str(tmp_path / log_name))

    log.write(RECORD)
    log.write(SECOND)
    log.close()

    assert log.dropped == dropped
    assert warnings_logged == [FIRST_DROP + named, f"operational reporting dropped records: {dropped}"]


def test_record_logs_keep_one_log_per_destination(tmp_path):
    logs = RecordLogs()
    log_file = str(tmp_path / "records.jsonl")

    assert logs.get(log_file) is logs.get(log_file)
    assert logs.get(None) is not logs.get(log_file)


def test_record_logs_close_every_log(tmp_path, warnings_logged):
    logs = RecordLogs()
    logs.get(str(tmp_path / "a" / "records.jsonl")).write(RECORD)
    logs.get(str(tmp_path / "b" / "records.jsonl")).write(RECORD)

    logs.close()

    assert warnings_logged == [
        FIRST_DROP + "FileNotFoundError (No such file or directory)",
        FIRST_DROP + "FileNotFoundError (No such file or directory)",
        "operational reporting dropped records: 1",
        "operational reporting dropped records: 1",
    ]
