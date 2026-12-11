# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The [reporting] settings, and writing operational records to a reporting log.

Each record is one JSON line, for a log collector to read.
"""

import errno
import functools
import json
import os
import subprocess
import sys
import threading
import time
import uuid
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from http import HTTPStatus
from io import FileIO
from time import monotonic_ns
from typing import TYPE_CHECKING, Protocol, cast, runtime_checkable

import requests
from loguru import logger
from nvidia_attribution_client import DropReason
from opentelemetry import metrics
from urllib3.exceptions import MaxRetryError, ReadTimeoutError

from attribution_blueprint.connectors import EvidenceCollector
from attribution_blueprint.exceptions import MCAError
from attribution_blueprint.observer import NO_REPORTING, PassObserver
from attribution_blueprint.operational_metrics import PassMetrics, RetainedGauge
from attribution_blueprint.operations import (
    LABEL_RULE,
    Component,
    Count,
    EvidenceCount,
    ExecutionIdentity,
    InvalidRecordError,
    Kind,
    OperationalRecord,
    Reason,
    ReasonCode,
    SkippedEventReason,
    Stage,
    error_reason,
    is_count,
    is_identifier,
    is_label,
    new_record,
    utc_timestamp,
    validate_record,
)
from attribution_blueprint.result import ConnectorReport, IngestionReport
from attribution_blueprint.types import ExecutionContext

if TYPE_CHECKING:  # a run-time import would register the eca framework early and reorder the MCA help
    from attribution_blueprint.connectors.execution_contexts import ExecutionContextAdapter

DEFAULT_HEARTBEAT_SECONDS = 60
MIN_HEARTBEAT_SECONDS = 10
MAX_HEARTBEAT_SECONDS = 3600
_NS_PER_MS = 10**6
# The identity of an execution in records: each of its names, and the key of the execution context that gives it.
_EXECUTION_KEYS = (
    ("context_id", "id"),
    ("scheduler", "scheduler"),
    ("job_id", "job_id"),
    ("attempt_id", "attempt_id"),
    ("cluster", "cluster"),
)
# The HTTP statuses of a source that did not allow a request, and of one that could not serve it then.
_DENIED_STATUSES = frozenset({HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN})
_UNAVAILABLE_STATUSES = frozenset({HTTPStatus.TOO_MANY_REQUESTS, *range(500, 600)})
# The status of the ingestion record of each status of an ingestion report.
_INGESTION_STATUSES = {"ok": "accepted", "partial": "partial", "error": "failed", "empty": "none_accepted"}

_meter = metrics.get_meter("attribution_blueprint")
_dropped = _meter.create_counter(
    "attribution.reporting.dropped",
    unit="{record}",
    description="Operational records that were invalid or could not be built or written.",
)

# A counter shows a drop to increase() only between two samples, which a run that ends soon after a drop may never
# give. A gauge of this time shows the drop in one sample.
_last_drop = RetainedGauge(
    "attribution.reporting.last_dropped.timestamp",
    unit="s",
    description="Unix time an operational record was last dropped.",
)
_NO_CONFIG = "none"  # names a pass without a config label in the drop warnings of its log


@dataclass(frozen=True, kw_only=True)
class ReportingSettings:
    """The ``[reporting]`` settings, which turn reporting on. Raises MCAError, never quoting the value, if invalid."""

    installation_id: str
    path: str | None = None
    log_file: str | None = None
    heartbeat_seconds: int = DEFAULT_HEARTBEAT_SECONDS

    def __post_init__(self) -> None:
        """Reject an invalid value without quoting it, since it can be a credential set by mistake."""
        if not is_label(self.installation_id):
            raise MCAError(f"reporting.installation_id must be {LABEL_RULE}")
        if self.path is not None and not is_label(self.path):
            raise MCAError(f"reporting.path must be {LABEL_RULE}")
        if self.log_file is not None and (not isinstance(self.log_file, str) or self.log_file == ""):
            raise MCAError("reporting.log_file must be a non-empty file path; leave it out to report to stderr")
        seconds = self.heartbeat_seconds
        if (
            isinstance(seconds, bool)
            or not isinstance(seconds, int)
            or not MIN_HEARTBEAT_SECONDS <= seconds <= MAX_HEARTBEAT_SECONDS
        ):
            raise MCAError(
                f"reporting.heartbeat_seconds must be an integer from {MIN_HEARTBEAT_SECONDS} to {MAX_HEARTBEAT_SECONDS}"
            )

    @classmethod
    def from_section(cls, section: Mapping[str, object] | None) -> "ReportingSettings | None":
        """Parse a ``[reporting]`` section; None, which turns reporting off, for an absent or empty one."""
        if not section:
            return None
        if "installation_id" not in section:
            raise MCAError("reporting.installation_id is required when any reporting setting is set")
        from attribution_blueprint.mca import _coerce_int  # here, since mca imports this module

        heartbeat_seconds = section.get("heartbeat_seconds", DEFAULT_HEARTBEAT_SECONDS)
        with suppress(MCAError):  # __post_init__ rejects a value that is not an integer, without quoting it
            heartbeat_seconds = _coerce_int(heartbeat_seconds, "reporting.heartbeat_seconds")
        return cls(
            installation_id=section["installation_id"],
            path=section.get("path"),
            log_file=section.get("log_file"),
            heartbeat_seconds=heartbeat_seconds,
        )


def _serialized(method: Callable[..., None]) -> Callable[..., None]:
    """Run ``method`` of a ``RecordLog`` under the log's lock."""

    @functools.wraps(method)
    def serialized(self: "RecordLog", *args: object, **kwargs: object) -> None:
        with self._lock:
            method(self, *args, **kwargs)

    return serialized


