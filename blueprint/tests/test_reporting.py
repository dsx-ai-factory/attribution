# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import contextlib
import dataclasses
import errno
import io
import json
import os
import re
import shutil
import signal
import subprocess
import threading
import time
import uuid
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from functools import partial
from io import FileIO
from pathlib import Path
from unittest.mock import DEFAULT, MagicMock, call

import pytest
import requests
from loguru import logger
from nvidia_attribution_client import IngestSummaryV2
from urllib3.exceptions import MaxRetryError, NewConnectionError, ReadTimeoutError

from attribution_blueprint import cli, observer, reporting
from attribution_blueprint.connectors.attribution import AttributorConflictError, ObservationRejectedError
from attribution_blueprint.connectors.execution_contexts import DiscoveryResult
from attribution_blueprint.connectors.execution_contexts.slurm import SlurmExecutionContextAdapter
from attribution_blueprint.connectors.logs.kubectl_logs import KubectlLogsConnectionError
from attribution_blueprint.connectors.logs.local_file import LocalFileLogConnector
from attribution_blueprint.exceptions import MCAError, PartialCollectionError
from attribution_blueprint.mca import build_config
from attribution_blueprint.operations import EvidenceCount, OperationalRecord, Stage
from attribution_blueprint.orchestrator import AttributionOrchestrator, _ingestion_report
from attribution_blueprint.reporting import PassReporter, RecordLog, RecordLogs, ReportingSettings
from attribution_blueprint.result import IngestionReport
from attribution_blueprint.types import Source

from .connectors.execution_contexts.kafka.test_connector import (
    EVENT_TYPE,
    TOPIC,
    TP,
    FakeConsumer,
    FakeMessage,
    _events,
    _structured,
)
from .test_metrics_push import _run_cli
from .test_operations_credentials import PASSWORD
from .test_operations_records import TOKEN
from .test_orchestrator import _ingest_response, _make_attribution_mock, _make_ctx, _make_obs

RECORD: OperationalRecord = {
    "schema_version": "1",
    "record_id": "r1",
    "kind": "probe",
    "installation_id": "site-a",
    "component": "blueprint",
    "source": "probe",
    "status": "ok",
    "observed_at": "2026-11-10T08:00:00.000Z",
}
SECOND: OperationalRecord = {**RECORD, "record_id": "r2"}
LINE = (
    '{"schema_version":"1","record_id":"r1","kind":"probe","installation_id":"site-a",'
    '"component":"blueprint","source":"probe","status":"ok","observed_at":"2026-11-10T08:00:00.000Z"}\n'
)
SECOND_LINE = (
    '{"schema_version":"1","record_id":"r2","kind":"probe","installation_id":"site-a",'
    '"component":"blueprint","source":"probe","status":"ok","observed_at":"2026-11-10T08:00:00.000Z"}\n'
)
FIRST_DROP = "operational reporting failed, records are dropped: "
UNLESS_ROOT = pytest.mark.skipif(os.geteuid() == 0, reason="root can read a file without read permission")
LABEL_RULE = (
    "a label of 1 to 64 ASCII letters, digits, '.', '_' and '-' that starts with a letter or digit "
    "and contains no credential-like text"
)
NO_CONFIG_WARNING = (
    f"the configuration file name without .toml is not {LABEL_RULE}, "
    "so the operational records of its pass carry no config"
)
NO_INSTALLATION_ID = "reporting.installation_id is required when any reporting setting is set"
BAD_INSTALLATION_ID = f"reporting.installation_id must be {LABEL_RULE}"
BAD_PATH = f"reporting.path must be {LABEL_RULE}"
BAD_LOG_FILE = "reporting.log_file must be a non-empty file path; leave it out to report to stderr"
BAD_HEARTBEAT = "reporting.heartbeat_seconds must be an integer from 10 to 3600"
WINDOW = '[eca.slurm]\nstart_time = "2026-05-01T00:00:00Z"\nend_time = "2026-05-01T01:00:00Z"\n'
IDS = '[eca.slurm]\nids = "1,2,3,4"\n'
REPORTING = '[reporting]\ninstallation_id = "site-a"'
RECORDS = f'{REPORTING}\nlog_file = "records.jsonl"'  # in the directory the CLI runs in
UNWRITABLE = f'{REPORTING}\nlog_file = "missing-dir/records.jsonl"'
KAFKA = (
    f'[eca]\ncomponent = "kafka"\n[eca.kafka]\nbootstrap_servers = "localhost:9092"\ntopic = "{TOPIC}"\n'
    f'group_id = "attribution"\nevent_types = ["{EVENT_TYPE}"]\npoll_timeout_seconds = 0.01\n'
)
STATS = {"attempted": 1, "started": 1, "attributed": 1, "succeeded": 1, "failed": 0, "conflicted": 0}
END_FIELDS = ("status", "stage", "reason", "counts", "skipped_events")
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
    assert warnings_logged == [FIRST_DROP + "InvalidRecordError (config: none)"]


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
    assert warnings_logged == [f"{FIRST_DROP}{named} (config: none)"]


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
    assert warnings_logged == [f"{FIRST_DROP}{named} (config: none)"]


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


def test_each_drop_adds_to_the_counter_and_sets_the_time_of_the_last_drop_without_labels(metric_points, tmp_path):
    counted = sum(point.value for point in metric_points("attribution.reporting.dropped"))
    before = time.time()
    log = RecordLog(str(tmp_path / "missing" / "records.jsonl"))

    log.write(RECORD)
    log.write(SECOND)

    (last_drop,) = metric_points("attribution.reporting.last_dropped.timestamp")
    assert sum(point.value for point in metric_points("attribution.reporting.dropped")) == counted + 2
    assert before <= last_drop.value <= time.time()
    assert last_drop.attributes == {}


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
    assert warnings_logged == [
        f"{FIRST_DROP}{named} (config: none)",
        f"operational reporting dropped records: {dropped} (config: none)",
    ]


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
        FIRST_DROP + "FileNotFoundError (No such file or directory) (config: none)",
        FIRST_DROP + "FileNotFoundError (No such file or directory) (config: none)",
        "operational reporting dropped records: 1 (config: none)",
        "operational reporting dropped records: 1 (config: none)",
    ]


# Reporting passes


class _Logged:
    """What the CLI logs: its WARNING messages, and the text of every message at every level, with any traceback."""

    def __init__(self) -> None:
        self.warnings: list[str] = []
        self.texts: list[str] = []

    def keep(self, message) -> None:
        self.texts.append(str(message))
        if message.record["level"].name == "WARNING":
            self.warnings.append(message.record["message"])

    def mention(self, text: str) -> bool:
        return any(text in logged for logged in self.texts)


@pytest.fixture
def cli_env(monkeypatch, tmp_path, mocker):
    """Run the CLI in ``tmp_path``, without NVAB_ or ATTRIBUTION_ variables.

    A configuration that selects no jobs runs on Slurm, whose discovery then returns no jobs and runs no ``sacct``,
    so its pass finds no work and exits 0.

    Yield what the CLI logs, kept by an ``_add_sink`` sink with its own level and filter, added after the CLI's logging
    setup, so no LOGURU_* variable changes what it keeps. The CLI's next logging setup removes the sink, and the end
    of the test removes the last one.
    """
    monkeypatch.chdir(tmp_path)
    for name in [name for name in os.environ if name.startswith(("NVAB_", "ATTRIBUTION_"))]:
        monkeypatch.delenv(name)
    configure = cli._configure_logging
    logged = _Logged()
    sinks: list[int] = []

    def configure_and_keep_the_logs() -> None:
        configure()
        sinks.append(_add_sink(logged.keep, level=0, filter=None))

    mocker.patch.object(cli, "_configure_logging", side_effect=configure_and_keep_the_logs)
    yield logged
    for sink in sinks:
        with contextlib.suppress(ValueError):  # the CLI's next logging setup removed it
            logger.remove(sink)


def _reporting_section(log_file, *lines: str) -> str:
    return "\n".join(["[reporting]", 'installation_id = "site-a"', f'log_file = "{log_file}"', *lines])


def _records(path) -> list[dict]:
    return [json.loads(line) for line in path.read_text().splitlines()]


def _of_kind(path, kind: str) -> list[dict]:
    return [record for record in _records(path) if record["kind"] == kind]


def _pass_end(path) -> dict:
    """Return the fields that say how the one pass in the log file at ``path`` ended."""
    [finished] = _of_kind(path, "pass_finished")
    return {key: value for key, value in finished.items() if key in END_FIELDS}


def test_the_mca_help_lists_reporting_and_its_settings(cli_env, capsys):
    assert cli.main(["--connector", "help"]) == 0
    assert "  - reporting\n" in capsys.readouterr().out

    assert cli.main(["--connector", "reporting", "help"]) == 0

    assert capsys.readouterr().out == (
        "MCA help: reporting\n\nKeys (--connector reporting <key> <value>):\n"
        "  - installation_id\n  - path\n  - log_file\n  - heartbeat_seconds\n"
    )


@pytest.mark.parametrize(
    ("section", "problem"),
    [
        pytest.param('path = "test"', NO_INSTALLATION_ID, id="path-without-installation-id"),
        pytest.param('log_file = "records.jsonl"', NO_INSTALLATION_ID, id="log-file-without-installation-id"),
        pytest.param('installation_id = ""', BAD_INSTALLATION_ID, id="empty"),
        pytest.param(f'installation_id = "{"a" * 65}"', BAD_INSTALLATION_ID, id="65-characters"),
        pytest.param("installation_id = 123", BAD_INSTALLATION_ID, id="number"),
        pytest.param(f'installation_id = "{TOKEN}"', BAD_INSTALLATION_ID, id="credential-like"),
        pytest.param('installation_id = "a"\npath = ""', BAD_PATH, id="empty-path"),
        pytest.param(f'installation_id = "a"\npath = "{TOKEN}"', BAD_PATH, id="credential-like-path"),
        pytest.param('installation_id = "a"\nlog_file = ""', BAD_LOG_FILE, id="empty-log-file"),
        pytest.param('installation_id = "a"\nlog_file = 1', BAD_LOG_FILE, id="number-log-file"),
        pytest.param('installation_id = "a"\nheartbeat_seconds = 0', BAD_HEARTBEAT, id="zero-heartbeat"),
        pytest.param('installation_id = "a"\nheartbeat_seconds = 9', BAD_HEARTBEAT, id="heartbeat-under-10-seconds"),
        pytest.param('installation_id = "a"\nheartbeat_seconds = 3601', BAD_HEARTBEAT, id="heartbeat-over-an-hour"),
        pytest.param('installation_id = "a"\nheartbeat_seconds = 1.5', BAD_HEARTBEAT, id="fraction-heartbeat"),
        pytest.param('installation_id = "a"\nheartbeat_seconds = true', BAD_HEARTBEAT, id="bool-heartbeat"),
        pytest.param('installation_id = "a"\nheartbeat_seconds = "1e3"', BAD_HEARTBEAT, id="exponent-text-heartbeat"),
    ],
)
def test_an_invalid_setting_stops_the_cli_with_exit_2_unquoted_after_closing_the_logs(
    cli_env, tmp_path, capsys, section, problem
):
    configs = tmp_path / "configs"
    configs.mkdir()
    (configs / "a.toml").write_text(_reporting_section(tmp_path / "missing-dir" / "records.jsonl"))  # drops 3 records
    (configs / "b.toml").write_text(f"[reporting]\n{section}\n")

    with pytest.raises(SystemExit) as raised:
        cli.main(["--configs", str(configs)])

    error = capsys.readouterr().err
    assert raised.value.code == 2
    assert f"error: {problem}\n" in error
    assert TOKEN not in error
    assert cli_env.warnings[-1] == "operational reporting dropped records: 3 (config: a)"
    assert not cli_env.mention(TOKEN)


