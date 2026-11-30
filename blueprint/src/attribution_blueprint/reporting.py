# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Report what a Blueprint pass did as operational records, one JSON line each, for a log collector to pick up.

Reporting is off unless ``[reporting] installation_id`` is set. It observes
the pass and never changes it: job selection, verdicts, outputs and exit codes
are the same with reporting on or off, and a record that cannot be built or
written is dropped with a warning instead of stopping attribution. The format
of the records is ``attribution_blueprint.operations``; its field reference is
``blueprint/docs/operational_status.md``.
"""

from __future__ import annotations

import functools
import json
import os
import re
import sys
import threading
import uuid
from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from time import monotonic_ns, time
from typing import Any, TextIO

import requests
import urllib3
from loguru import logger
from opentelemetry import metrics

from attribution_blueprint.build_info import installed_version
from attribution_blueprint.exceptions import TruncatedCollectionError
from attribution_blueprint.operations import (
    Component,
    InvalidRecordError,
    Kind,
    Operation,
    Reason,
    ReasonCode,
    SignalSource,
    Stage,
    is_identifier,
    is_label,
    is_name,
    is_timezone,
    is_version,
    new_record,
    redact_text,
    safe_reason,
    utc_timestamp,
    validate_record,
)
from attribution_blueprint.result import ConnectorReport, IngestionReport

# Most severe first, as the pass summaries of the format rank them.
_EVIDENCE_SEVERITY = ("collection_failed", "not_sent", "unavailable", "rejected", "truncated", "partial", "empty", "ok")
_DELIVERY_SEVERITY = ("failed", "uncertain", "acknowledged")
# How an IngestionReport status reads as an evidence status once observations were sent.
_SENT_EVIDENCE = {"ok": "ok", "partial": "partial", "error": "not_sent", "empty": "rejected"}
_EVIDENCE_REASONS = {
    "not_sent": ReasonCode.INGEST_FAILED,
    "rejected": ReasonCode.ENTRIES_DROPPED,
    "empty": ReasonCode.NO_OBSERVATIONS,
}
_OPERATION_BY_STAGE = {
    Stage.DISCOVER: Operation.DISCOVER,
    Stage.COLLECT: Operation.COLLECT,
    Stage.ATTRIBUTE: Operation.ATTRIBUTE,
    Stage.OUTPUT: Operation.WRITE,
}
_PASS_COUNTS = ("discovered", "attempted", "succeeded", "failed", "conflicted", "finished")
_EXECUTION_KEYS = (
    ("context_id", "id"),
    ("scheduler", "scheduler"),
    ("job_id", "job_id"),
    ("attempt_id", "attempt_id"),
    ("cluster", "cluster"),
)
_dropped = metrics.get_meter("attribution_blueprint").create_counter(
    "attribution.reporting.dropped", unit="{record}", description="Operational records that could not be written."
)


class _LastDrop:
    """When a record was last dropped, as a gauge that one pushed sample is enough to alert on.

    A counter needs two samples in a window before ``increase()`` sees a drop, which a short run that drops records
    once never gives. The gauge reports nothing until the first drop.
    """

    def __init__(self) -> None:
        self._at: float | None = None
        metrics.get_meter("attribution_blueprint").create_observable_gauge(
            "attribution.reporting.last_dropped.timestamp",
            callbacks=[self._observe],
            unit="s",
            description="Unix time an operational record was last dropped.",
        )

    def mark(self) -> None:
        self._at = time()

    def _observe(self, _options: metrics.CallbackOptions) -> list[metrics.Observation]:
        return [] if self._at is None else [metrics.Observation(self._at)]


_last_drop = _LastDrop()
DEFAULT_HEARTBEAT_SECONDS = 60
MAX_HEARTBEAT_SECONDS = 3600
_MAX_SELECTOR_IDS = 100
_MAX_COUNTS = 32
_NOT_A_NAME = re.compile(r"[^a-z0-9_]+")


def _contained(method: Callable[..., None]) -> Callable[..., None]:
    """Keep a reporting failure inside the reporter: it is counted as a dropped record and never raised."""

    @functools.wraps(method)
    def contained(self: Any, *args: Any, **kwargs: Any) -> None:
        try:
            method(self, *args, **kwargs)
        except Exception as error:  # reporting never stops attribution
            self.contain(error)

    return contained


@dataclass(frozen=True)
class ReportingSettings:
    """The ``[reporting]`` settings. Reporting is on when an installation ID is set."""

    installation_id: str
    path: str | None = None
    log_file: str | None = None
    environment: str | None = None
    cluster: str | None = None
    heartbeat_seconds: int = DEFAULT_HEARTBEAT_SECONDS

    @classmethod
    def from_section(cls, section: Mapping[str, Any] | None) -> ReportingSettings | None:
        """Return the settings, or None when reporting is off. Raises ValueError for invalid settings.

        The labels are checked as records check them, including the scan for
        credential-like text, so a pass never starts with settings that would
        make every record invalid. The message never quotes a rejected value.
        """
        if not section:
            return None
        installation_id = section.get("installation_id")
        if installation_id is None:
            raise ValueError("reporting.installation_id is required when any reporting setting is set")
        settings = cls(
            installation_id=str(installation_id),
            path=_optional_text(section, "path"),
            log_file=_optional_text(section, "log_file"),
            environment=_optional_text(section, "environment"),
            cluster=_optional_text(section, "cluster"),
            heartbeat_seconds=_heartbeat_seconds(section.get("heartbeat_seconds")),
        )
        probe = {
            "schema_version": "1",
            "record_id": "settings-check",
            "kind": Kind.PASS_STARTED.value,
            "installation_id": settings.installation_id,
            "component": Component.BLUEPRINT.value,
            "source": "report",
            "status": "started",
            "observed_at": utc_timestamp(),
            "pass_id": "settings-check",
            "seq": 0,
            **({} if settings.path is None else {"path": settings.path}),
            **({} if settings.environment is None else {"environment": settings.environment}),
        }
        problems = validate_record(probe)
        if settings.cluster is not None and not is_label(settings.cluster):
            problems.append("cluster must be a label of letters, digits, '.', '_' and '-', at most 64 characters")
        if problems:
            raise ValueError("invalid [reporting] settings: " + "; ".join(problems))
        if settings.log_file == "":
            raise ValueError("reporting.log_file must not be empty; leave it out to report to stderr")
        return settings


class SettingSource(StrEnum):
    """Where an effective setting came from, highest precedence first."""

    CLI = "CLI"
    ENVIRONMENT = "environment"
    TOML = "TOML"
    DEFAULT = "default"


# The ``[reporting]`` settings that say which installation, path, environment and cluster a pass reports as.
IDENTITY_SETTINGS = ("installation_id", "path", "environment", "cluster")


def identity_sources(
    merged: Mapping[str, Any], env: Mapping[str, Any], cli: Mapping[str, Any]
) -> dict[str, SettingSource]:
    """Return where each identity setting came from, by the precedence ``CLI > environment > TOML > default``.

    ``merged`` is the configuration after merging, and ``env`` and ``cli`` the settings that the environment and the
    command line gave, so a setting in ``merged`` that neither gave came from the TOML file.
    """
    sources: dict[str, SettingSource] = {}
    for key in IDENTITY_SETTINGS:
        if key in (cli.get("reporting") or {}):
            sources[key] = SettingSource.CLI
        elif key in (env.get("reporting") or {}):
            sources[key] = SettingSource.ENVIRONMENT
        elif (merged.get("reporting") or {}).get(key) is not None:
            sources[key] = SettingSource.TOML
        else:
            sources[key] = SettingSource.DEFAULT
    return sources


def log_identity(settings: ReportingSettings | None, scope: PassScope, sources: Mapping[str, SettingSource]) -> None:
    """Log, at the start of a pass, the identity its records and metrics carry and where each part came from.

    The values are labels that ``ReportingSettings`` has checked, so the line holds no credential.
    """
    parts = [
        _described(key, None if settings is None else getattr(settings, key), sources.get(key, SettingSource.DEFAULT))
        for key in IDENTITY_SETTINGS
    ]
    parts.append(_config_described(scope.config))
    state = "on" if settings is not None else "off"
    logger.info(f"operational reporting {state}, identity: {', '.join(parts)}")
    if scope.config is not None and not is_label(scope.config):
        logger.warning(
            f"configuration file '{scope.config}.toml': its name is not a label of letters, digits, '.', '_' and '-' "
            "starting with a letter or digit and at most 64 characters, so records and metrics carry no config"
        )


def _config_described(config: str | None) -> str:
    if config is None:
        return _described("config", None, "no configuration file")
    if not is_label(config):
        return _described("config", None, "file name is not a label")
    return _described("config", config, "file name")


def _described(name: str, value: str | None, source: str) -> str:
    return f"{name} unset ({source})" if value is None else f"{name}={value} ({source})"


def _optional_text(section: Mapping[str, Any], key: str) -> str | None:
    return None if section.get(key) is None else str(section[key])


def _heartbeat_seconds(value: Any) -> int:
    """Return the heartbeat interval; 0 turns heartbeats off."""
    if value is None:
        return DEFAULT_HEARTBEAT_SECONDS
    try:
        seconds = int(str(value))
    except ValueError:
        seconds = -1
    if not 0 <= seconds <= MAX_HEARTBEAT_SECONDS:
        raise ValueError(f"reporting.heartbeat_seconds must be a whole number from 0 to {MAX_HEARTBEAT_SECONDS}")
    return seconds


class RecordLog:
    """Append records as JSON lines to a file, or to stderr when no file is set. Never raises.

    A record that cannot be written is dropped and counted; the first drop is
    logged as a warning, and ``close`` logs how many were dropped. Each line is
    flushed when written, so a pass that is killed loses at most the record
    being written.
    """

    def __init__(self, log_file: str | None) -> None:
        self._log_file = log_file
        self._stream: TextIO | None = None
        self.dropped = 0

    def write(self, record: Mapping[str, Any]) -> None:
        try:
            stream = self._open()
            stream.write(json.dumps(record, separators=(",", ":")) + "\n")
            stream.flush()
        except (OSError, ValueError) as error:
            self._drop(error)

    def drop(self, error: BaseException) -> None:
        """Count a record that could not be built, so its loss is reported with the others."""
        self._drop(error)

    def close(self) -> None:
        if self._stream is not None and self._log_file is not None:
            try:
                self._stream.close()
            except OSError as error:
                self._drop(error)
        self._stream = None
        if self.dropped:
            logger.warning(f"operational reporting dropped {self.dropped} records")

    def _open(self) -> TextIO:
        if self._log_file is None:
            return sys.stderr
        if self._stream is None:
            self._stream = open(self._log_file, "a", encoding="utf-8")  # noqa: SIM115 - kept open for the pass
            # A line cut short by an earlier run, such as on a full disk, must not swallow this run's first record.
            if _ends_mid_line(self._log_file):
                self._stream.write("\n")
        return self._stream

    def _drop(self, error: BaseException) -> None:
        self.dropped += 1
        _dropped.add(1)
        _last_drop.mark()
        if self.dropped == 1:
            logger.warning(f"operational reporting failed, records are dropped: {redact_text(str(error))}")


def _ends_mid_line(path: str) -> bool:
    """Whether the file at ``path`` is not empty and does not end with a newline."""
    with open(path, "rb") as file:
        if file.seek(0, os.SEEK_END) == 0:
            return False
        file.seek(-1, os.SEEK_END)
        return file.read(1) != b"\n"


class RecordLogs:
    """One ``RecordLog`` per destination for a whole invocation, so passes of several configurations share it."""

    def __init__(self) -> None:
        self._logs: dict[str | None, RecordLog] = {}

    def get(self, log_file: str | None) -> RecordLog:
        if log_file not in self._logs:
            self._logs[log_file] = RecordLog(log_file)
        return self._logs[log_file]

    def close(self) -> None:
        for log in self._logs.values():
            log.close()


@dataclass(frozen=True)
class PassScope:
    """What a pass was asked to cover: the configuration, the window or job selectors, and the time zone."""

    config: str | None = None
    since: datetime | None = None
    until: datetime | None = None
    ids: list[str] | None = None
    nodelist: list[str] | None = None
    not_configured: bool = False

    def fields(self) -> dict[str, Any]:
        """Return the scope as record fields, leaving out what the format cannot hold."""
        fields: dict[str, Any] = {}
        if self.since is not None and self.until is not None:
            fields["window"] = {"start": utc_timestamp(self.since), "end": utc_timestamp(self.until)}
        zone = os.environ.get("TZ")
        if is_timezone(zone):
            fields["timezone"] = zone
        selectors: dict[str, Any] = {}
        if self.ids and len(self.ids) <= _MAX_SELECTOR_IDS and all(is_identifier(i) for i in self.ids):
            selectors["ids"] = list(self.ids)
        if self.nodelist and len(self.nodelist) == 1 and is_identifier(self.nodelist[0]):
            selectors["nodelist"] = self.nodelist[0]
        if selectors:
            fields["selectors"] = selectors
        return fields


class PassReporter:
    """Report one pass: its start, each workload attempt, the pass summaries and its end."""

    def __init__(
        self,
        settings: ReportingSettings,
        log: RecordLog,
        scope: PassScope,
        destinations: Mapping[int, str] | None = None,
        producer_id: str | None = None,
        config_fingerprint: str | None = None,
    ) -> None:
        self._log = log
        self._scope = scope
        self._destinations = dict(destinations or {})
        self._seq = 0
        self._common: dict[str, Any] = {
            "installation_id": settings.installation_id,
            "component": Component.BLUEPRINT,
            "pass_id": uuid.uuid4().hex,
            **({} if settings.path is None else {"path": settings.path}),
            **({} if settings.environment is None else {"environment": settings.environment}),
            **({"config": scope.config} if is_label(scope.config) else {}),
            **({"producer_id": producer_id} if is_identifier(producer_id) else {}),
            **({"component_version": installed_version()} if is_version(installed_version()) else {}),
        }
        self._started_ns = monotonic_ns()
        self.stage = Stage.DISCOVER
        self.stage_ms: Counter[Stage] = Counter()
        self.counts: Counter[str] = Counter()
        self._evidence: dict[tuple[str, str | None], Counter[str]] = {}
        self._delivery: dict[str, Counter[str]] = {}
        self._close_failures: dict[str, BaseException] = {}
        self._finished = False
        self.cluster = settings.cluster
        self._fingerprint = {"config_fingerprint": config_fingerprint} if is_label(config_fingerprint) else {}
        self._lock = threading.Lock()
        self._heartbeat = _Heartbeat(self, settings.heartbeat_seconds)

    # --- the pass ----------------------------------------------------------

    @_contained
    def started(self) -> None:
        self.emit(Kind.PASS_STARTED, "started", **self._scope.fields(), **self._fingerprint)
        self._heartbeat.start()

    def beat(self) -> None:
        """Report that the pass is still running, with its cumulative counts. Proves liveness, not progress.

        The check and the write share the lock with ``_finish``, so no heartbeat follows ``pass_finished``.
        """
        with self._lock:
            if self._finished:
                return
            self._write(Kind.HEARTBEAT, "running", stage=self.stage, counts={n: self.counts[n] for n in _PASS_COUNTS})

    @_contained
    def discovered(self, count: int, contexts: Iterable[Mapping[str, Any]] = ()) -> None:
        # Discovery is the first stage, so it has taken all the time since the pass started.
        self.stage_ms[Stage.DISCOVER] = _elapsed_ms(self._started_ns)
        self.counts["discovered"] = count

    def attempt(self, ctx: Mapping[str, Any]) -> AttemptReporter | _NoAttempt:
        self.counts["attempted"] += 1
        try:
            return AttemptReporter(self, ctx)
        except Exception as error:  # reporting never stops attribution
            self.contain(error)
            return NoReporting.ATTEMPT

    def contain(self, error: Exception) -> None:
        """Count a reporting failure as a dropped record instead of letting it reach the pass."""
        self._log.drop(error)

    @_contained
    def output_closed(self, sink: object, error: BaseException) -> None:
        self._close_failures[self.destination(sink)] = error

    @_contained
    def finish(self) -> None:
        """Report the end of a pass that ran to completion, with the status its attempts give it."""
        status, code, stage = pass_outcome(self.counts, not_configured=self._scope.not_configured)
        self._finish(status, stage=stage, reason=None if code is None else safe_reason(code))

    @_contained
    def finish_incomplete_discovery(self) -> None:
        self._finish("failed", stage=Stage.DISCOVER, reason=safe_reason(ReasonCode.DISCOVERY_INCOMPLETE))

    @_contained
    def finish_raised(self, error: BaseException) -> None:
        """Report a pass that raised, or that was interrupted, at the stage it had reached."""
        self._finish("failed", stage=self.stage, reason=error_reason(error, self.stage))

    @_contained
    def skipped(self) -> None:
        """Report a configuration that never ran because an earlier one failed."""
        self._finish("skipped", reason=safe_reason(ReasonCode.EARLIER_CONFIG_FAILED), summaries=False)

    @_contained
    def service_probed(self, result: Any) -> None:
        """Report what a readiness probe of the Attribution Service found, as a probe record of that component."""
        fields: dict[str, Any] = {"duration_ms": result.duration_ms}
        if result.reason is not None:
            fields["reason"] = result.reason
        identity = {
            key: self._common[key]
            for key in ("installation_id", "environment", "producer_id", "config")
            if key in self._common
        }
        with self._lock:
            try:
                record = new_record(
                    Kind.PROBE,
                    component=Component.ATTRIBUTION_SERVICE,
                    status=result.status,
                    source=SignalSource.PROBE,
                    path=self._common.get("path"),
                    **identity,
                    **fields,
                )
            except InvalidRecordError as error:
                self._log.drop(error)
            else:
                self._log.write(record)

    # --- shared by attempts ------------------------------------------------

    def destination(self, sink: object) -> str:
        return self._destinations.get(id(sink), type(sink).__name__)

    def attempt_finished(self, status: str, stage_ms: Mapping[Stage, int]) -> None:
        self.counts["finished"] += 1
        self.counts[{"attributed": "succeeded"}.get(status, status)] += 1
        self.stage_ms.update(stage_ms)

    def evidence_seen(self, connector: str, evidence_source: str | None, status: str) -> None:
        self._evidence.setdefault((connector, evidence_source), Counter())[status] += 1

    def delivery_seen(self, destination: str, status: str) -> None:
        self._delivery.setdefault(destination, Counter())[status] += 1

    def emit(self, kind: Kind, status: str, **fields: Any) -> None:
        """Build and write one record of this pass. A record that breaks the format is dropped, never raised.

        The heartbeat thread also emits, so building, writing and numbering a record happen under one lock.
        """
        with self._lock:
            self._write(kind, status, **fields)

    # --- internals ---------------------------------------------------------

    def _write(self, kind: Kind, status: str, **fields: Any) -> None:
        """Build, write and number one record. The caller holds ``_lock``."""
        try:
            record = new_record(kind, status=status, seq=self._seq, **self._common, **fields)
        except InvalidRecordError as error:
            self._log.drop(error)
        else:
            self._log.write(record)
        # A dropped record still takes its sequence number, so the gap shows that a record was lost.
        self._seq += 1

    def _finish(
        self, status: str, *, stage: Stage | None = None, reason: Reason | None = None, summaries: bool = True
    ) -> None:
        with self._lock:
            if self._finished:
                return
            self._finished = True
        self._heartbeat.stop()
        if summaries:
            self._report_summaries()
        fields: dict[str, Any] = {**self._scope.fields(), "duration_ms": _elapsed_ms(self._started_ns)}
        if summaries:
            fields["counts"] = {name: self.counts[name] for name in _PASS_COUNTS}
            fields["stage_ms"] = {stage: ms for stage, ms in self.stage_ms.items() if ms}
        if stage is not None:
            fields["stage"] = stage
        if reason is not None:
            fields["reason"] = reason
        self.emit(Kind.PASS_FINISHED, status, **fields)

    def _report_summaries(self) -> None:
        for (connector, evidence_source), statuses in self._evidence.items():
            status = _most_severe(statuses, _EVIDENCE_SEVERITY)
            counts = {f"contexts_{name}": count for name, count in statuses.items()}
            source = {"evidence_source": evidence_source} if evidence_source else {}
            self.emit(Kind.EVIDENCE, status, connector=connector, counts=counts, **source)
        for destination in dict.fromkeys([*self._delivery, *self._close_failures]):
            statuses = self._delivery.get(destination, Counter())
            counts = {name: statuses[name] for name in _DELIVERY_SEVERITY}
            reason = None
            close_error = self._close_failures.get(destination)
            if close_error is not None:
                statuses = statuses + Counter({delivery_status(close_error): 1})
                reason = safe_reason(ReasonCode.CLOSE_FAILED, close_error, operation=Operation.CLOSE)
            fields: dict[str, Any] = {"destination": destination, "counts": counts}
            if reason is not None:
                fields["reason"] = reason
            self.emit(Kind.DELIVERY, _most_severe(statuses, _DELIVERY_SEVERITY), **fields)


class _Heartbeat:
    """Emit a heartbeat record every interval while a pass runs, from a daemon thread that never blocks exit."""

    def __init__(self, pass_reporter: PassReporter, seconds: int) -> None:
        self._pass = pass_reporter
        self._seconds = seconds
        self._stopped = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._seconds > 0 and self._thread is None:
            self._thread = threading.Thread(target=self._run, name="reporting-heartbeat", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stopped.set()
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join(timeout=1)

    def _run(self) -> None:
        while not self._stopped.wait(self._seconds):
            try:
                self._pass.beat()
            except Exception as error:  # reporting never stops attribution
                self._pass.contain(error)


class AttemptReporter:
    """Report the processing of one workload attempt: its start, evidence, deliveries and end."""

    def __init__(self, pass_reporter: PassReporter, ctx: Mapping[str, Any]) -> None:
        self._pass = pass_reporter
        self._execution = _execution_identity(ctx, pass_reporter.cluster)
        self._started_ns = monotonic_ns()
        self._mark_ns = self._started_ns
        self._stage = Stage.COLLECT
        self._stage_ms: Counter[Stage] = Counter()
        self._finished = False
        self._cleanup_reason: Reason | None = None
        pass_reporter.stage = Stage.COLLECT
        pass_reporter.emit(Kind.CONTEXT_STARTED, "started", execution=self._execution, stage=Stage.COLLECT)

    def contain(self, error: Exception) -> None:
        self._pass.contain(error)

    @_contained
    def stage(self, stage: Stage) -> None:
        self._lap()
        self._stage = stage
        self._pass.stage = stage

    @_contained
    def evidence(
        self,
        framework: str,
        report: ConnectorReport,
        ingestion: IngestionReport,
        error: BaseException | None = None,
        *,
        collected_at: float,
    ) -> None:
        """Report one connector's evidence; ``framework`` is its configuration section, ``log`` or ``metrics``.

        ``collected_at``, the Unix time the collector returned, is for the metrics; records carry their own time.
        """
        connector, evidence_source = _connector_names(framework, report)
        status = evidence_status(report, ingestion, error)
        self._pass.evidence_seen(connector, evidence_source, status)
        fields: dict[str, Any] = {"connector": connector, "counts": _evidence_counts(ingestion)}
        if evidence_source:
            fields["evidence_source"] = evidence_source
        reason = evidence_reason(status, error)
        if reason is not None:
            fields["reason"] = reason
        self._pass.emit(Kind.EVIDENCE, status, execution=self._execution, **fields)

    @_contained
    def delivered(self, sink: object, error: BaseException | None = None, *, seconds: float) -> None:
        destination = self._pass.destination(sink)
        status = "acknowledged" if error is None else delivery_status(error)
        self._pass.delivery_seen(destination, status)
        fields: dict[str, Any] = {"destination": destination}
        if error is not None:
            code = ReasonCode.ACK_TIMEOUT if status == "uncertain" else ReasonCode.WRITE_FAILED
            fields["reason"] = safe_reason(code, error, operation=Operation.WRITE)
        self._pass.emit(Kind.DELIVERY, status, execution=self._execution, **fields)

    @_contained
    def attributed(self, accepted: bool) -> None:
        """Report a verdict that reached an output, or that no output accepted."""
        if accepted:
            self._finish("attributed")
        else:
            self._finish("failed", reason=safe_reason(ReasonCode.NO_OUTPUT_ACCEPTED))

    @_contained
    def verdict_failed(self) -> None:
        self._finish("failed", reason=safe_reason(ReasonCode.VERDICT_FAILED))

    @_contained
    def conflicted(self) -> None:
        self._finish("conflicted", reason=safe_reason(ReasonCode.SESSION_CONFLICT))

    @_contained
    def raised(self, error: BaseException) -> None:
        self._finish("failed", reason=error_reason(error, self._stage))

    @_contained
    def cleanup_failed(self, error: BaseException) -> None:
        """Note that the attempt's session could not be deleted; its end carries ``cleanup_failed``.

        The attempt's status does not change. A reason the end has of its own, such as a failed verdict, comes first.
        """
        self._cleanup_reason = safe_reason(ReasonCode.CLEANUP_FAILED, error)

    def _finish(self, status: str, reason: Reason | None = None) -> None:
        if self._finished:
            return
        self._finished = True
        self._lap()
        if reason is None:
            reason = self._cleanup_reason
        fields: dict[str, Any] = {
            "stage": self._stage,
            "stage_ms": {stage: ms for stage, ms in self._stage_ms.items() if ms},
            "duration_ms": _elapsed_ms(self._started_ns),
        }
        if reason is not None:
            fields["reason"] = reason
        self._pass.emit(Kind.CONTEXT_FINISHED, status, execution=self._execution, **fields)
        self._pass.attempt_finished(status, self._stage_ms)

    def _lap(self) -> None:
        now = monotonic_ns()
        self._stage_ms[self._stage] += (now - self._mark_ns) // 1_000_000
        self._mark_ns = now


class _NoAttempt:
    """Stands in for an AttemptReporter when reporting is off."""

    def stage(self, stage: Stage) -> None:
        pass

    def evidence(
        self,
        framework: str,
        report: ConnectorReport,
        ingestion: IngestionReport,
        error: BaseException | None = None,
        *,
        collected_at: float,
    ) -> None:
        pass

    def delivered(self, sink: object, error: BaseException | None = None, *, seconds: float) -> None:
        pass

    def attributed(self, accepted: bool) -> None:
        pass

    def verdict_failed(self) -> None:
        pass

    def conflicted(self) -> None:
        pass

    def raised(self, error: BaseException) -> None:
        pass

    def cleanup_failed(self, error: BaseException) -> None:
        pass


class NoReporting:
    """Stands in for a PassReporter when reporting is off, so the pass does no reporting work at all."""

    ATTEMPT = _NoAttempt()

    def started(self) -> None:
        pass

    def discovered(self, count: int, contexts: Iterable[Mapping[str, Any]] = ()) -> None:
        pass

    def attempt(self, ctx: Mapping[str, Any]) -> _NoAttempt:
        return self.ATTEMPT

    def output_closed(self, sink: object, error: BaseException) -> None:
        pass

    def finish(self) -> None:
        pass

    def finish_incomplete_discovery(self) -> None:
        pass

    def finish_raised(self, error: BaseException) -> None:
        pass

    def skipped(self) -> None:
        pass

    def service_probed(self, result: Any) -> None:
        pass


NO_REPORTING = NoReporting()


def start_pass(
    settings: ReportingSettings | None,
    logs: RecordLogs,
    scope: PassScope,
    outputs: Iterable[tuple[object, str]] = (),
    producer_id: str | None = None,
    config_fingerprint: str | None = None,
) -> PassReporter | NoReporting:
    """Return the reporter for one pass, after reporting its start; ``NO_REPORTING`` when reporting is off."""
    if settings is None:
        return NO_REPORTING
    reporter = PassReporter(
        settings,
        logs.get(settings.log_file),
        scope,
        destinations={id(sink): name for sink, name in outputs},
        producer_id=producer_id,
        config_fingerprint=config_fingerprint,
    )
    reporter.started()
    return reporter


def report_skipped(
    settings: ReportingSettings | None, logs: RecordLogs, scope: PassScope, producer_id: str | None = None
) -> None:
    """Report a configuration that never ran because an earlier one in the same invocation failed."""
    if settings is not None:
        PassReporter(settings, logs.get(settings.log_file), scope, producer_id=producer_id).skipped()


def pass_outcome(counts: Mapping[str, int], *, not_configured: bool) -> tuple[str, ReasonCode | None, Stage | None]:
    """Return the status, reason code and stage of a pass that ran to completion, from its attempt counts."""
    if not_configured:
        return "failed", ReasonCode.NOT_CONFIGURED, Stage.DISCOVER
    if counts.get("attempted", 0) == 0:
        return "no_work", None, None
    if counts.get("succeeded", 0) and counts.get("failed", 0):
        return "partial", ReasonCode.CONTEXTS_FAILED, None
    if counts.get("succeeded", 0):
        return "succeeded", None, None
    if counts.get("failed", 0):
        return "failed", ReasonCode.CONTEXTS_FAILED, None
    return "failed", ReasonCode.SESSION_CONFLICT, None


def error_reason(error: BaseException, stage: Stage) -> Reason:
    """Return the reason for an error raised at ``stage``: its transport code when known, otherwise ``exception``."""
    return safe_reason(error_code(error), error, operation=_OPERATION_BY_STAGE[stage])


def error_code(error: BaseException) -> ReasonCode:
    """Return the reason code for an error: its transport code when known, otherwise ``exception``."""
    if isinstance(error, KeyboardInterrupt):
        return ReasonCode.INTERRUPTED
    if isinstance(error, FileNotFoundError):
        return ReasonCode.MISSING_FILE
    if isinstance(error, PermissionError):
        return ReasonCode.PERMISSION_DENIED
    if isinstance(error, requests.Timeout | urllib3.exceptions.TimeoutError | TimeoutError):
        return ReasonCode.TIMEOUT
    if isinstance(error, requests.HTTPError):
        return ReasonCode.HTTP_ERROR
    if isinstance(error, requests.ConnectionError | urllib3.exceptions.HTTPError | ConnectionError):
        return ReasonCode.CONNECTION_FAILED
    return ReasonCode.EXCEPTION


def delivery_status(error: BaseException) -> str:
    """An output marks an error whose outcome is unknown, such as a timeout, with ``uncertain_delivery``."""
    return "uncertain" if getattr(error, "uncertain_delivery", False) is True else "failed"


def _most_severe(statuses: Mapping[str, int], severity: tuple[str, ...]) -> str:
    return next(status for status in severity if statuses.get(status))


def _elapsed_ms(started_ns: int) -> int:
    return (monotonic_ns() - started_ns) // 1_000_000


def _execution_identity(ctx: Mapping[str, Any], cluster: str | None = None) -> dict[str, str]:
    """Copy the attempt's existing identity, leaving out values that the format cannot hold.

    A context that does not name its cluster takes the configured ``[reporting] cluster``.
    """
    identity = {key: str(ctx[name]) for key, name in _EXECUTION_KEYS if ctx.get(name) not in (None, "")}
    if "cluster" not in identity and cluster is not None:
        identity["cluster"] = cluster
    return {key: value for key, value in identity.items() if is_identifier(value)}


def _connector_names(framework: str, report: ConnectorReport) -> tuple[str, str | None]:
    """Name a connector by its configuration section, such as ``log.applog``, and its evidence source."""
    source = str(report.get("source", "")).lower()
    connector = f"{framework}.{source}"
    if not is_label(connector):
        connector = f"{framework}.unknown"
    return connector, source if is_name(source) else None


def evidence_status(report: ConnectorReport, ingestion: IngestionReport, error: BaseException | None = None) -> str:
    """Return the evidence status of one connector's collection and ingestion, as operational records report it.

    ``error`` is what collection raised, if anything: an unreachable backend is ``unavailable`` rather than
    ``collection_failed``, and a query stopped at a limit is ``truncated`` rather than ``partial``.
    """
    if report["status"] == "error":
        return "unavailable" if _backend_unavailable(error) else "collection_failed"
    status = _SENT_EVIDENCE.get(ingestion["status"], "partial") if ingestion["attempted"] else "empty"
    if report["status"] == "partial":
        limit = "truncated" if isinstance(error, TruncatedCollectionError) else "partial"
        return _most_severe({status: 1, limit: 1}, _EVIDENCE_SEVERITY)
    return status


def _backend_unavailable(error: BaseException | None) -> bool:
    """Return whether a collection error means the evidence backend could not be reached or served the query."""
    if error is None:
        return False
    code = error_code(error)
    if code in (ReasonCode.TIMEOUT, ReasonCode.CONNECTION_FAILED):
        return True
    response = getattr(error, "response", None)
    status = getattr(response, "status_code", None)
    return code is ReasonCode.HTTP_ERROR and isinstance(status, int) and (status >= 500 or status == 429)


def evidence_reason(status: str, error: BaseException | None) -> Reason | None:
    """Return the reason for an evidence status, naming the collection error's transport code when there is one."""
    if status in ("collection_failed", "unavailable") and error is not None:
        return safe_reason(error_code(error), error, operation=Operation.COLLECT)
    if status == "truncated":
        return safe_reason(ReasonCode.TRUNCATED)
    if status == "unavailable":
        return safe_reason(ReasonCode.BACKEND_UNAVAILABLE)
    code = _EVIDENCE_REASONS.get(status)
    return None if code is None else safe_reason(code)


def _evidence_counts(ingestion: IngestionReport) -> dict[str, int]:
    counts = {
        "observations": ingestion["attempted"],
        "observations_failed": ingestion["failed"],
        "observations_empty": ingestion["empty"],
        "entries_accepted": ingestion["accepted"],
    }
    for reason, count in sorted(ingestion["dropped"].items()):
        name = "entries_dropped_" + _NOT_A_NAME.sub("_", str(reason).lower()).strip("_")
        if len(counts) < _MAX_COUNTS and is_name(name):
            counts[name] = counts.get(name, 0) + count
    return counts