class RecordLog:
    """Append operational records to a file as JSON lines, or to stderr when no file is set.

    Each record is one compact JSON line. A line goes to the file unbuffered,
    and stderr is line-buffered, so it is in the log once ``write`` returns. A
    record that ``validate_record`` rejects, that cannot be written, or whose
    error a caller passes to ``drop``, is dropped and counted in ``dropped``;
    the first drop is logged as a warning, and ``close`` logs how many there
    were, if any. Each warning ends with the configs that ``add_config`` has
    added, such as ``(config: hourly, nightly)``, or ``(config: none)`` before
    the first. Each drop also adds to the process-wide
    ``attribution.reporting.dropped`` counter and sets the last-drop gauge. On
    stderr, a line whose write fails can stay in stderr's buffer and go out
    with later output, so a record counted as dropped there can still reach
    the log.

    The next record opens the path again after log rotation renames or
    removes the file, and after a failed write. When it opens a file that ends
    with an unfinished line, such as one cut short by a full disk, it writes a
    newline first, so the record starts a line of its own. A file that cannot
    be read, such as one with write permission only, is taken to end with a
    full line. A FIFO that no process reads, as when its collector is down,
    drops the record instead of waiting for a reader, and so does a FIFO
    whose reader has stopped reading, once its buffer is full.

    Threads can share it: one lock serializes ``add_config``, ``write``, ``drop`` and ``close``.
    """

    def __init__(self, log_file: str | None) -> None:
        self._lock = threading.RLock()  # re-entrant, since write and close drop records under it
        self._log_file = log_file
        self._file: FileIO | None = None
        self._opened: os.stat_result | None = None
        self._configs: dict[str, None] = {}  # an ordered set of the names that add_config added
        self.dropped = 0

    @_serialized
    def add_config(self, config_name: str | None) -> None:
        """Name a pass that reports to this log in its warnings: by ``config_name`` if it is a label, else ``none``.

        Each name is listed once, in the order first added. A name that is not a label is never quoted, since it can
        hold credential-like text.
        """
        self._configs[config_name if is_label(config_name) else _NO_CONFIG] = None

    @_serialized
    def write(self, record: OperationalRecord) -> None:
        """Append ``record`` as one line, or drop and count it if it is invalid or cannot be written."""
        if validate_record(record):
            self.drop(InvalidRecordError())
            return
        try:
            line = json.dumps(record, separators=(",", ":"), allow_nan=False) + "\n"
        except (TypeError, ValueError) as error:
            self.drop(error)
            return
        try:
            if self._log_file is None:
                sys.stderr.write(line)
            else:
                self._append(self._log_file, line.encode())
        except (OSError, ValueError) as error:  # ValueError: such as for a path with a null byte
            self.drop(error)

    @_serialized
    def close(self) -> None:
        """Close the file, and log how many records were dropped, if any.

        A close that fails counts as a dropped record, since some file
        systems, such as NFS, report a failed earlier write only when the file
        is closed.
        """
        try:
            self._close_file()
        except OSError as error:
            self.drop(error)
        if self.dropped:
            logger.warning("operational reporting dropped records: {} (config: {})", self.dropped, self._config_names())

    def _append(self, path: str, line: bytes) -> None:
        if self._file is not None and self._moved(path):
            try:
                self._close_file()
            except OSError as error:  # counted as in close(); the record still goes to the file now at the path
                self.drop(error)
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

    @_serialized
    def drop(self, error: Exception) -> None:
        """Count a record that was invalid or could not be built or written as dropped, and warn on the first one."""
        self.dropped += 1
        if self.dropped == 1:
            logger.warning(
                "operational reporting failed, records are dropped: {} (config: {})",
                _describe(error),
                self._config_names(),
            )
        _dropped.add(1)
        _last_drop.set(time.time(), {})

    def _config_names(self) -> str:
        return ", ".join(self._configs) or _NO_CONFIG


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