@pytest.mark.parametrize(
    ("section", "seconds"),
    [
        pytest.param({}, 60, id="default"),
        pytest.param({"heartbeat_seconds": 10}, 10, id="lowest"),
        pytest.param({"heartbeat_seconds": 3600}, 3600, id="highest"),
    ],
)
def test_heartbeat_seconds_is_60_by_default_and_takes_an_integer_from_10_to_3600(section, seconds):
    assert ReportingSettings.from_section({"installation_id": "site-a", **section}).heartbeat_seconds == seconds


@pytest.mark.parametrize(
    ("arguments", "log_file", "identity"),
    [
        pytest.param([], "environment.jsonl", ("site-b", "environment"), id="environment-over-toml"),
        pytest.param(
            [
                *["--connector", "reporting", "installation_id", "site-c"],
                *["--connector", "reporting", "path", "cli"],
                *["--connector", "reporting", "log_file", "cli.jsonl"],
            ],
            "cli.jsonl",
            ("site-c", "cli"),
            id="cli-over-environment-and-toml",
        ),
    ],
)
def test_each_setting_comes_from_the_cli_then_the_environment_then_the_toml_file(
    cli_env, tmp_path, monkeypatch, arguments, log_file, identity
):
    (tmp_path / "hourly.toml").write_text(_reporting_section(tmp_path / "toml.jsonl", 'path = "toml"'))
    monkeypatch.setenv("NVAB_REPORTING_INSTALLATION_ID", "site-b")
    monkeypatch.setenv("NVAB_REPORTING_PATH", "environment")
    monkeypatch.setenv("NVAB_REPORTING_LOG_FILE", "environment.jsonl")  # in tmp_path, where the CLI runs

    assert cli.main(["--config", "hourly.toml", *arguments]) == 0

    [record] = _of_kind(tmp_path / log_file, "pass_started")
    assert (record["installation_id"], record["path"]) == identity


def test_a_reporting_setting_that_two_sources_set_is_logged_at_debug_by_name_without_either_value(
    cli_env, tmp_path, monkeypatch, capsys
):
    (tmp_path / "hourly.toml").write_text(f'[reporting]\ninstallation_id = "{TOKEN}"\npath = "test"\n')
    monkeypatch.setenv("NVAB_REPORTING_INSTALLATION_ID", "site-a")  # replaces the token, which is then never checked
    monkeypatch.setenv("NVAB_REPORTING_PATH", TOKEN)  # replaces "test", and its check stops the CLI

    with pytest.raises(SystemExit) as raised:
        cli.main(["--config", "hourly.toml"])

    assert raised.value.code == 2
    assert f"error: {BAD_PATH}\n" in capsys.readouterr().err
    assert cli_env.mention("settings overwrite reporting.installation_id")
    assert cli_env.mention("settings overwrite reporting.path")
    assert not cli_env.mention(TOKEN)


def test_a_log_file_that_names_a_later_configuration_file_gets_the_record_and_stops_the_cli_with_exit_2_there(
    cli_env, tmp_path, capsys
):
    (tmp_path / "a.toml").write_text(_reporting_section(tmp_path / "b.toml"))
    (tmp_path / "b.toml").write_text(_reporting_section(tmp_path / "records.jsonl"))

    with pytest.raises(SystemExit) as raised:
        cli.main(["--config", "a.toml", "--config", "b.toml"])

    assert raised.value.code == 2
    assert "error: invalid TOML config b.toml: " in capsys.readouterr().err
    assert json.loads((tmp_path / "b.toml").read_text().splitlines()[-1])["config"] == "a"


def test_each_pass_reports_its_start_with_its_own_identity_before_it_discovers_work(cli_env, tmp_path, mocker):
    log_file = tmp_path / "records.jsonl"
    (tmp_path / "daily.toml").write_text(_reporting_section(log_file, 'path = "test"'))
    (tmp_path / "hourly.toml").write_text(_reporting_section(log_file))
    lines_at_discovery: list[int] = []
    discover = mocker.patch.object(SlurmExecutionContextAdapter, "discover", return_value=DiscoveryResult([]))
    discover.side_effect = lambda: lines_at_discovery.append(len(_records(log_file))) or DEFAULT

    assert cli.main(["--config", "daily.toml", "--config", "hourly.toml"]) == 0

    daily, hourly = _of_kind(log_file, "pass_started")
    assert lines_at_discovery == [1, 4]
    assert (daily["kind"], daily["installation_id"], daily["component"]) == ("pass_started", "site-a", "blueprint")
    assert (daily["path"], daily["seq"], daily["config"]) == ("test", 0, "daily")
    assert (hourly["seq"], hourly["config"], "path" in hourly) == (0, "hourly", False)
    assert re.fullmatch(r"[0-9a-f]{32}", daily["pass_id"])
    assert daily["pass_id"] != hourly["pass_id"]


def test_a_configuration_file_name_that_does_not_end_in_toml_is_kept_whole_as_config(cli_env, tmp_path):
    (tmp_path / "hourly.conf").write_text(_reporting_section(tmp_path / "records.jsonl"))

    assert cli.main(["--config", "hourly.conf"]) == 0

    [record] = _of_kind(tmp_path / "records.jsonl", "pass_started")
    assert record["config"] == "hourly.conf"


@pytest.mark.parametrize(
    ("arguments", "warnings"),
    [
        pytest.param(["--config", "nightly run.toml"], [NO_CONFIG_WARNING], id="name-that-is-not-a-label"),
        pytest.param(["--config", f"{TOKEN}.toml"], [NO_CONFIG_WARNING], id="credential-like-name"),
        pytest.param([], [], id="no-configuration-file"),
    ],
)
def test_a_pass_without_a_label_for_its_configuration_reports_no_config_and_warns_only_about_a_name(
    cli_env, tmp_path, monkeypatch, capsys, arguments, warnings
):
    (tmp_path / "nightly run.toml").write_text("")
    (tmp_path / f"{TOKEN}.toml").write_text("")
    monkeypatch.setenv("NVAB_REPORTING_INSTALLATION_ID", "site-a")

    assert cli.main(arguments) == 0

    lines = [line for line in capsys.readouterr().err.splitlines() if line.startswith('{"schema_version":')]
    records = [(record["kind"], "config" in record) for record in map(json.loads, lines)]
    assert records == [("pass_started", False), ("heartbeat", False), ("pass_finished", False)]
    assert TOKEN not in "".join(lines)
    assert cli_env.warnings == warnings
    assert not cli_env.mention(TOKEN)


@pytest.mark.parametrize("section", ["", "[reporting]\n"], ids=["no-section", "empty-section"])
def test_reporting_off_writes_no_record_and_logs_nothing_about_reporting(cli_env, tmp_path, mocker, capsys, section):
    (tmp_path / "nightly run.toml").write_text(section)  # not a label, which reporting would warn about
    orchestrator = mocker.spy(cli, "AttributionOrchestrator")

    assert cli.main(["--config", "nightly run.toml"]) == 0

    assert '"kind":' not in capsys.readouterr().err
    assert not cli_env.mention("operational")
    assert orchestrator.call_args.kwargs["observer"] is observer.NO_REPORTING


@pytest.mark.parametrize(
    ("module", "name"),
    [pytest.param(reporting, "new_record", id="new-record"), pytest.param(uuid, "uuid4", id="pass-id")],
)
def test_a_record_that_fails_to_build_is_warned_once_by_its_class_and_counted_when_the_cli_ends(
    cli_env, mocker, module, name
):
    mocker.patch.object(module, name, side_effect=RuntimeError("reporting bug"))

    assert cli.main(["--connector", "reporting", "installation_id", "site-a"]) == 0

    assert cli_env.warnings == [
        FIRST_DROP + "RuntimeError (config: none)",
        "operational reporting dropped records: 3 (config: none)",
    ]
    assert not cli_env.mention("reporting bug")


def test_the_drop_warnings_of_each_log_name_the_configs_of_its_passes_so_far_once_each_in_order(
    cli_env, tmp_path, mocker
):
    shared, missing = tmp_path / "shared", tmp_path / "missing"
    shared.mkdir()
    for name, log_dir in [("a", shared), ("b", missing), ("c", shared), (TOKEN, missing)]:
        (tmp_path / f"{name}.toml").write_text(_reporting_section(log_dir / "records.jsonl"))
    # each pass removes the shared log's directory while it runs, so only the first record to that log is written
    discover = mocker.patch.object(SlurmExecutionContextAdapter, "discover", return_value=DiscoveryResult([]))
    discover.side_effect = lambda: shutil.rmtree(shared, ignore_errors=True) or DEFAULT

    assert cli.main([f"--config={name}.toml" for name in ["a", "b", "c", TOKEN, "a"]]) == 0

    assert cli_env.warnings == [
        FIRST_DROP + "FileNotFoundError (No such file or directory) (config: a)",
        FIRST_DROP + "FileNotFoundError (No such file or directory) (config: b)",
        NO_CONFIG_WARNING,
        "operational reporting dropped records: 8 (config: a, c)",
        "operational reporting dropped records: 6 (config: b, none)",
    ]
    assert not cli_env.mention(TOKEN)


def _configs(directory: Path, configs: Mapping[str, str], section: str = "") -> list[str]:
    """Write ``directory/<name>.toml``, ``section`` and then the body, for each of ``configs``; return the arguments."""
    directory.mkdir()
    for name, body in configs.items():
        (directory / f"{name}.toml").write_text(f"{section}\n{body}")
    return ["--configs", str(directory)]


class _StubbedRun:
    """One CLI run of ``configs`` on the real orchestrator, with stub connectors.

    Each connector is a child of one mock, so ``mock_calls`` keeps every call to a connector in order. The
    configuration's ``reporting`` and the CLI's check for incomplete discovery stay real.
    """

    def __init__(
        self, mocker, directory: Path, configs: Mapping[str, str], section: str, settings: Mapping[str, object]
    ) -> None:
        self.argv = _configs(directory, configs, section)
        self.stubs = MagicMock()
        self.stubs.attach_mock(_make_attribution_mock(), "attribution")
        del self.stubs.eca.last_discovery_stats  # a stub adapter counts no skipped events unless a test sets them
        self.stubs.configure_mock(
            **{
                "eca.discover_by_time_range.return_value": DiscoveryResult([_make_ctx("1")]),
                "collector.source": Source.APPLOG,
                "collector.collect.return_value": [_make_obs(Source.APPLOG)],
                "collector.not_queried": False,
                "collector.truncated": False,
                "collector.first_failure": None,
                **settings,
            }
        )
        self.passes: list[AttributionOrchestrator] = []
        # A test can add metrics connectors, as children of the stubs.
        self.metrics_connectors: list = []
        mocker.patch.object(cli, "build_config", side_effect=self.build_config)
        mocker.patch.object(cli, "AttributionOrchestrator", side_effect=self.orchestrator)

    def build_config(self, merged: dict):
        return dataclasses.replace(
            build_config(merged),
            execution_context_adapters=[self.stubs.eca],
            log_connectors=[self.stubs.collector],
            metrics_connectors=list(self.metrics_connectors),
            attribution=self.stubs.attribution,
            outputs=[self.stubs.output],
        )

    def orchestrator(self, *args, **kwargs) -> AttributionOrchestrator:
        """Build the real orchestrator with the CLI's arguments, including its observer."""
        self.passes.append(AttributionOrchestrator(*args, **kwargs))
        return self.passes[-1]

    def seen(self) -> tuple[list, list]:
        """Return every call to a connector, in order, and the run statistics and summaries of each pass."""
        return self.stubs.mock_calls, [(p.last_run_stats, p.last_run_summaries) for p in self.passes]

    def beat(self, *_args: object) -> object:
        """Report a heartbeat of the pass that runs now: a stub's side effect that keeps the stub's return value."""
        self.passes[-1].observer.beat()
        return DEFAULT


