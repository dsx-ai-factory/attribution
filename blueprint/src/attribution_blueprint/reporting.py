# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Write operational records to a reporting log, one JSON line each, for a log collector to read."""

import errno
import json
import os
import sys
import time
from contextlib import suppress
from io import FileIO

from loguru import logger
from opentelemetry import metrics
from opentelemetry.metrics import CallbackOptions, Observation

from attribution_blueprint.operations import InvalidRecordError, OperationalRecord, validate_record

_meter = metrics.get_meter("attribution_blueprint")
_dropped = _meter.create_counter(
    "attribution.reporting.dropped",
    unit="{record}",
    description="Operational records that were invalid or could not be written.",
)


class _LastDrop:
    """When any RecordLog in this process last dropped a record.

    A counter shows a drop to ``increase()`` only between two samples, which a
    run that ends soon after a drop may never give. A gauge of this time shows
    the drop in one sample.
    """

    def __init__(self) -> None:
        self.at: float | None = None

    def observe(self, _options: CallbackOptions) -> list[Observation]:
        """Return the time of the last drop, or nothing before the first one."""
        return [] if self.at is None else [Observation(self.at)]


_last_drop = _LastDrop()
_meter.create_observable_gauge(
    "attribution.reporting.last_dropped.timestamp",
    callbacks=[_last_drop.observe],
    unit="s",
    description="Unix time an operational record was last dropped.",
)


class RecordLog:
    """Append operational records to a file as JSON lines, or to stderr when no file is set.

    Each record is one compact JSON line. A line goes to the file unbuffered,
    and stderr is line-buffered, so it is in the log once ``write`` returns. A
    record that ``validate_record`` rejects, or that cannot be written, is
    dropped and counted in ``dropped``; the first drop is logged as a warning,
    and ``close`` logs how many there were, if any. Each drop also adds to the
    process-wide ``attribution.reporting.dropped`` counter and sets the
    last-drop gauge. On stderr, a line whose write fails can stay in stderr's
    buffer and go out with later output, so a record counted as dropped there
    can still reach the log.

    The next record opens the path again after log rotation renames or
    removes the file, and after a failed write. When it opens a file that ends
    with an unfinished line, such as one cut short by a full disk, it writes a
    newline first, so the record starts a line of its own. A file that cannot
    be read, such as one with write permission only, is taken to end with a
    full line. A FIFO that no process reads, as when its collector is down,
    drops the record instead of waiting for a reader, and so does a FIFO
    whose reader has stopped reading, once its buffer is full.

    Writes from several threads must be serialized by the caller.
    """

    def __init__(self, log_file: str | None) -> None:
        self._log_file = log_file
        self._file: FileIO | None = None
        self._opened: os.stat_result | None = None
        self.dropped = 0

    def write(self, record: OperationalRecord) -> None:
        """Append ``record`` as one line, or drop and count it if it is invalid or cannot be written."""
        if validate_record(record):
            self._drop(InvalidRecordError())
            return
        try:
            line = json.dumps(record, separators=(",", ":"), allow_nan=False) + "\n"
        except (TypeError, ValueError) as error:
            self._drop(error)
            return
        try:
            if self._log_file is None:
                sys.stderr.write(line)
            else:
                self._append(self._log_file, line.encode())
        except (OSError, ValueError) as error:  # ValueError: such as for a path with a null byte
            self._drop(error)

    def close(self) -> None:
        """Close the file, and log how many records were dropped, if any.

        A close that fails counts as a dropped record, since some file
        systems, such as NFS, report a failed earlier write only when the file
        is closed.
        """
        try:
            self._close_file()
        except OSError as error:
            self._drop(error)
        if self.dropped:
            logger.warning("operational reporting dropped records: {}", self.dropped)

    def _append(self, path: str, line: bytes) -> None:
        if self._file is not None and self._moved(path):
            try:
                self._close_file()
            except OSError as error:  # counted as in close(); the record still goes to the file now at the path
                self._drop(error)
        if self._file is None:
            file = FileIO(path, "a", opener=_open_nonblocking)
            self._opened = os.fstat(file.fileno())
            self._file = file
            if _ends_mid_line(path, self._opened):
                line = b"\n" + line
        try:
            while line:  # a write can stop partway, as when the disk fills up; writing the rest then raises the cause
                written = self._file.write(line)
                if written is None:  # a full FIFO; on Linux, a line under PIPE_BUF is written whole or not at all
                    raise BlockingIOError(errno.EAGAIN, os.strerror(errno.EAGAIN))
                line = line[written:]
        except OSError:
            with suppress(OSError):  # the write's error is the one reported, and the record is counted once
                self._close_file()  # the next record opens the path again and ends any line this write left unfinished
            raise

    def _moved(self, path: str) -> bool:
        """Return True if ``path`` no longer names the open file, as after log rotation renamed or removed it."""
        try:
            return not os.path.samestat(os.stat(path), self._opened)
        except FileNotFoundError:
            return True

    def _close_file(self) -> None:
        file, self._file = self._file, None
        if file is not None:
            file.close()

    def _drop(self, error: Exception) -> None:
        self.dropped += 1
        _dropped.add(1)
        _last_drop.at = time.time()
        if self.dropped == 1:
            logger.warning("operational reporting failed, records are dropped: {}", _describe(error))


def _ends_mid_line(path: str, opened: os.stat_result) -> bool:
    """Return True if the ``opened`` file at ``path`` ends with an unfinished line.

    Return False if it cannot be read at ``path``, as when rotation has put another file there since it was opened.
    """
    try:
        with open(path, "rb", opener=_open_nonblocking) as file:
            if not os.path.samestat(os.fstat(file.fileno()), opened) or file.seek(0, os.SEEK_END) == 0:
                return False
            file.seek(-1, os.SEEK_END)
            return file.read(1) != b"\n"
    except OSError:
        return False


def _open_nonblocking(path: str, flags: int) -> int:
    """Open ``path`` as ``open`` does, but with ``O_NONBLOCK``, so opening a FIFO never waits for its other end."""
    return os.open(path, flags | os.O_NONBLOCK, 0o666)


def _describe(error: Exception) -> str:
    """Name ``error`` by its class and, for an OSError with an error code, the system's message for that code.

    The error's own text is left out, since it can hold any text, such as a path.
    """
    if isinstance(error, OSError) and error.errno is not None:
        return f"{type(error).__name__} ({os.strerror(error.errno)})"
    return type(error).__name__


class RecordLogs:
    """One ``RecordLog`` per destination, so the passes of one invocation that write to the same file share it."""

    def __init__(self) -> None:
        self._logs: dict[str | None, RecordLog] = {}

    def get(self, log_file: str | None) -> RecordLog:
        """Return the log that writes to ``log_file``, or to stderr when it is None, creating it on first use."""
        if log_file not in self._logs:
            self._logs[log_file] = RecordLog(log_file)
        return self._logs[log_file]

    def close(self) -> None:
        """Close every log."""
        for log in self._logs.values():
            log.close()