def _config_label(config_name: str | None) -> str | None:
    """Return ``config_name`` as the ``config`` of the records of its pass, or None when they carry no config.

    ``config_name`` is None without a configuration file. A name that is not a label is left out with a warning.
    """
    if is_label(config_name):
        return config_name
    if config_name is not None:
        logger.warning(
            f"the configuration file name without .toml is not {LABEL_RULE}, "
            "so the operational records of its pass carry no config"
        )
    return None


def _contained(method: Callable[..., None]) -> Callable[..., None]:
    """Keep a reporting failure inside the reporter: the record is counted as dropped, never raised."""

    @functools.wraps(method)
    def contained(self: "PassReporter", *args: object, **kwargs: object) -> None:
        try:
            method(self, *args, **kwargs)
        except Exception as error:  # the boundary between reporting and the pass: reporting never stops attribution
            self._log.drop(error)  # logs the error class only, since a traceback can show a rejected value

    return contained


class _Heartbeat:
    """Call ``beat`` every ``seconds`` on a daemon thread, which never delays the exit of the process, until stopped."""

    def __init__(self, beat: Callable[[], None], seconds: float) -> None:
        self._beat = beat
        self._seconds = seconds
        self._stopped = threading.Event()
        self._thread = threading.Thread(target=self._run, name="reporting-heartbeat", daemon=True)

    def start(self) -> None:
        """Start the thread."""
        self._thread.start()

    def stop(self) -> None:
        """Stop the thread after any beat in progress, without waiting for it."""
        self._stopped.set()

    def _run(self) -> None:
        while not self._stopped.wait(self._seconds):
            self._beat()