def _reporter(log_file: Path, installation_id: str = "site-a") -> PassReporter:
    """Return the reporter of a pass that writes to ``log_file``, with its heartbeat thread not started."""
    reporter = PassReporter(ReportingSettings(installation_id=installation_id), RecordLog(str(log_file)), None, [])
    reporter._pass_id = uuid.uuid4().hex  # as pass_started sets it, which also starts the heartbeat thread
    return reporter


def _tick(mocker) -> None:
    """Make each reading of the reporter's clock one second later than the last, from 2026-11-10T08:00:00Z."""
    moments = [datetime(2026, 11, 10, 8, 0, second, tzinfo=UTC) for second in range(10)]
    mocker.patch.object(reporting, "datetime", **{"now.side_effect": moments})


class _Clock:
    """The reporter's monotonic clock, which stands still until a stub moves it."""

    def __init__(self, mocker) -> None:
        self._ns = 0
        mocker.patch.object(reporting, "monotonic_ns", lambda: self._ns)

    def advance(self, us: int) -> Callable[..., object]:
        """Return a stub's side effect that moves the clock ``us`` microseconds on and keeps the stub's return value."""

        def advance(*_args: object) -> object:
            self._ns += us * 10**3
            return DEFAULT

        return advance


def _http_error(status: int, error: type[requests.RequestException] = requests.HTTPError) -> Exception:
    """Return ``error`` for an answer with the HTTP ``status``, as Requests raises it."""
    response = requests.Response()
    response.status_code = status
    return error(response=response)


def _connection_error(cause: Exception) -> requests.ConnectionError:
    """Return the error that Requests raises when urllib3 gives up on a request because of ``cause``."""
    return requests.ConnectionError(MaxRetryError(None, "/", cause))


def _partial() -> PartialCollectionError:
    """Return the error of a collection that kept the observation that it read while another of its queries failed."""
    return PartialCollectionError("query 1: request failed", [_make_obs(Source.APPLOG)])


def _break_reporting(mocker) -> None:
    mocker.patch.object(reporting, "new_record", side_effect=RuntimeError("reporting bug"))


def _beat_after_each_record(mocker) -> None:
    """Make each pass write a heartbeat after each of its other records, as its heartbeat thread can at any moment."""
    emit = PassReporter._emit

    def emit_and_beat(self: PassReporter, *args: object, **fields: object) -> OperationalRecord:
        record = emit(self, *args, **fields)
        self.beat()
        return record

    mocker.patch.object(PassReporter, "_emit", emit_and_beat)


def _slurm_pass(tmp_path, sacct: str | None, *, ids: str | None = "4242", section: str, mode: int = 0o755) -> int:
    """Run the CLI on ``p.toml``: ``section``, then a Slurm section with a stand-in ``sacct``; return its exit code.

    ``sacct`` is the body of a stand-in ``sacct`` script with ``mode``, or None for a program that does not exist.
    ``ids`` None selects no jobs, as the demo path does.
    """
    program = tmp_path / "sacct"
    if sacct is not None:
        program.write_text(f"#!/bin/sh\n{sacct}\n")
        program.chmod(mode)
    selection = "" if ids is None else f'ids = "{ids}"\n'
    config = tmp_path / "p.toml"
    config.write_text(f'{section}\n[eca.slurm]\nsacct_path = "{program}"\ncluster_tz = "UTC"\n{selection}')
    return cli.main(["--config", str(config)])


def _stubbed_pass(mocker, tmp_path, settings: Mapping[str, object], selection: str = WINDOW) -> int:
    """Run one pass of ``selection`` on stub connectors, reporting to ``records.jsonl``; return the CLI's exit code."""
    return cli.main(_StubbedRun(mocker, tmp_path / "configs", {"p": selection}, RECORDS, settings).argv)


def _mixed_outcomes() -> dict[str, object]:
    """Four executions: delivered, without a verdict, with a verdict that no output accepted, and conflicted."""
    return {
        "eca.discover_by_ids.return_value": DiscoveryResult(
            [_make_ctx("1"), _make_ctx("2"), _make_ctx("3"), _make_ctx("4")]
        ),
        "attribution.create_attributor.side_effect": ["attr-1", "attr-2", "attr-3", AttributorConflictError("4")],
        "attribution.get_attribution.side_effect": [{"verdict": {}}, RuntimeError("no verdict"), {"verdict": {}}],
        "output.write.side_effect": [None, RuntimeError("output down")],
    }


def _interrupted() -> dict[str, object]:
    """Two executions: the first is delivered, and Ctrl-C stops the pass while it collects evidence for the second."""
    return {
        "eca.discover_by_time_range.return_value": DiscoveryResult([_make_ctx("1"), _make_ctx("2")]),
        "collector.collect.side_effect": [[_make_obs(Source.APPLOG)], KeyboardInterrupt()],
    }


def _incomplete_discovery() -> dict[str, object]:
    """Return stub settings for a pass whose discovery returns one context and does not complete."""
    return {"eca.discover_by_time_range.return_value": DiscoveryResult([_make_ctx("1")], incomplete=True)}


def _kafka_boundary(mocker, consumer: FakeConsumer) -> None:
    """Read Kafka from ``consumer``, and stub the Attribution Service client."""
    pytest.importorskip("confluent_kafka")
    mocker.patch("confluent_kafka.Consumer", return_value=consumer)
    mocker.patch("confluent_kafka.TopicPartition", TP)
    mocker.patch("attribution_blueprint.mca.AttributionConnector", return_value=_make_attribution_mock())


def _every_skip() -> list[FakeMessage]:
    """12 events: 1 of another type, 2 malformed, one event 4 times and 5 events of one workload attempt."""
    first, second = _events()
    other_type = first | {"type": "com.example.job.started.v1"}
    no_source = {key: value for key, value in first.items() if key != "source"}
    attempt = [second | {"id": f"event-{n}"} for n in range(5)]
    return [FakeMessage(b"not json", 0), *_structured([other_type, no_source, *[first] * 4, *attempt], first_offset=1)]


def test_the_end_record_of_a_pass_has_the_identity_of_its_start_and_the_next_seq(cli_env, tmp_path):
    (tmp_path / "hourly.toml").write_text(_reporting_section(tmp_path / "records.jsonl", 'path = "test"'))

    assert cli.main(["--config", "hourly.toml"]) == 0

    started, _, finished = _records(tmp_path / "records.jsonl")  # the heartbeat when discovery returns is seq 1
    identity = ("pass_id", "installation_id", "component", "path", "config")
    assert (started["kind"], started["seq"]) == ("pass_started", 0)
    assert (finished["kind"], finished["seq"]) == ("pass_finished", 2)
    assert {key: finished[key] for key in identity} == {key: started[key] for key in identity}


def test_a_dropped_start_record_still_takes_seq_0_so_the_end_record_shows_the_gap(cli_env, tmp_path, mocker):
    built = [RuntimeError(), DEFAULT, DEFAULT]  # the start record, the heartbeat when discovery returns, the end record
    mocker.patch.object(reporting, "new_record", wraps=reporting.new_record, side_effect=built)
    heartbeats = mocker.patch.object(reporting._Heartbeat, "start")
    (tmp_path / "hourly.toml").write_text(_reporting_section(tmp_path / "records.jsonl"))

    assert cli.main(["--config", "hourly.toml"]) == 0

    heartbeat, finished = _records(tmp_path / "records.jsonl")
    assert [(heartbeat["kind"], heartbeat["seq"]), (finished["kind"], finished["seq"])] == [
        ("heartbeat", 1),
        ("pass_finished", 2),
    ]
    assert cli_env.warnings[-1] == "operational reporting dropped records: 1 (config: hourly)"
    heartbeats.assert_called_once_with()


def test_duration_ms_is_the_monotonic_time_from_the_start_of_the_pass_to_its_end(cli_env, tmp_path, mocker):
    # The start of the pass, the start of closing its outputs, and its end.
    mocker.patch.object(reporting, "monotonic_ns", side_effect=[10**9, 10**9 + 1_000 * 10**6, 10**9 + 1_500 * 10**6])
    (tmp_path / "hourly.toml").write_text(_reporting_section(tmp_path / "records.jsonl"))

    assert cli.main(["--config", "hourly.toml"]) == 0

    [finished] = _of_kind(tmp_path / "records.jsonl", "pass_finished")
    assert finished["duration_ms"] == 1500


@pytest.mark.parametrize(
    ("stats", "outcome"),
    [
        (dict(started=2, attributed=1, succeeded=1, failed=0, conflicted=1), ("succeeded", None)),
        (dict(started=2, attributed=2, succeeded=1, failed=0, conflicted=0), ("partial", "no_output_accepted")),
        (dict(started=2, attributed=1, succeeded=0, failed=1, conflicted=0), ("failed", "contexts_failed")),
        (dict(started=1, attributed=1, succeeded=0, failed=0, conflicted=0), ("failed", "no_output_accepted")),
        (dict(started=1, attributed=0, succeeded=0, failed=0, conflicted=1), ("failed", "session_conflict")),
    ],
    ids=[
        "conflict-alone-keeps-succeeded",
        "partial-no-output-accepted",
        "failed-contexts-failed",
        "failed-no-output-accepted",
        "failed-session-conflict",
    ],
)
def test_pass_outcome_gives_the_status_and_reason_of_a_pass_whose_discovery_completed(stats, outcome):
    assert reporting.pass_outcome(stats) == outcome


@pytest.mark.parametrize(
    ("error", "code"),
    [
        pytest.param(TimeoutError(), "timeout", id="timeout-error"),
        pytest.param(subprocess.TimeoutExpired("sacct", 60), "timeout", id="sacct-timeout"),
        pytest.param(RuntimeError(), "exception", id="other-error"),
    ],
)
def test_an_error_that_ends_a_pass_gets_the_code_of_its_kind(error, code):
    assert reporting.error_code(error) == code


def test_a_pass_that_attributes_failed_training_jobs_ends_succeeded_with_its_counts(cli_env, tmp_path, mocker):
    failed_jobs = DiscoveryResult([{**_make_ctx("1"), "state": "FAILED"}, {**_make_ctx("2"), "state": "FAILED"}])

    assert _stubbed_pass(mocker, tmp_path, {"eca.discover_by_time_range.return_value": failed_jobs}) == 0

    assert _pass_end(tmp_path / "records.jsonl") == {
        "status": "succeeded",
        "counts": {"discovered": 2, "started": 2, "attributed": 2, "succeeded": 2, "failed": 0, "conflicted": 0},
    }


@pytest.mark.parametrize(
    ("ids", "sacct"),
    [
        pytest.param("4242", "exit 0", id="no-matching-jobs"),
        pytest.param(None, "exit 1", id="no-selection-runs-no-sacct"),  # a sacct that fails if it runs
    ],
)
def test_a_pass_whose_discovery_returns_nothing_ends_no_work_and_exits_0(cli_env, tmp_path, ids, sacct):
    assert _slurm_pass(tmp_path, sacct, ids=ids, section=RECORDS) == 0

    assert _pass_end(tmp_path / "records.jsonl") == {
        "status": "no_work",
        "counts": {"discovered": 0, "started": 0, "attributed": 0, "succeeded": 0, "failed": 0, "conflicted": 0},
    }


@pytest.mark.parametrize(
    ("sacct", "mode", "code", "error_type"),
    [
        pytest.param(None, 0o755, "missing_file", "FileNotFoundError", id="missing-sacct"),
        pytest.param("exit 0", 0o644, "permission_denied", "PermissionError", id="sacct-not-executable"),
    ],
)
def test_a_pass_whose_discovery_raises_ends_failed_at_discover_with_the_kind_of_error_and_exits_1(
    cli_env, tmp_path, sacct, mode, code, error_type
):
    assert _slurm_pass(tmp_path, sacct, section=RECORDS, mode=mode) == 1

    assert _pass_end(tmp_path / "records.jsonl") == {
        "status": "failed",
        "stage": "discover",
        "reason": {"code": code, "details": {"error_type": error_type}},
        "counts": {"discovered": None, "started": 0, "attributed": 0, "succeeded": 0, "failed": 0, "conflicted": 0},
    }


def test_a_pass_with_incomplete_discovery_ends_failed_at_discover_with_discovered_null_and_exits_1(
    cli_env, tmp_path, mocker
):
    assert _stubbed_pass(mocker, tmp_path, _incomplete_discovery()) == 1

    assert _pass_end(tmp_path / "records.jsonl") == {
        "status": "failed",
        "stage": "discover",
        "reason": {"code": "discovery_incomplete"},
        "counts": {"discovered": None, "started": 1, "attributed": 1, "succeeded": 1, "failed": 0, "conflicted": 0},
    }


def test_a_pass_counts_each_started_execution_once_by_how_it_ended(cli_env, tmp_path, mocker):
    assert _stubbed_pass(mocker, tmp_path, _mixed_outcomes(), IDS) == 0

    assert _pass_end(tmp_path / "records.jsonl") == {
        "status": "partial",
        "reason": {"code": "contexts_failed"},
        "counts": {"discovered": 4, "started": 4, "attributed": 2, "succeeded": 1, "failed": 1, "conflicted": 1},
    }


@pytest.mark.parametrize(
    ("stage", "interrupted"),
    [
        pytest.param("collect", "collector.collect.side_effect", id="collect"),
        pytest.param("attribute", "attribution.create_attributor.side_effect", id="attribute"),
        pytest.param("output", "output.write.side_effect", id="output"),
    ],
)
def test_an_interrupted_pass_ends_interrupted_at_the_stage_it_reached_and_the_interrupt_propagates(
    cli_env, tmp_path, mocker, stage, interrupted
):
    two_contexts = DiscoveryResult([_make_ctx("1"), _make_ctx("2")])
    settings = {"eca.discover_by_time_range.return_value": two_contexts, interrupted: KeyboardInterrupt()}

    with pytest.raises(KeyboardInterrupt):
        _stubbed_pass(mocker, tmp_path, settings)

    assert _pass_end(tmp_path / "records.jsonl") == {
        "status": "interrupted",
        "stage": stage,
        "counts": {"discovered": 2, "started": 1, "attributed": 0, "succeeded": 0, "failed": 0, "conflicted": 0},
    }


def test_a_pass_that_a_connector_ends_with_system_exit_ends_failed_and_the_command_exits_with_its_code(
    cli_env, tmp_path, mocker
):
    with pytest.raises(SystemExit) as exited:
        _stubbed_pass(mocker, tmp_path, {"collector.collect.side_effect": SystemExit(3)})

    assert (exited.value.code, _pass_end(tmp_path / "records.jsonl")) == (
        3,
        {
            "status": "failed",
            "stage": "collect",
            "reason": {"code": "exception", "details": {"error_type": "SystemExit"}},
            "counts": {"discovered": 1, "started": 1, "attributed": 0, "succeeded": 0, "failed": 0, "conflicted": 0},
        },
    )


def test_a_pass_interrupted_after_incomplete_discovery_ends_interrupted_at_collect_with_discovered_null(
    cli_env, tmp_path, mocker
):
    settings = {**_incomplete_discovery(), "collector.collect.side_effect": KeyboardInterrupt()}

    with pytest.raises(KeyboardInterrupt):
        _stubbed_pass(mocker, tmp_path, settings)

    assert _pass_end(tmp_path / "records.jsonl") == {
        "status": "interrupted",
        "stage": "collect",
        "counts": {"discovered": None, "started": 1, "attributed": 0, "succeeded": 0, "failed": 0, "conflicted": 0},
    }


def test_sigterm_ends_the_process_during_a_pass_with_its_start_record_whole_and_no_end_record(tmp_path):
    reporting_on = {"NVAB_REPORTING_INSTALLATION_ID": "site-a", "NVAB_REPORTING_LOG_FILE": "records.jsonl"}

    # The stand-in sacct sends SIGTERM to the CLI that runs it, while discovery waits for it.
    result = _run_cli(tmp_path, "kill -TERM $PPID; sleep 5", reporting_on)

    assert result.returncode == -signal.SIGTERM, result.stderr
    assert (tmp_path / "records.jsonl").read_text().endswith("\n")
    assert [record["kind"] for record in _records(tmp_path / "records.jsonl")] == ["pass_started"]


def test_a_pass_that_raises_after_incomplete_discovery_ends_failed_with_its_error_not_with_discovery_incomplete(
    cli_env, tmp_path, mocker
):
    mocker.patch("attribution_blueprint.orchestrator._summarize_result", side_effect=RuntimeError("summary bug"))

    assert _stubbed_pass(mocker, tmp_path, _incomplete_discovery()) == 1

    assert _pass_end(tmp_path / "records.jsonl") == {
        "status": "failed",
        "stage": "output",
        "reason": {"code": "exception", "details": {"error_type": "RuntimeError"}},
        "counts": {"discovered": None, "started": 1, "attributed": 0, "succeeded": 0, "failed": 0, "conflicted": 0},
    }


# The second run of an on/off comparison: how reporting is set, broken or driven, and the output that shows it ran.
REPORTING_COLUMNS = pytest.mark.parametrize(
    ("section", "break_reporting", "proof"),
    [
        pytest.param(REPORTING, lambda mocker: None, '"kind":"pass_started"', id="on"),
        pytest.param(UNWRITABLE, lambda mocker: None, FIRST_DROP + "FileNotFoundError", id="log-unwritable"),
        pytest.param(RECORDS, _break_reporting, FIRST_DROP + "RuntimeError", id="reporting-raises"),
        # a heartbeat before discovery returns: stage discover without progress_at
        pytest.param(REPORTING, _beat_after_each_record, '"stage":"discover","counts"', id="heartbeats"),
    ],
)


@REPORTING_COLUMNS
@pytest.mark.parametrize(
    ("configs", "args", "settings", "exit_code", "pass_stats"),
    [
        pytest.param(
            {"p": WINDOW},
            (),
            lambda: {"eca.discover_by_time_range.return_value": DiscoveryResult([])},
            0,
            [dict(attempted=0, started=0, attributed=0, succeeded=0, failed=0, conflicted=0)],
            id="no-work-in-window",
        ),
        pytest.param(
            {"p": ""},
            (),
            lambda: {"eca.discover.return_value": DiscoveryResult([])},
            0,
            [dict(attempted=0, started=0, attributed=0, succeeded=0, failed=0, conflicted=0)],
            id="no-selection",
        ),
        pytest.param(
            {"p": IDS},
            (),
            _mixed_outcomes,
            0,
            [dict(attempted=4, started=4, attributed=2, succeeded=1, failed=1, conflicted=1)],
            id="mixed-outcomes",
        ),
        pytest.param(
            {"p": WINDOW},
            (),
            lambda: {"eca.discover_by_time_range.side_effect": RuntimeError("sacct failed")},
            1,
            [dict(attempted=0, started=0, attributed=0, succeeded=0, failed=0, conflicted=0)],
            id="discovery-raises",
        ),
        pytest.param(
            {"p": WINDOW},
            (),
            _incomplete_discovery,
            1,
            [dict(attempted=1, started=1, attributed=1, succeeded=1, failed=0, conflicted=0)],
            id="discovery-incomplete",
        ),
        pytest.param(
            {"p": WINDOW},
            (),
            lambda: {"attribution.get_attribution.side_effect": RuntimeError("verdict failed")},
            1,
            [dict(attempted=1, started=1, attributed=0, succeeded=0, failed=1, conflicted=0)],
            id="every-execution-fails",
        ),
        pytest.param(
            {"p": WINDOW},
            ("--strict",),
            lambda: {"collector.collect.return_value": []},  # a verdict without evidence is incomplete
            1,
            [dict(attempted=1, started=1, attributed=1, succeeded=1, failed=0, conflicted=0)],
            id="strict-with-incomplete-evidence",
        ),
        pytest.param(
            {"a": WINDOW, "b": WINDOW, "c": "[eca.slurm\n", "d": WINDOW},
            (),
            lambda: {
                "eca.discover_by_time_range.side_effect": [
                    DiscoveryResult([_make_ctx("1")]),
                    RuntimeError("sacct failed"),
                ]
            },
            1,
            [
                dict(attempted=1, started=1, attributed=1, succeeded=1, failed=0, conflicted=0),
                dict(attempted=0, started=0, attributed=0, succeeded=0, failed=0, conflicted=0),
            ],
            id="failed-config-skips-the-rest",
        ),
        pytest.param(
            {"p": WINDOW},
            (),
            lambda: {
                "eca.last_discovery_stats": {"filtered": 1, "malformed": 2, "redeliveries": 3, "superseded": 4},
            },
            0,
            [dict(attempted=1, started=1, attributed=1, succeeded=1, failed=0, conflicted=0)],
            id="adapter-counts-skipped-events",
        ),
        pytest.param(
            {"p": WINDOW},
            (),
            lambda: {
                "eca.discover_by_time_range.return_value": DiscoveryResult([_make_ctx("1"), _make_ctx("2")]),
                "collector.collect.side_effect": [_http_error(403), _partial()],
                "collector.first_failure": _http_error(403),
            },
            0,
            [dict(attempted=2, started=2, attributed=2, succeeded=2, failed=0, conflicted=0)],
            id="collections-fail-or-are-partial",
        ),
    ],
)
@pytest.mark.usefixtures("reader")  # so the on column records metrics through the SDK in every test order
def test_selected_jobs_verdicts_outputs_counters_and_the_exit_code_are_the_same_with_reporting_on_or_off(
    cli_env, tmp_path, mocker, capsys, configs, args, settings, exit_code, pass_stats, section, break_reporting, proof
):
    off = _StubbedRun(mocker, tmp_path / "off", configs, "", settings())
    off_code = cli.main([*off.argv, *args])
    break_reporting(mocker)
    on = _StubbedRun(mocker, tmp_path / "on", configs, section, settings())

    assert (cli.main([*on.argv, *args]), on.seen()) == (off_code, off.seen())
    assert [stats for stats, _ in off.seen()[1]] == pass_stats
    logged = capsys.readouterr().err + "".join(cli_env.texts)
    assert (off_code, proof in logged) == (exit_code, True)