class _StageClock:
    """Measure the time spent in each stage with a monotonic clock, from the stage that it is made in.

    A stage lasts until the next one starts or the clock stops.
    """

    def __init__(self, stage: Stage) -> None:
        self.stage = stage
        self._started_ns = self._since_ns = monotonic_ns()
        self._ns: Counter[Stage] = Counter()

    def enter(self, stage: Stage) -> None:
        """End the current stage, and start ``stage``."""
        self._lap()
        self.stage = stage

    def stop(self) -> tuple[dict[Stage, int], int]:
        """End the current stage; return the milliseconds in each stage entered, in the order entered, and in all.

        Each is rounded down from the same readings, so a stage entered for under a millisecond has 0.
        """
        stopped_ns = self._lap()
        stage_ms = {stage: ns // _NS_PER_MS for stage, ns in self._ns.items()}
        return stage_ms, (stopped_ns - self._started_ns) // _NS_PER_MS

    def _lap(self) -> int:
        """Add the time since the last reading to the current stage, and return the reading."""
        now_ns = monotonic_ns()
        self._ns[self.stage] += now_ns - self._since_ns
        self._since_ns = now_ns
        return now_ns


def _execution_identity(ctx: Mapping[str, object]) -> ExecutionIdentity:
    """Return the identity of the execution of ``ctx``: each of its values that records accept as an identifier.

    The values are copied unchanged, and any other is left out, never replaced. So without a valid ``id`` the identity
    has no ``context_id``, which ``ExecutionIdentity`` requires, and the records of the execution cannot be built.
    """
    return cast(ExecutionIdentity, {name: ctx[key] for name, key in _EXECUTION_KEYS if is_identifier(ctx.get(key))})


class _Execution:
    """The execution in processing: its identity, the clock of its stages, and its observations not yet sent."""

    def __init__(self, ctx: Mapping[str, object]) -> None:
        self.identity = _execution_identity(ctx)
        self.clock = _StageClock(Stage.COLLECT)
        self.unsent: list[tuple[str, int]] = []  # each evidence source with observations not yet sent, and how many


@runtime_checkable
class SkipCountingAdapter(Protocol):
    """An execution context adapter that counts the events that its last discovery skipped on purpose.

    Once a discovery returns, ``last_discovery_stats`` counts the events of each
    ``attribution_blueprint.operations.SkippedEventReason`` that it read and did not return. Operational reporting
    gives these counts as ``skipped_events`` in the pass's ``pass_finished`` record.
    """

    last_discovery_stats: Mapping[str, int]


class PassReporter:
    """Report one pass in records and metrics, as the orchestrator tells it: its start, executions and end.

    Heartbeats come from the reporter itself: a timer thread, and one when discovery returns. A pass whose
    configuration never ran is reported by ``skipped`` instead.
    """

    def __init__(
        self,
        settings: ReportingSettings,
        log: RecordLog,
        config_name: str | None,
        adapters: Sequence["ExecutionContextAdapter"],
    ) -> None:
        self._settings = settings
        self._log = log
        log.add_config(config_name)
        self._config = _config_label(config_name)
        self._pass_id: str | None = None
        self._metrics = PassMetrics(installation=settings.installation_id, config=self._config)
        self._counting = [adapter for adapter in adapters if isinstance(adapter, SkipCountingAdapter)]
        self._seq = 0
        self._clock = _StageClock(Stage.DISCOVER)
        # None between executions, and while one runs whose start failed before it was noted.
        self._execution: _Execution | None = None
        self._stopped_in: Stage | None = None  # the stage of the pass when its outputs start to close
        self._discovered: int | None = None
        # Orders the seq of the records of the pass, and pairs each heartbeat's stage with its progress_at, since the
        # heartbeat thread also writes records. Re-entrant, so a method that holds it can call another that takes it.
        self._lock = threading.RLock()
        self._finished = False
        self._stats: Mapping[str, int] | None = None
        self._progress_at: datetime | None = None
        self._snapshot = self._pass_counts(dict.fromkeys(Count, 0))
        self._heartbeat = _Heartbeat(self.beat, settings.heartbeat_seconds)

    @_contained
    def pass_started(self) -> None:
        """Report that the pass started, as its first record, then start its heartbeats."""
        self._report_start()
        self._heartbeat.start()

    @_contained
    def skipped(self) -> None:
        """Report that the configuration of the pass never ran, as the only record of the pass."""
        self._pass_id = uuid.uuid4().hex
        self._emit(Kind.PASS_FINISHED, "skipped")
        self._metrics.skipped()

    @_contained
    def discovered(self, stats: Mapping[str, int], *, incomplete: bool) -> None:
        """Note how many executions discovery returned, or that it did not complete, which is progress; then beat."""
        self._discovered = None if incomplete else stats["attempted"]
        self._stats = stats
        self._progressed()
        self.beat()

    @_contained
    def context_started(self, ctx: ExecutionContext) -> None:
        """Report that processing of an execution began, in its collect stage."""
        self._enter(Stage.COLLECT)
        self._execution = _Execution(ctx)
        self._emit(Kind.CONTEXT_STARTED, "started", execution=self._execution.identity)

    @_contained
    def collected(self, collector: EvidenceCollector, report: ConnectorReport, error: Exception | None) -> None:
        """Report how the collection of one evidence source of the execution in processing ended, and why."""
        if self._execution is None:  # its start failed before the execution was noted, so the record cannot name it
            self._log.drop(InvalidRecordError())
            return
        # First, so that an evidence record that cannot be built does not also lose its source's ingestion record.
        if report["observation_count"] > 0:
            self._execution.unsent.append((report["source"], report["observation_count"]))
        status, reason = evidence_outcome(collector, report, error)
        record = self._emit(
            Kind.EVIDENCE,
            status,
            execution=self._execution.identity,
            evidence_source=report["source"],
            counts={EvidenceCount.OBSERVATIONS_COLLECTED: report["observation_count"]},
            reason=reason,
        )
        self._metrics.collected(record)

    @_contained
    def entered(self, stage: Stage) -> None:
        """Note the stage of the execution in processing."""
        self._enter(stage)
        if self._execution is not None:
            self._execution.clock.enter(stage)

    @_contained
    def ingested(self, report: IngestionReport) -> None:
        """Report what the Attribution Service did with the observations of one evidence source, if it collected any."""
        if report["attempted"] == 0:
            return
        if self._execution is None:  # its start failed before the execution was noted, so the record cannot name it
            self._log.drop(InvalidRecordError())
            return
        self._execution.unsent.remove((report["source"], report["attempted"]))
        status, counts = ingestion_outcome(report)
        record = self._emit(
            Kind.INGESTION, status, execution=self._execution.identity, evidence_source=report["source"], counts=counts
        )
        self._metrics.ingested(record)

    @_contained
    def context_finished(self, outcome: Count, error: Exception | None = None) -> None:
        """Report that processing of the execution ended with ``outcome``, which is progress, in the stage it reached.

        Observations that were never sent are reported ``not_sent`` first.
        """
        self._progressed()
        execution, self._execution = self._execution, None
        if execution is None:  # its start failed before the execution was noted, so the end record cannot name it
            self._log.drop(InvalidRecordError())
            return
        stage_ms, duration_ms = execution.clock.stop()
        for source, collected in execution.unsent:
            self._not_sent(execution.identity, source, collected)
        fields: dict[str, object] = {}
        if error is not None:
            fields["reason"] = error_reason(error_code(error), error)
        elif outcome is Count.FAILED:
            fields["reason"] = {"code": ReasonCode.VERDICT_FAILED}
        self._emit(
            Kind.CONTEXT_FINISHED,
            outcome,
            execution=execution.identity,
            stage=execution.clock.stage,
            stage_ms=stage_ms,
            duration_ms=duration_ms,
            **fields,
        )
        self._metrics.timed(stage_ms)

    @_contained
    def closing_outputs(self) -> None:
        """Count the time that the pass spends closing its outputs, such as flushing them, in its output stage.

        The stage that the pass reports if it fails stays the one where it stopped, and progress does not move.
        """
        self._stopped_in = self._clock.stage  # the outputs close after whatever stopped the pass
        self._clock.enter(Stage.OUTPUT)
        self._metrics.entered(Stage.OUTPUT)

    @_contained
    def beat(self) -> None:
        """Report that the pass is still running, with when it last progressed and its counts then."""
        with self._lock:
            if self._finished:
                return
            fields: dict[str, object] = {"stage": self._clock.stage}
            if self._progress_at is not None:
                fields["progress_at"] = utc_timestamp(self._progress_at)
            self._write(Kind.HEARTBEAT, "running", **fields, counts=self._snapshot)

    @_contained
    def pass_finished(self, stats: Mapping[str, int], *, error: BaseException | None = None) -> None:
        """Report how the pass ended: interrupted, stopped by ``error``, discovery incomplete, or as ``stats`` say."""
        with self._lock:  # first, so that no heartbeat follows, even if the record cannot be built
            self._finished = True
        self._heartbeat.stop()
        fields: dict[str, object] = {"counts": self._pass_counts(stats)}
        if self._counting:
            fields["skipped_events"] = self._skipped_events()
        stage = self._clock.stage if self._stopped_in is None else self._stopped_in
        if isinstance(error, KeyboardInterrupt):
            self._finish("interrupted", stage=stage, **fields)
            return
        if error is not None:
            self._finish("failed", stage=stage, reason=error_reason(error_code(error), error), **fields)
            return
        if self._discovered is None:  # discovery returned, but did not complete
            self._finish("failed", stage=Stage.DISCOVER, reason={"code": ReasonCode.DISCOVERY_INCOMPLETE}, **fields)
            return
        status, code = pass_outcome(stats)
        if code is not None:
            fields["reason"] = {"code": code}
        self._finish(status, **fields)

    @_contained
    def _report_start(self) -> None:
        """Report the start of the pass, contained on its own so that its failure costs no heartbeats."""
        self._pass_id = uuid.uuid4().hex  # inside the boundary, so a failure drops the record and is counted
        self._emit(Kind.PASS_STARTED, "started")
        self._metrics.started()

    def _enter(self, stage: Stage) -> None:
        """Note that the pass is in ``stage`` now, which is progress."""
        with self._lock:  # so that no heartbeat pairs the new stage with the progress before it
            self._progressed()
            self._clock.enter(stage)
            self._metrics.entered(stage)

    @_contained
    def _progressed(self) -> None:
        """Note that the pass progressed now, and its counts then, for its next heartbeats and its metrics."""
        with self._lock:
            self._progress_at, self._snapshot = datetime.now(UTC), self._pass_counts(self._stats)
            self._metrics.progressed(self._snapshot, self._progress_at.timestamp())

    def _pass_counts(self, stats: Mapping[str, int]) -> dict[str, int | None]:
        """Return the pass's ``counts`` from its run statistics, with ``discovered`` None when it was not measured."""
        return {name: self._discovered if name is Count.DISCOVERED else stats[name] for name in Count}

    def _skipped_events(self) -> dict[str, int | None]:
        """Return the counts of the events that discovery skipped, by reason, summed over the adapters.

        Each is None when discovery did not return or did not complete. A reason is None when an adapter gives no
        mapping, leaves the reason out, or gives it a count that records do not accept.
        """
        if self._discovered is None:
            return dict.fromkeys(SkippedEventReason)
        given = [adapter.last_discovery_stats for adapter in self._counting]
        return {
            reason: sum(stats[reason] for stats in given)
            if all(isinstance(stats, Mapping) and is_count(stats.get(reason)) for stats in given)
            else None
            for reason in SkippedEventReason
        }

    @_contained
    def _not_sent(self, execution: ExecutionIdentity, source: str, collected: int) -> None:
        """Report that the ``collected`` observations of ``source`` were never sent, so every other count is 0."""
        counts = dict.fromkeys(EvidenceCount, 0) | {EvidenceCount.OBSERVATIONS_COLLECTED: collected}
        record = self._emit(Kind.INGESTION, "not_sent", execution=execution, evidence_source=source, counts=counts)
        self._metrics.ingested(record)

    def _finish(self, status: str, **fields: object) -> None:
        stage_ms, duration_ms = self._clock.stop()
        record = self._emit(Kind.PASS_FINISHED, status, stage_ms=stage_ms, duration_ms=duration_ms, **fields)
        self._metrics.finished(record)

    def _emit(self, kind: Kind, status: str, **fields: object) -> OperationalRecord:
        with self._lock:
            return self._write(kind, status, **fields)

    def _write(self, kind: Kind, status: str, **fields: object) -> OperationalRecord:
        """Number, build and write a record. The caller holds the lock."""
        seq, self._seq = self._seq, self._seq + 1  # taken before the record is built, so a dropped record leaves a gap
        record = new_record(
            kind,
            installation_id=self._settings.installation_id,
            component=Component.BLUEPRINT,
            path=self._settings.path,
            status=status,
            pass_id=self._pass_id,
            seq=seq,
            config=self._config,
            **fields,
        )
        self._log.write(record)
        return record


def pass_observer(
    settings: ReportingSettings | None,
    logs: RecordLogs,
    config_name: str | None,
    adapters: Sequence["ExecutionContextAdapter"],
) -> PassObserver:
    """Return the observer that reports a pass of the configuration ``config_name``, or NO_REPORTING if it is off.

    ``adapters`` are the execution context adapters of the pass, whose skipped events it reports. An observer that
    reports is for one pass only, so each pass gets its own.
    """
    if settings is None:
        return NO_REPORTING
    return PassReporter(settings, logs.get(settings.log_file), config_name, adapters)


def report_skipped(settings: ReportingSettings | None, logs: RecordLogs, config_name: str | None) -> None:
    """Report that a configuration never ran, if reporting is on, as a pass with one record.

    ``config_name`` is None without a configuration file. A name that is not a label is left out with a warning.
    """
    if settings is not None:
        PassReporter(settings, logs.get(settings.log_file), config_name, ()).skipped()


def pass_outcome(stats: Mapping[str, int]) -> tuple[str, ReasonCode | None]:
    """Return the status and reason code of a pass whose discovery completed, from its counts."""
    # Every discovered execution starts in a pass that ends normally, so started equals the discovered count here.
    if stats[Count.STARTED] == 0:
        return "no_work", None
    status = "partial" if stats[Count.SUCCEEDED] > 0 else "failed"
    if stats[Count.FAILED] > 0:
        return status, ReasonCode.CONTEXTS_FAILED
    if stats[Count.ATTRIBUTED] > stats[Count.SUCCEEDED]:
        return status, ReasonCode.NO_OUTPUT_ACCEPTED
    if stats[Count.SUCCEEDED] > 0:
        return "succeeded", None
    return "failed", ReasonCode.SESSION_CONFLICT


def error_code(error: BaseException) -> ReasonCode:
    """Return the reason code of an error that ended a pass or the processing of an execution."""
    if isinstance(error, FileNotFoundError):
        return ReasonCode.MISSING_FILE
    if isinstance(error, PermissionError):
        return ReasonCode.PERMISSION_DENIED
    if isinstance(error, TimeoutError | subprocess.TimeoutExpired):
        return ReasonCode.TIMEOUT
    return ReasonCode.EXCEPTION


def evidence_outcome(
    collector: EvidenceCollector, report: ConnectorReport, error: Exception | None
) -> tuple[str, Reason | None]:
    """Return the status and reason of the evidence record of one collection, from its report and error, if any."""
    if error is not None:
        return "collection_failed", _collection_reason(error)
    if report["status"] == "partial" or collector.truncated:
        if collector.first_failure is not None:
            return "partial", _collection_reason(collector.first_failure)
        return "partial", {"code": ReasonCode.TRUNCATED} if collector.truncated else None
    if report["observation_count"] > 0:
        return "ok", None
    return "empty", {"code": ReasonCode.NOT_QUERIED} if collector.not_queried else None


def ingestion_outcome(report: IngestionReport) -> tuple[str, dict[str, int | None]]:
    """Return the status and counts of the ingestion record of one evidence source, from its ingestion report.

    The entry counts are None when an observation is uncertain, since what the Service did with its entries is unknown.
    """
    uncertain = report["failed"] - report["rejected"] - report["invalid"]  # sends that failed without a 4xx answer
    filtered = report["dropped"].get(DropReason.PRE_FILTERED, 0)
    entries: dict[str, int | None] = {
        EvidenceCount.ENTRIES_ACCEPTED: report["accepted"],
        EvidenceCount.ENTRIES_FILTERED: filtered,
        EvidenceCount.ENTRIES_DROPPED: sum(report["dropped"].values()) - filtered,
    }
    observations = {
        EvidenceCount.OBSERVATIONS_COLLECTED: report["attempted"],
        EvidenceCount.OBSERVATIONS_INVALID: report["invalid"],
        EvidenceCount.OBSERVATIONS_REJECTED: report["rejected"],
        EvidenceCount.OBSERVATIONS_DUPLICATE: report["duplicates"],
        EvidenceCount.OBSERVATIONS_UNCERTAIN: uncertain,
    }
    return _INGESTION_STATUSES[report["status"]], observations | (dict.fromkeys(entries) if uncertain else entries)


def _collection_reason(error: Exception) -> Reason:
    """Return the reason of a collection that ``error`` failed, or made partial, with its HTTP error status, if any."""
    return error_reason(collection_code(error), error, http_status=_http_status(error))


def collection_code(error: Exception) -> ReasonCode:
    """Return the reason code of an error that a collector raised, or of the first failure of a partial collection."""
    status = _http_status(error)
    if status in _DENIED_STATUSES:
        return ReasonCode.PERMISSION_DENIED
    if status in _UNAVAILABLE_STATUSES:
        return ReasonCode.UNAVAILABLE
    if isinstance(error, requests.Timeout) or _read_timed_out(error):
        return ReasonCode.TIMEOUT
    # RetryError: retries of HTTP 429, 502, 503 or 504 answers ran out. Python's ConnectionError: a source such as the
    # Kubernetes API server could not be reached.
    if isinstance(error, requests.ConnectionError | requests.exceptions.RetryError | ConnectionError):
        return ReasonCode.UNAVAILABLE
    if isinstance(error, MCAError):
        return ReasonCode.CONFIGURATION
    return error_code(error)


def _http_status(error: Exception) -> int | None:
    """Return the HTTP status of the source's response when ``error`` is a Requests error that carries one."""
    response = error.response if isinstance(error, requests.RequestException) else None
    return None if response is None else response.status_code


def _read_timed_out(error: Exception) -> bool:
    """Return True if ``error`` is a Requests connection error for a read that timed out.

    Requests raises one when a read of the answer's body times out, and when urllib3 retried a read that timed out until
    its retries ran out. Not for any urllib3 timeout: its errors for a refused connection or a failed name lookup are
    timeouts by type too.
    """
    cause = error.args[0] if isinstance(error, requests.ConnectionError) and error.args else None
    if isinstance(cause, MaxRetryError):
        cause = cause.reason
    return isinstance(cause, ReadTimeoutError)