@REPORTING_COLUMNS
@pytest.mark.usefixtures("reader")  # so the on column records metrics through the SDK in every test order
def test_an_interrupted_run_raises_after_the_same_calls_with_reporting_on_or_off(
    cli_env, tmp_path, mocker, capsys, section, break_reporting, proof
):
    off = _StubbedRun(mocker, tmp_path / "off", {"p": WINDOW}, "", _interrupted())
    with pytest.raises(KeyboardInterrupt):
        cli.main(off.argv)
    break_reporting(mocker)
    on = _StubbedRun(mocker, tmp_path / "on", {"p": WINDOW}, section, _interrupted())

    with pytest.raises(KeyboardInterrupt):
        cli.main(on.argv)

    logged = capsys.readouterr().err + "".join(cli_env.texts)
    assert (on.seen(), proof in logged) == (off.seen(), True)


def test_the_logs_close_before_the_final_metrics_push(cli_env, mocker):
    push = mocker.patch.object(cli.telemetry, "enable_metrics_from_env").return_value
    close = mocker.spy(reporting.RecordLogs, "close")
    push.shutdown.side_effect = lambda: close.assert_called_once()

    assert cli.main([]) == 0

    push.shutdown.assert_called_once()


def test_each_configuration_after_a_failed_pass_is_reported_skipped_as_a_pass_of_its_own(cli_env, tmp_path, mocker):
    log_file = tmp_path / "records.jsonl"
    mocker.patch.object(SlurmExecutionContextAdapter, "discover", side_effect=RuntimeError("sacct failed"))

    assert cli.main(_configs(tmp_path / "configs", {"a": "", "b": "", "c": ""}, _reporting_section(log_file))) == 1

    started, failed, b, c = _records(log_file)
    assert [(r["config"], r["kind"], r["status"], r["seq"]) for r in (started, failed, b, c)] == [
        ("a", "pass_started", "started", 0),
        ("a", "pass_finished", "failed", 1),
        ("b", "pass_finished", "skipped", 0),
        ("c", "pass_finished", "skipped", 0),
    ]
    assert len({started["pass_id"], b["pass_id"], c["pass_id"]}) == 3
    record_and_pass_fields = {
        *("schema_version", "record_id", "kind", "installation_id", "component", "source", "status", "observed_at"),
        *("pass_id", "seq", "config"),
    }
    assert set(b) == set(c) == record_and_pass_fields


def test_a_skipped_record_that_cannot_be_built_is_dropped_and_counted_and_the_exit_code_is_kept(
    cli_env, tmp_path, mocker
):
    mocker.patch.object(uuid, "uuid4", side_effect=RuntimeError("reporting bug"))  # for the pass of a, and of b
    mocker.patch.object(SlurmExecutionContextAdapter, "discover", side_effect=RuntimeError("sacct failed"))
    section = _reporting_section(tmp_path / "records.jsonl")

    assert cli.main(_configs(tmp_path / "configs", {"a": "", "b": ""}, section)) == 1

    assert cli_env.warnings == [
        FIRST_DROP + "RuntimeError (config: a)",
        "operational reporting dropped records: 3 (config: a, b)",
    ]


@pytest.mark.parametrize(
    ("first", "mode", "error"),
    [
        pytest.param("[workload]\ngpus_per_node = 0", 0o644, SystemExit, id="invalid-setting"),
        pytest.param("", 0o000, PermissionError, id="unreadable-file", marks=UNLESS_ROOT),
    ],
)
def test_configurations_after_an_invalid_or_unreadable_one_are_reported_skipped_and_its_error_propagates(
    cli_env, tmp_path, monkeypatch, first, mode, error
):
    log_file = tmp_path / "records.jsonl"
    # Reporting is set in the environment, so a skipped record takes its settings as a run does, not from TOML only.
    monkeypatch.setenv("NVAB_REPORTING_INSTALLATION_ID", "site-a")
    monkeypatch.setenv("NVAB_REPORTING_LOG_FILE", str(log_file))
    # b's invalid value is not checked, since b never runs.
    argv = _configs(tmp_path / "configs", {"a": first, "b": "[workload]\ngpus_per_node = 0"})
    (tmp_path / "configs" / "a.toml").chmod(mode)

    with pytest.raises(error):
        cli.main(argv)

    assert [(r["config"], r["kind"], r["status"]) for r in _records(log_file)] == [("b", "pass_finished", "skipped")]


@pytest.mark.parametrize(
    ("broken", "mode"),
    [
        pytest.param("[reporting\n", 0o644, id="invalid-toml"),
        pytest.param('[reporting]\npath = "test"\n', 0o644, id="no-installation-id"),
        pytest.param(f"[eca.slurm]\nbogus = 1\n{RECORDS}", 0o644, id="unknown-key"),
        pytest.param("x = " + "1" * 5000, 0o644, id="integer-too-long"),
        pytest.param(REPORTING, 0o000, id="unreadable", marks=UNLESS_ROOT),
    ],
)
def test_a_later_configuration_whose_settings_cannot_be_read_gets_no_record_and_the_rest_still_do(
    cli_env, tmp_path, mocker, broken, mode
):
    log_file = tmp_path / "records.jsonl"
    section = _reporting_section(log_file)
    argv = _configs(tmp_path / "configs", {"a": section, "b": broken, "c": section})
    (tmp_path / "configs" / "b.toml").chmod(mode)
    mocker.patch.object(SlurmExecutionContextAdapter, "discover", side_effect=RuntimeError("sacct failed"))

    assert cli.main(argv) == 1

    assert [(r["config"], r["status"]) for r in _records(log_file)] == [
        ("a", "started"),
        ("a", "failed"),
        ("c", "skipped"),
    ]
    assert cli_env.warnings == []


@pytest.mark.parametrize("section", [pytest.param("", id="reporting-off"), pytest.param(RECORDS, id="reporting-on")])
def test_a_later_configuration_nested_too_deeply_to_parse_gets_no_record_and_the_exit_code_stays_2(
    cli_env, tmp_path, section
):
    nested = "x = " + "[" * 600 + "]" * 600  # tomllib raises RecursionError for it, not TOMLDecodeError
    argv = _configs(tmp_path / "configs", {"a": "[workload]\ngpus_per_node = 0", "b": nested}, section)

    with pytest.raises(SystemExit) as raised:
        cli.main(argv)

    assert raised.value.code == 2
    assert not (tmp_path / "records.jsonl").exists()
    assert cli_env.warnings == []


def test_a_later_configuration_whose_settings_raise_any_other_error_gets_no_record_and_a_warning(
    cli_env, tmp_path, mocker
):
    mocker.patch.object(cli, "ReportingSettings").from_section.side_effect = TypeError("reporting bug")
    mocker.patch.object(SlurmExecutionContextAdapter, "discover", side_effect=RuntimeError("sacct failed"))
    log_file = tmp_path / "records.jsonl"

    assert cli.main(_configs(tmp_path / "configs", {"a": "", "b": "", "c": ""}, _reporting_section(log_file))) == 1

    assert [(r["config"], r["status"]) for r in _records(log_file)] == [("a", "started"), ("a", "failed")]
    warning = "operational reporting failed, a configuration that did not run has no record: TypeError"
    assert cli_env.warnings == [warning, warning]


@pytest.mark.parametrize("section", [pytest.param("", id="reporting-off"), pytest.param(RECORDS, id="reporting-on")])
def test_no_setting_of_a_configuration_that_did_not_run_is_logged(cli_env, tmp_path, monkeypatch, mocker, section):
    mocker.patch.object(SlurmExecutionContextAdapter, "discover_by_ids", side_effect=RuntimeError("sacct failed"))
    monkeypatch.setenv("NVAB_ECA_SLURM_IDS", "2")  # replaces the ids of b, which a merge of all its settings logs
    argv = _configs(tmp_path / "configs", {"a": "", "b": '[eca.slurm]\nids = "never-run"'}, section)

    assert cli.main(argv) == 1

    assert not cli_env.mention("never-run")


def test_configurations_after_an_interrupted_pass_get_no_record(cli_env, tmp_path, mocker):
    log_file = tmp_path / "records.jsonl"
    mocker.patch.object(SlurmExecutionContextAdapter, "discover", side_effect=KeyboardInterrupt())

    with pytest.raises(KeyboardInterrupt):
        cli.main(_configs(tmp_path / "configs", {"a": "", "b": ""}, _reporting_section(log_file)))

    assert [(r["config"], r["status"]) for r in _records(log_file)] == [("a", "started"), ("a", "interrupted")]


def test_a_kafka_pass_reports_the_events_its_discovery_skipped_by_reason_apart_from_its_counts(
    cli_env, tmp_path, mocker
):
    _kafka_boundary(mocker, FakeConsumer(_every_skip()))
    log_file = tmp_path / "records.jsonl"

    assert cli.main(_configs(tmp_path / "configs", {"k": KAFKA}, _reporting_section(log_file))) == 0

    [finished] = _of_kind(log_file, "pass_finished")
    assert (finished["skipped_events"], finished["counts"]["discovered"]) == (
        {"filtered": 1, "malformed": 2, "redeliveries": 3, "superseded": 4},
        2,
    )


NO_SKIPS = {"filtered": 0, "malformed": 0, "redeliveries": 0, "superseded": 0}


@pytest.mark.parametrize(
    ("stats", "skipped"),
    [
        pytest.param(
            {"filtered": 1, "malformed": 2, "redeliveries": 3},
            {"filtered": 1, "malformed": 2, "redeliveries": 3, "superseded": None},
            id="count-left-out",
        ),
        pytest.param(
            {"filtered": 1, "malformed": 2, "redeliveries": 3, "superseded": "4"},
            {"filtered": 1, "malformed": 2, "redeliveries": 3, "superseded": None},
            id="count-not-an-integer",
        ),
        pytest.param({**NO_SKIPS, "filtered": True}, {**NO_SKIPS, "filtered": None}, id="count-true"),
        pytest.param({**NO_SKIPS, "filtered": False}, {**NO_SKIPS, "filtered": None}, id="count-false"),
        pytest.param({**NO_SKIPS, "filtered": -1}, {**NO_SKIPS, "filtered": None}, id="count-negative"),
        pytest.param({**NO_SKIPS, "filtered": 2**53}, {**NO_SKIPS, "filtered": None}, id="count-above-max"),
        pytest.param(None, dict.fromkeys(NO_SKIPS), id="stats-not-a-mapping"),
        pytest.param(NO_SKIPS, NO_SKIPS, id="nothing-skipped"),
    ],
)
def test_each_skipped_event_count_is_kept_and_one_that_the_adapter_leaves_out_or_records_do_not_accept_is_null(
    cli_env, tmp_path, mocker, stats, skipped
):
    settings = {"eca.last_discovery_stats": stats}

    assert _stubbed_pass(mocker, tmp_path, settings) == 0

    assert (_pass_end(tmp_path / "records.jsonl"), cli_env.warnings) == (
        {
            "status": "succeeded",
            "counts": {"discovered": 1, "started": 1, "attributed": 1, "succeeded": 1, "failed": 0, "conflicted": 0},
            "skipped_events": skipped,
        },
        [],
    )


@pytest.mark.parametrize(
    ("partitions", "commit_errors"),
    [pytest.param((0,), (0,), id="nothing-committed"), pytest.param((0, 1), (1,), id="committed-subset")],
)
def test_a_kafka_pass_whose_discovery_fails_or_does_not_complete_gives_discovered_and_each_skip_reason_as_null(
    cli_env, tmp_path, mocker, partitions, commit_errors
):
    first, second = _events()
    messages = [*_structured([first]), *_structured([second], partition=partitions[-1], first_offset=1)]
    _kafka_boundary(mocker, FakeConsumer(messages, partitions=partitions, commit_errors=commit_errors))
    log_file = tmp_path / "records.jsonl"

    assert cli.main(_configs(tmp_path / "configs", {"k": KAFKA}, _reporting_section(log_file))) == 1

    [finished] = _of_kind(log_file, "pass_finished")
    assert (finished["counts"]["discovered"], finished["skipped_events"]) == (None, dict.fromkeys(NO_SKIPS))


# Heartbeats


def test_the_heartbeat_thread_beats_every_interval_on_a_daemon_thread_until_it_is_stopped_even_after_a_beat_fails(
    tmp_path, mocker
):
    tried = threading.Semaphore(0)

    def fail(*_args: object, **_fields: object) -> None:
        tried.release()
        raise RuntimeError("reporting bug")

    mocker.patch.object(reporting, "new_record", side_effect=fail)
    heartbeat = reporting._Heartbeat(_reporter(tmp_path / "records.jsonl").beat, 0.01)

    heartbeat.start()
    beaten = [tried.acquire(timeout=5), tried.acquire(timeout=5)]
    heartbeat.stop()
    heartbeat._thread.join(5)

    assert (beaten, heartbeat._thread.daemon, heartbeat._thread.is_alive()) == ([True, True], True, False)


def test_a_pass_runs_its_heartbeat_at_the_configured_interval_from_its_start_until_it_finishes(
    cli_env, tmp_path, mocker, monkeypatch
):
    heartbeat = mocker.patch.object(reporting, "_Heartbeat")
    discover = mocker.patch.object(SlurmExecutionContextAdapter, "discover", return_value=DiscoveryResult([]))
    discover.side_effect = lambda: heartbeat.call_args.args[0]() or DEFAULT  # a beat of the heartbeat thread
    monkeypatch.setenv("NVAB_REPORTING_HEARTBEAT_SECONDS", "15")
    (tmp_path / "hourly.toml").write_text(_reporting_section(tmp_path / "records.jsonl"))

    assert cli.main(["--config", "hourly.toml"]) == 0

    assert (heartbeat.call_args.args[1], heartbeat.return_value.mock_calls) == (15, [call.start(), call.stop()])
    assert [record["kind"] for record in _records(tmp_path / "records.jsonl")] == [
        "pass_started",
        "heartbeat",
        "heartbeat",  # written when discovery returns
        "pass_finished",
    ]


def test_each_heartbeat_reports_the_stage_of_the_pass_and_when_it_last_progressed(cli_env, tmp_path, mocker):
    _tick(mocker)
    run = _StubbedRun(mocker, tmp_path / "configs", {"p": WINDOW}, _reporting_section(tmp_path / "records.jsonl"), {})
    run.stubs.configure_mock(
        **{
            "eca.discover_by_time_range.side_effect": run.beat,
            "collector.collect.side_effect": run.beat,
            "attribution.get_attribution.side_effect": run.beat,
            "output.write.side_effect": run.beat,
            "output.close.side_effect": run.beat,
        }
    )

    assert cli.main(run.argv) == 0

    heartbeats = _of_kind(tmp_path / "records.jsonl", "heartbeat")
    assert [(heartbeat["stage"], heartbeat.get("progress_at")) for heartbeat in heartbeats] == [
        ("discover", None),
        ("discover", "2026-11-10T08:00:00.000Z"),  # written when discovery returns
        ("collect", "2026-11-10T08:00:01.000Z"),
        ("attribute", "2026-11-10T08:00:02.000Z"),
        ("output", "2026-11-10T08:00:03.000Z"),
        ("output", "2026-11-10T08:00:04.000Z"),  # the execution finished
    ]


def test_heartbeats_that_continue_without_progress_keep_the_same_progress_at(tmp_path, mocker):
    _tick(mocker)
    reporter = _reporter(tmp_path / "records.jsonl")

    reporter.discovered(STATS, incomplete=False)
    reporter.beat()
    reporter.beat()

    assert [heartbeat["progress_at"] for heartbeat in _of_kind(tmp_path / "records.jsonl", "heartbeat")] == [
        "2026-11-10T08:00:00.000Z",
        "2026-11-10T08:00:00.000Z",
        "2026-11-10T08:00:00.000Z",
    ]


def test_a_heartbeat_reports_the_counts_of_the_pass_as_of_its_last_progress(tmp_path):
    stats = {"attempted": 2, "started": 0, "attributed": 0, "succeeded": 0, "failed": 0, "conflicted": 0}
    reporter = _reporter(tmp_path / "records.jsonl")

    reporter.beat()
    reporter.discovered(stats, incomplete=False)
    stats["started"] = 1  # the orchestrator counts each change before it tells the reporter
    reporter.context_started(_make_ctx("1"))
    stats.update(attributed=1, succeeded=1)
    reporter.context_finished("attributed")
    stats["started"] = 2
    reporter.beat()

    heartbeats = _of_kind(tmp_path / "records.jsonl", "heartbeat")
    assert [heartbeat["counts"] for heartbeat in heartbeats] == [
        {"discovered": None, "started": 0, "attributed": 0, "succeeded": 0, "failed": 0, "conflicted": 0},
        {"discovered": 2, "started": 0, "attributed": 0, "succeeded": 0, "failed": 0, "conflicted": 0},
        {"discovered": 2, "started": 1, "attributed": 1, "succeeded": 1, "failed": 0, "conflicted": 0},
    ]


def test_no_heartbeat_is_written_after_the_pass_finishes_even_if_its_end_record_is_dropped(tmp_path, mocker):
    heartbeat = mocker.patch.object(reporting, "_Heartbeat")
    mocker.patch.object(
        reporting, "new_record", wraps=reporting.new_record, side_effect=[RuntimeError("reporting bug"), DEFAULT]
    )
    reporter = _reporter(tmp_path / "records.jsonl")

    reporter.pass_finished(STATS)
    reporter.beat()

    assert (heartbeat.return_value.mock_calls, (tmp_path / "records.jsonl").exists()) == ([call.stop()], False)


def _lock_seen_during(mocker, owner: object, name: str, lock: threading.RLock) -> list[bool]:
    """Wrap ``owner.name`` to note, at each call, whether another thread can take ``lock``; return the notes.

    The other thread tries without waiting, and gives back the lock if it gets it, so a missing lock fails the test
    instead of blocking it.
    """
    free: list[bool] = []

    def try_from_another_thread() -> None:
        got = lock.acquire(blocking=False)
        if got:
            lock.release()
        free.append(got)

    def note(*_args: object, **_kwargs: object) -> object:
        other = threading.Thread(target=try_from_another_thread)
        other.start()
        other.join()
        return DEFAULT

    mocker.patch.object(owner, name, wraps=getattr(owner, name), side_effect=note)
    return free


def test_a_heartbeat_holds_the_pass_lock_while_it_writes_so_no_seq_is_used_twice(tmp_path, mocker):
    reporter = _reporter(tmp_path / "records.jsonl")
    free = _lock_seen_during(mocker, reporter._log, "write", reporter._lock)

    reporter.beat()
    reporter.beat()

    assert free == [False, False]


def test_a_stage_change_holds_the_pass_lock_so_no_heartbeat_pairs_the_new_stage_with_the_progress_before_it(
    tmp_path, mocker
):
    reporter = _reporter(tmp_path / "records.jsonl")
    reporter.discovered(STATS, incomplete=False)
    free = _lock_seen_during(mocker, reporter._clock, "enter", reporter._lock)

    reporter._enter(Stage.ATTRIBUTE)

    assert (free, reporter._clock.stage) == ([False], Stage.ATTRIBUTE)


@pytest.mark.parametrize(
    ("use", "inside"),
    [
        pytest.param(lambda log: log.write(RECORD), "_append", id="write"),
        pytest.param(lambda log: log.drop(OSError()), "_config_names", id="drop"),
        pytest.param(lambda log: log.close(), "_close_file", id="close"),
    ],
)
def test_a_record_log_holds_its_lock_while_it_writes_drops_or_closes_so_no_other_thread_can_use_it_then(
    tmp_path, mocker, use, inside
):
    log = RecordLog(str(tmp_path / "records.jsonl"))
    free = _lock_seen_during(mocker, log, inside, log._lock)

    use(log)

    assert free == [False]


# Execution records


def test_execution_records_carry_exactly_the_identity_values_of_their_context(cli_env, tmp_path, mocker):
    contexts = [
        {**_make_ctx("1"), "scheduler": "slurm", "attempt_id": "a-1"},
        {**_make_ctx("2"), "job_id": "team-a/train-2", "cluster": "west"},
        {**_make_ctx("3"), "job_id": "job 3", "cluster": TOKEN},  # values that records cannot hold
    ]

    assert _stubbed_pass(mocker, tmp_path, {"eca.discover_by_time_range.return_value": DiscoveryResult(contexts)}) == 0

    identities = [
        {"context_id": "1", "scheduler": "slurm", "job_id": "1", "attempt_id": "a-1"},
        {"context_id": "2", "job_id": "team-a/train-2", "cluster": "west"},
        {"context_id": "3"},
    ]
    started = [record["execution"] for record in _of_kind(tmp_path / "records.jsonl", "context_started")]
    finished = [record["execution"] for record in _of_kind(tmp_path / "records.jsonl", "context_finished")]
    assert (started, finished) == (identities, identities)


def test_a_context_id_that_records_cannot_hold_drops_every_record_of_the_execution_and_counts_them(
    cli_env, tmp_path, mocker
):
    bad_id = {"eca.discover_by_time_range.return_value": DiscoveryResult([{**_make_ctx("1"), "id": "job 1"}])}

    assert _stubbed_pass(mocker, tmp_path, bad_id) == 0

    kinds = [record["kind"] for record in _records(tmp_path / "records.jsonl")]
    assert (kinds, _pass_end(tmp_path / "records.jsonl")["status"]) == (
        ["pass_started", "heartbeat", "pass_finished"],
        "succeeded",
    )
    assert cli_env.warnings == [
        FIRST_DROP + "InvalidRecordError (config: p)",
        "operational reporting dropped records: 4 (config: p)",
    ]


def test_an_execution_whose_start_is_dropped_gets_no_end_record_with_the_identity_of_the_one_before(
    cli_env, tmp_path, mocker
):
    mocker.patch.object(
        reporting, "_Execution", wraps=reporting._Execution, side_effect=[DEFAULT, RuntimeError("reporting bug")]
    )
    two_contexts = {"eca.discover_by_time_range.return_value": DiscoveryResult([_make_ctx("1"), _make_ctx("2")])}

    assert _stubbed_pass(mocker, tmp_path, two_contexts) == 0

    finished = _of_kind(tmp_path / "records.jsonl", "context_finished")
    assert ([record["execution"] for record in finished], cli_env.warnings) == (
        [{"context_id": "1", "job_id": "1"}],
        [FIRST_DROP + "RuntimeError (config: p)", "operational reporting dropped records: 4 (config: p)"],
    )


def test_the_records_of_an_execution_with_no_start_are_dropped_as_invalid_records(cli_env, tmp_path, mocker):
    mocker.patch.object(reporting.PassReporter, "context_started")

    assert _stubbed_pass(mocker, tmp_path, {}) == 0

    kinds = [record["kind"] for record in _records(tmp_path / "records.jsonl")]
    assert (kinds, cli_env.warnings) == (
        ["pass_started", "heartbeat", "pass_finished"],
        [FIRST_DROP + "InvalidRecordError (config: p)", "operational reporting dropped records: 3 (config: p)"],
    )


@pytest.mark.parametrize(
    ("settings", "ended"),
    [
        pytest.param(
            {"eca.discover_by_time_range.return_value": DiscoveryResult([{**_make_ctx("1"), "state": "FAILED"}])},
            ("attributed", "output", None, ["collect", "attribute", "output"]),
            id="failed-training-job",
        ),
        pytest.param(
            {"output.write.side_effect": RuntimeError("output down")},
            ("attributed", "output", None, ["collect", "attribute", "output"]),
            id="no-output-accepted",
        ),
        pytest.param(
            {"attribution.get_attribution.side_effect": RuntimeError("no verdict")},
            ("failed", "attribute", {"code": "verdict_failed"}, ["collect", "attribute"]),
            id="no-verdict",
        ),
        pytest.param(
            {"attribution.create_attributor.side_effect": AttributorConflictError("attr-1")},
            ("conflicted", "attribute", None, ["collect", "attribute"]),
            id="session-exists",
        ),
        pytest.param(
            {"attribution.create_attributor.side_effect": TimeoutError("service timed out")},
            (
                "failed",
                "attribute",
                {"code": "timeout", "details": {"error_type": "TimeoutError"}},
                ["collect", "attribute"],
            ),
            id="timeout-error",
        ),
    ],
)
def test_each_execution_reports_its_outcome_and_the_stage_it_reached(cli_env, tmp_path, mocker, settings, ended):
    _stubbed_pass(mocker, tmp_path, settings)

    _, _, started, _, _, finished, _ = _records(tmp_path / "records.jsonl")
    assert (started["kind"], finished["kind"]) == ("context_started", "context_finished")
    assert (finished["status"], finished["stage"], finished.get("reason"), list(finished["stage_ms"])) == ended


def test_an_interrupted_execution_keeps_its_start_record_without_an_end_record(cli_env, tmp_path, mocker):
    with pytest.raises(KeyboardInterrupt):
        _stubbed_pass(mocker, tmp_path, {"collector.collect.side_effect": KeyboardInterrupt()})

    assert [record["kind"] for record in _records(tmp_path / "records.jsonl")] == [
        "pass_started",
        "heartbeat",
        "context_started",
        "pass_finished",
    ]


def test_an_execution_reports_the_milliseconds_it_spent_in_each_stage_and_in_all_rounded_down(
    cli_env, tmp_path, mocker
):
    clock = _Clock(mocker)
    timed = {
        "collector.collect.side_effect": clock.advance(30_600),
        "attribution.get_attribution.side_effect": clock.advance(20_600),
        "output.write.side_effect": clock.advance(10_600),
    }

    assert _stubbed_pass(mocker, tmp_path, timed) == 0

    [finished] = _of_kind(tmp_path / "records.jsonl", "context_finished")
    assert (finished["stage_ms"], finished["duration_ms"]) == ({"collect": 30, "attribute": 20, "output": 10}, 61)


def test_a_pass_adds_up_the_stages_of_its_executions_and_counts_closing_its_outputs_in_output(
    cli_env, tmp_path, mocker
):
    clock = _Clock(mocker)
    timed = {
        "eca.discover_by_time_range.return_value": DiscoveryResult([_make_ctx("1"), _make_ctx("2")]),
        "eca.discover_by_time_range.side_effect": clock.advance(5_000),
        "collector.collect.side_effect": clock.advance(30_000),
        "attribution.get_attribution.side_effect": clock.advance(20_000),
        "attribution.get_attribution.return_value": None,  # no verdict, so each execution ends in attribute
        "output.close.side_effect": clock.advance(40_000),
    }

    assert _stubbed_pass(mocker, tmp_path, timed) == 1

    [finished] = _of_kind(tmp_path / "records.jsonl", "pass_finished")
    assert finished["stage_ms"] == {"discover": 5, "collect": 60, "attribute": 40, "output": 40}


@pytest.mark.parametrize(
    ("sacct", "exit_code", "stages"),
    [
        pytest.param("exit 0", 0, ["discover", "output"], id="no-executions"),
        pytest.param(None, 1, ["discover"], id="discovery-raises"),
    ],
)
def test_a_pass_without_executions_counts_closing_its_outputs_only_when_discovery_returned(
    cli_env, tmp_path, sacct, exit_code, stages
):
    assert _slurm_pass(tmp_path, sacct, section=RECORDS) == exit_code

    [finished] = _of_kind(tmp_path / "records.jsonl", "pass_finished")
    assert list(finished["stage_ms"]) == stages


@pytest.mark.parametrize(
    ("break_reporting", "dropped", "stages"),
    [
        pytest.param(
            lambda mocker: mocker.patch.object(reporting._Heartbeat, "start", side_effect=RuntimeError("no thread")),
            1,
            ["discover", "collect", "attribute", "output"],
            id="heartbeat-thread-cannot-start",
        ),
        pytest.param(
            lambda mocker: (
                mocker.patch.object(reporting._Heartbeat, "start", side_effect=OSError()),
                # the start record fails; the heartbeat when discovery returns and the five later records are built
                mocker.patch.object(
                    reporting, "new_record", wraps=reporting.new_record, side_effect=[RuntimeError(), *[DEFAULT] * 6]
                ),
            ),
            2,
            ["discover", "collect", "attribute", "output"],
            id="start-record-and-heartbeat-thread-fail",
        ),
        pytest.param(
            lambda mocker: mocker.patch.object(reporting, "datetime", **{"now.side_effect": RuntimeError("no clock")}),
            5,
            ["discover", "collect", "attribute", "output"],
            id="progress-clock-raises",
        ),
        pytest.param(
            lambda mocker: mocker.patch.object(reporting._StageClock, "enter", side_effect=RuntimeError("no clock")),
            7,
            ["discover"],
            id="stage-clock-raises",
        ),
    ],
)
def test_a_reporting_failure_while_the_pass_runs_is_dropped_and_counted_and_changes_no_verdict_output_or_exit_code(
    cli_env, tmp_path, mocker, break_reporting, dropped, stages
):
    off = _StubbedRun(mocker, tmp_path / "off", {"p": WINDOW}, "", {})
    off_code = cli.main(off.argv)
    break_reporting(mocker)
    on = _StubbedRun(mocker, tmp_path / "on", {"p": WINDOW}, _reporting_section(tmp_path / "records.jsonl"), {})

    assert (cli.main(on.argv), on.seen()) == (off_code, off.seen())
    [finished] = _of_kind(tmp_path / "records.jsonl", "pass_finished")
    assert (finished["status"], list(finished["stage_ms"])) == ("succeeded", stages)
    assert cli_env.warnings == [
        FIRST_DROP + "RuntimeError (config: p)",
        f"operational reporting dropped records: {dropped} (config: p)",
    ]


def test_a_heartbeat_while_the_outputs_close_after_an_interrupt_reports_the_output_stage(cli_env, tmp_path, mocker):
    interrupted = {"collector.collect.side_effect": KeyboardInterrupt()}
    run = _StubbedRun(mocker, tmp_path / "configs", {"p": WINDOW}, RECORDS, interrupted)
    run.stubs.output.close.side_effect = run.beat

    with pytest.raises(KeyboardInterrupt):
        cli.main(run.argv)

    assert [heartbeat["stage"] for heartbeat in _of_kind(tmp_path / "records.jsonl", "heartbeat")] == [
        "discover",
        "output",
    ]


# Evidence records


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        pytest.param(_http_error(401), ("permission_denied", "HTTPError", 401), id="http-401"),
        pytest.param(_http_error(403), ("permission_denied", "HTTPError", 403), id="http-403"),
        pytest.param(_http_error(429), ("unavailable", "HTTPError", 429), id="http-429"),
        pytest.param(_http_error(599), ("unavailable", "HTTPError", 599), id="http-599"),
        pytest.param(_http_error(404), ("exception", "HTTPError", 404), id="http-404"),
        pytest.param(requests.exceptions.RetryError(), ("unavailable", "RetryError", None), id="retries-ran-out"),
        pytest.param(
            _connection_error(NewConnectionError(None, "refused")),
            ("unavailable", "ConnectionError", None),
            id="connection-refused",
        ),
        pytest.param(requests.ConnectTimeout(), ("timeout", "ConnectTimeout", None), id="connect-timeout"),
        pytest.param(
            _connection_error(ReadTimeoutError(None, "/", "read timed out")),
            ("timeout", "ConnectionError", None),
            id="read-timeout-retried-until-retries-ran-out",
        ),
        pytest.param(
            requests.ConnectionError(ReadTimeoutError(None, "/", "read timed out")),
            ("timeout", "ConnectionError", None),
            id="read-timeout-while-reading-the-body",
        ),
        pytest.param(
            KubectlLogsConnectionError("unable to connect to the server"),
            ("unavailable", "KubectlLogsConnectionError", None),
            id="api-server-unreachable",
        ),
        pytest.param(
            FileNotFoundError(2, "No such file", "kubectl"),
            ("missing_file", "FileNotFoundError", None),
            id="no-kubectl",
        ),
        pytest.param(
            MCAError("no loki query template rendered"), ("configuration", "MCAError", None), id="no-template-rendered"
        ),
        pytest.param(
            _http_error(200, requests.exceptions.InvalidJSONError),
            ("exception", "InvalidJSONError", None),
            id="malformed-answer",
        ),
    ],
)
def test_a_failed_collection_gets_the_reason_code_of_its_error(cli_env, tmp_path, mocker, error, reason):
    _stubbed_pass(mocker, tmp_path, {"collector.collect.side_effect": error})

    [evidence] = _of_kind(tmp_path / "records.jsonl", "evidence")
    code, details = evidence["reason"]["code"], evidence["reason"]["details"]
    assert evidence["status"] == "collection_failed"
    assert (code, details["error_type"], details.get("http_status")) == reason


@pytest.mark.parametrize(
    ("settings", "evidence"),
    [
        pytest.param({"collector.collect.return_value": []}, ("empty", None, 0), id="no-observations"),
        pytest.param(
            {"collector.collect.return_value": [], "collector.not_queried": True},
            ("empty", {"code": "not_queried"}, 0),
            id="nothing-to-query",
        ),
        pytest.param(
            {"collector.collect.return_value": [], "collector.truncated": True},
            ("partial", {"code": "truncated"}, 0),
            id="no-observations-and-truncated",
        ),
        pytest.param({"collector.collect.side_effect": _partial()}, ("partial", None, 1), id="partial-without-a-cause"),
        pytest.param(
            {"collector.collect.side_effect": _partial(), "collector.truncated": True},
            ("partial", {"code": "truncated"}, 1),
            id="partial-and-truncated",
        ),
        pytest.param(
            {
                "collector.collect.side_effect": _partial(),
                "collector.truncated": True,
                "collector.first_failure": _http_error(403),
            },
            ("partial", {"code": "permission_denied", "details": {"error_type": "HTTPError", "http_status": 403}}, 1),
            id="partial-after-a-denied-query-and-truncated",
        ),
    ],
)
def test_an_evidence_record_gives_the_status_and_reason_of_each_way_a_collection_ends(
    cli_env, tmp_path, mocker, settings, evidence
):
    _stubbed_pass(mocker, tmp_path, settings)

    [record] = _of_kind(tmp_path / "records.jsonl", "evidence")
    assert (record["status"], record.get("reason"), record["counts"]["observations_collected"]) == evidence


def test_a_local_file_collection_that_cuts_a_file_to_max_bytes_is_partial_and_truncated(cli_env, tmp_path, mocker):
    log = tmp_path / "app.log"
    log.write_text("first line\nlast line\n")
    run = _StubbedRun(mocker, tmp_path / "configs", {"p": WINDOW}, RECORDS, {})
    run.stubs.collector = LocalFileLogConnector(log_path_templates=[str(log)], max_bytes_per_file=10)

    assert cli.main(run.argv) == 0

    [record] = _of_kind(tmp_path / "records.jsonl", "evidence")
    assert (record["status"], record.get("reason"), record["counts"]["observations_collected"]) == (
        "partial",
        {"code": "truncated"},
        1,
    )


def test_each_evidence_source_of_an_execution_reports_its_own_collection_outcome(cli_env, tmp_path, mocker):
    # A status that the PromQL connector does not retry, so its error keeps the answer.
    node_metrics = {"node_metrics.source": Source.NODE_METRICS, "node_metrics.collect.side_effect": _http_error(500)}
    run = _StubbedRun(mocker, tmp_path / "configs", {"p": WINDOW}, RECORDS, node_metrics)
    run.metrics_connectors.append(run.stubs.node_metrics)

    assert cli.main(run.argv) == 0

    _, _, started, *evidence, _, finished, end = _records(tmp_path / "records.jsonl")  # applog's ingestion is last
    assert [(r["kind"], r["evidence_source"], r["status"], r["counts"], r.get("reason")) for r in evidence] == [
        ("evidence", "applog", "ok", {"observations_collected": 1}, None),
        (
            "evidence",
            "node_metrics",
            "collection_failed",
            {"observations_collected": 0},
            {"code": "unavailable", "details": {"error_type": "HTTPError", "http_status": 500}},
        ),
    ]
    assert all((r["pass_id"], r["execution"]) == (started["pass_id"], started["execution"]) for r in evidence)
    assert (started["kind"], finished["status"], end["status"]) == ("context_started", "attributed", "succeeded")


def test_a_session_that_does_not_open_keeps_the_evidence_record_and_reports_its_observations_not_sent(
    cli_env, tmp_path, mocker
):
    _stubbed_pass(mocker, tmp_path, {"attribution.create_attributor.side_effect": TimeoutError("service timed out")})

    _, _, started, *records, _ = _records(tmp_path / "records.jsonl")
    assert [(r["kind"], r["status"], r.get("counts")) for r in records] == [
        ("evidence", "ok", {"observations_collected": 1}),
        ("ingestion", "not_sent", _ingestion_counts(1)),
        ("context_finished", "failed", None),
    ]
    assert records[1]["execution"] == started["execution"]


def test_the_evidence_record_of_a_connector_without_the_attributes_of_its_protocol_is_dropped_and_counted(
    cli_env, tmp_path, mocker
):
    run = _StubbedRun(mocker, tmp_path / "configs", {"p": WINDOW}, RECORDS, {"collector.collect.return_value": []})
    del run.stubs.collector.not_queried

    assert cli.main(run.argv) == 0

    assert _of_kind(tmp_path / "records.jsonl", "evidence") == []
    assert FIRST_DROP + "AttributeError (config: p)" in cli_env.warnings
    assert cli_env.warnings[-1] == "operational reporting dropped records: 1 (config: p)"


# Ingestion records


def _ingestion_counts(collected: int, **given: int | None) -> dict[str, int | None]:
    """Return the counts of an ingestion record of ``collected`` observations: ``given``, and 0 for each other count."""
    return dict.fromkeys(EvidenceCount, 0) | {"observations_collected": collected} | given


def _applog_ingestion_report(**given: int | dict[str, int]) -> IngestionReport:
    """Return the orchestrator's ingestion report of applog for ``given``, and 0 for each other count, with no drop."""
    counts = dict.fromkeys(("attempted", "failed", "rejected", "duplicates", "invalid", "empty", "accepted"), 0)
    return _ingestion_report(
        {"connector": "LokiConnector", "source": "applog"}, **(counts | {"dropped": {}, "reason": ""} | given)
    )


@pytest.mark.parametrize(
    ("report", "outcome"),
    [
        pytest.param(
            _applog_ingestion_report(attempted=2, duplicates=2),
            ("none_accepted", _ingestion_counts(2, observations_duplicate=2)),
            id="all-duplicates",
        ),
        pytest.param(
            _applog_ingestion_report(attempted=1, empty=1, dropped={"pre_filtered": 7}),
            ("none_accepted", _ingestion_counts(1, entries_filtered=7)),
            id="all-pre-filtered",
        ),
        pytest.param(
            _applog_ingestion_report(
                attempted=1, accepted=4, dropped={"outside_window": 1, "a_new_reason": 2, "pre_filtered": 3}
            ),
            ("accepted", _ingestion_counts(1, entries_accepted=4, entries_filtered=3, entries_dropped=3)),
            id="unknown-drop-reason-is-dropped-not-filtered",
        ),
        pytest.param(
            _applog_ingestion_report(attempted=2, failed=1, accepted=5, dropped={"pre_filtered": 1}),
            (
                "partial",
                _ingestion_counts(
                    2, observations_uncertain=1, entries_accepted=None, entries_filtered=None, entries_dropped=None
                ),
            ),
            id="uncertain-observation-gives-null-entry-counts",
        ),
        pytest.param(
            _applog_ingestion_report(attempted=1, failed=1, invalid=1),
            ("failed", _ingestion_counts(1, observations_invalid=1)),
            id="invalid-observation-is-not-uncertain",
        ),
    ],
)
def test_an_ingestion_record_counts_each_observation_and_entry_by_what_the_service_answered(report, outcome):
    assert reporting.ingestion_outcome(report) == outcome


@pytest.mark.parametrize(
    ("settings", "outcomes"),
    [
        pytest.param(
            {
                "collector.collect.return_value": [_make_obs(Source.APPLOG), _make_obs(Source.APPLOG)],
                "attribution.ingest_observation.side_effect": [
                    _ingest_response(IngestSummaryV2(accepted=3, dropped={})),
                    ObservationRejectedError(422),
                    _ingest_response(IngestSummaryV2(accepted=2, dropped={})),
                ],
            },
            [
                ("evidence", "applog", "ok", {"observations_collected": 2}),
                ("evidence", "node_metrics", "ok", {"observations_collected": 1}),
                ("ingestion", "applog", "partial", _ingestion_counts(2, observations_rejected=1, entries_accepted=3)),
                ("ingestion", "node_metrics", "accepted", _ingestion_counts(1, entries_accepted=2)),
            ],
            id="both-collections-succeed-and-the-service-rejects-some-observations",
        ),
        pytest.param(
            {
                "collector.collect.side_effect": PartialCollectionError(
                    "query 1: page limit reached", [_make_obs(Source.APPLOG), _make_obs(Source.APPLOG)]
                ),
                "collector.truncated": True,
                "attribution.ingest_observation.side_effect": [
                    ObservationRejectedError(422),
                    ObservationRejectedError(422),
                    _ingest_response(),
                ],
            },
            [
                ("evidence", "applog", "partial", {"observations_collected": 2}),
                ("evidence", "node_metrics", "ok", {"observations_collected": 1}),
                ("ingestion", "applog", "failed", _ingestion_counts(2, observations_rejected=2)),
                ("ingestion", "node_metrics", "accepted", _ingestion_counts(1, entries_accepted=1)),
            ],
            id="truncated-collection-and-every-observation-rejected",
        ),
        pytest.param(
            {"collector.collect.return_value": []},
            [
                ("evidence", "applog", "empty", {"observations_collected": 0}),
                ("evidence", "node_metrics", "ok", {"observations_collected": 1}),
                ("ingestion", "node_metrics", "accepted", _ingestion_counts(1, entries_accepted=1)),
            ],
            id="a-source-that-collected-nothing-gets-no-ingestion-record",
        ),
    ],
)
def test_each_evidence_source_reports_its_collection_and_its_ingestion_apart(
    cli_env, tmp_path, mocker, settings, outcomes
):
    node_metrics = {
        "node_metrics.source": Source.NODE_METRICS,
        "node_metrics.collect.return_value": [_make_obs()],
        "node_metrics.truncated": False,
    }
    run = _StubbedRun(mocker, tmp_path / "configs", {"p": WINDOW}, RECORDS, node_metrics | settings)
    run.metrics_connectors.append(run.stubs.node_metrics)

    assert cli.main(run.argv) == 0

    _, _, started, *records, _, _ = _records(tmp_path / "records.jsonl")
    assert [(r["kind"], r["evidence_source"], r["status"], r["counts"]) for r in records] == outcomes
    assert all((r["pass_id"], r["execution"]) == (started["pass_id"], started["execution"]) for r in records)
    assert not cli_env.mention(FIRST_DROP)


@pytest.mark.parametrize(
    ("kind", "settings", "written"),
    [
        pytest.param("evidence", {}, ["context_started", "ingestion", "context_finished"], id="evidence-record"),
        pytest.param(
            "ingestion",
            {"attribution.create_attributor.side_effect": TimeoutError("service timed out")},
            ["context_started", "evidence", "context_finished"],
            id="not-sent-record",
        ),
    ],
)
def test_a_record_of_an_evidence_source_that_cannot_be_built_is_the_only_one_dropped(
    cli_env, tmp_path, mocker, kind, settings, written
):
    build = reporting.new_record

    def new_record(record_kind: str, **fields: object) -> OperationalRecord:
        if record_kind == kind:
            raise RuntimeError("reporting bug")
        return build(record_kind, **fields)

    mocker.patch.object(reporting, "new_record", side_effect=new_record)
    _stubbed_pass(mocker, tmp_path, settings)

    _, _, *kinds, _ = [record["kind"] for record in _records(tmp_path / "records.jsonl")]
    assert (kinds, cli_env.warnings[-1]) == (written, "operational reporting dropped records: 1 (config: p)")
