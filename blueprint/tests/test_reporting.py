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
import time
import uuid
from collections.abc import Mapping
from functools import partial
from io import FileIO
from pathlib import Path
from unittest.mock import DEFAULT, MagicMock

import pytest
from loguru import logger

from attribution_blueprint import cli, observer, reporting
from attribution_blueprint.connectors.attribution import AttributorConflictError
from attribution_blueprint.connectors.execution_contexts.slurm import SlurmExecutionContextAdapter
from attribution_blueprint.kubernetes.client import KubernetesClientError
from attribution_blueprint.mca import build_config
from attribution_blueprint.operational_metrics import PassMetrics, RetainedGauge
from attribution_blueprint.operations import Count, OperationalRecord
from attribution_blueprint.orchestrator import AttributionOrchestrator
from attribution_blueprint.reporting import RecordLog, RecordLogs
from attribution_blueprint.types import Source

from .test_metrics_push import (
    DISCOVERED,
    FINISHED,
    LAST_DURATION,
    LAST_FINISHED,
    LAST_STARTED,
    PASS_UNITS,
    PASSES,
    STARTED,
    SUCCEEDED,
    _run_cli,
)
from .test_operations_credentials import PASSWORD
from .test_operations_records import TOKEN
from .test_orchestrator import ZERO_STATS, _make_attribution_mock, _make_ctx, _make_obs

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
WINDOW = '[eca.slurm]\nstart_time = "2026-05-01T00:00:00Z"\nend_time = "2026-05-01T01:00:00Z"\n'
IDS = '[eca.slurm]\nids = "1,2,3,4"\n'
REPORTING = '[reporting]\ninstallation_id = "site-a"'
RECORDS = f'{REPORTING}\nlog_file = "records.jsonl"'  # in the directory the CLI runs in
UNWRITABLE_LOG = 'log_file = "missing-dir/records.jsonl"'
UNWRITABLE = f"{REPORTING}\n{UNWRITABLE_LOG}"
END_FIELDS = ("status", "stage", "reason", "counts")
SACCT_SECONDS = 0.1  # how long the stand-in sacct of a pass runs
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


def _points(reader, name, **labels):
    """Return the data points of metric ``name`` whose attributes include ``labels``."""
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
        if labels.items() <= point.attributes.items()
    ]


def _counts_shown(reader, installation: str) -> dict[str, float]:
    """Return the value of each count gauge of ``installation`` by its count name, and of finished by outcome."""
    gauges = {"discovered": DISCOVERED, "started": STARTED, "succeeded": SUCCEEDED}
    shown = {
        count: point.value
        for count, name in gauges.items()
        for point in _points(reader, name, installation=installation)
    }
    return shown | {
        point.attributes["outcome"]: point.value for point in _points(reader, FINISHED, installation=installation)
    }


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


def test_each_drop_adds_to_the_counter_and_sets_the_time_of_the_last_drop_without_labels(reader, tmp_path):
    counted = sum(point.value for point in _points(reader, "attribution.reporting.dropped"))
    before = time.time()
    log = RecordLog(str(tmp_path / "missing" / "records.jsonl"))

    log.write(RECORD)
    log.write(SECOND)

    (last_drop,) = _points(reader, "attribution.reporting.last_dropped.timestamp")
    assert sum(point.value for point in _points(reader, "attribution.reporting.dropped")) == counted + 2
    assert before <= last_drop.value <= time.time()
    assert last_drop.attributes == {}


def test_a_retained_gauge_has_no_point_before_a_value_is_set():
    assert RetainedGauge("test.retained", unit="1", description="Test.")._observe(None) == []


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


def _reporting(installation: str, *lines: str) -> str:
    return "\n".join(["[reporting]", f'installation_id = "{installation}"', *lines])


def _reporting_section(log_file, *lines: str) -> str:
    return _reporting("site-a", f'log_file = "{log_file}"', *lines)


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
        "MCA help: reporting\n\nKeys (--connector reporting <key> <value>):\n  - installation_id\n  - path\n  - log_file\n"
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
    ],
)
def test_an_invalid_setting_stops_the_cli_with_exit_2_unquoted_after_closing_the_logs(
    cli_env, tmp_path, capsys, section, problem
):
    configs = tmp_path / "configs"
    configs.mkdir()
    (configs / "a.toml").write_text(_reporting_section(tmp_path / "missing-dir" / "records.jsonl"))  # drops 2 records
    (configs / "b.toml").write_text(f"[reporting]\n{section}\n")

    with pytest.raises(SystemExit) as raised:
        cli.main(["--configs", str(configs)])

    error = capsys.readouterr().err
    assert raised.value.code == 2
    assert f"error: {problem}\n" in error
    assert TOKEN not in error
    assert cli_env.warnings[-1] == "operational reporting dropped records: 2 (config: a)"
    assert not cli_env.mention(TOKEN)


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
    discover = mocker.patch.object(SlurmExecutionContextAdapter, "discover", return_value=[])
    discover.side_effect = lambda: lines_at_discovery.append(len(_records(log_file))) or DEFAULT

    assert cli.main(["--config", "daily.toml", "--config", "hourly.toml"]) == 0

    daily, hourly = _of_kind(log_file, "pass_started")
    assert lines_at_discovery == [1, 3]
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
    assert records == [("pass_started", False), ("pass_finished", False)]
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
        "operational reporting dropped records: 2 (config: none)",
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
    discover = mocker.patch.object(SlurmExecutionContextAdapter, "discover", return_value=[])
    discover.side_effect = lambda: shutil.rmtree(shared, ignore_errors=True) or DEFAULT

    assert cli.main([f"--config={name}.toml" for name in ["a", "b", "c", TOKEN, "a"]]) == 0

    assert cli_env.warnings == [
        FIRST_DROP + "FileNotFoundError (No such file or directory) (config: a)",
        FIRST_DROP + "FileNotFoundError (No such file or directory) (config: b)",
        NO_CONFIG_WARNING,
        "operational reporting dropped records: 5 (config: a, c)",
        "operational reporting dropped records: 4 (config: b, none)",
    ]
    assert not cli_env.mention(TOKEN)


class _StubbedRun:
    """One CLI run of ``configs`` on the real orchestrator, with stub connectors.

    Each connector is a child of one mock, so ``mock_calls`` keeps every call to a connector in order. The
    configuration's ``reporting`` and the orchestrator's check for incomplete discovery stay real.
    """

    def __init__(
        self, mocker, directory: Path, configs: Mapping[str, str], section: str, settings: Mapping[str, object]
    ) -> None:
        directory.mkdir()
        for name, body in configs.items():
            (directory / f"{name}.toml").write_text(f"{section}\n{body}")
        self.argv = ["--configs", str(directory)]
        self.stubs = MagicMock()
        self.stubs.attach_mock(_make_attribution_mock(), "attribution")
        self.stubs.configure_mock(
            **{
                "eca.discovery_incomplete": False,
                "eca.discover_by_time_range.return_value": [_make_ctx("1")],
                "collector.source": Source.APPLOG,
                "collector.collect.return_value": [_make_obs(Source.APPLOG)],
                **settings,
            }
        )
        self.passes: list[AttributionOrchestrator] = []
        mocker.patch.object(cli, "build_config", side_effect=self.build_config)
        mocker.patch.object(cli, "AttributionOrchestrator", side_effect=self.orchestrator)

    def build_config(self, merged: dict):
        return dataclasses.replace(
            build_config(merged),
            execution_context_adapters=[self.stubs.eca],
            log_connectors=[self.stubs.collector],
            metrics_connectors=[],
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


def _break_reporting(mocker) -> None:
    mocker.patch.object(reporting, "new_record", side_effect=RuntimeError("reporting bug"))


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
        "eca.discover_by_ids.return_value": [_make_ctx("1"), _make_ctx("2"), _make_ctx("3"), _make_ctx("4")],
        "attribution.create_attributor.side_effect": ["attr-1", "attr-2", "attr-3", AttributorConflictError("4")],
        "attribution.get_attribution.side_effect": [{"verdict": {}}, RuntimeError("no verdict"), {"verdict": {}}],
        "output.write.side_effect": [None, RuntimeError("output down")],
    }


def test_the_end_record_of_a_pass_has_the_identity_of_its_start_and_the_next_seq(cli_env, tmp_path):
    (tmp_path / "hourly.toml").write_text(_reporting_section(tmp_path / "records.jsonl", 'path = "test"'))

    assert cli.main(["--config", "hourly.toml"]) == 0

    started, finished = _records(tmp_path / "records.jsonl")
    identity = ("pass_id", "installation_id", "component", "path", "config")
    assert (started["kind"], started["seq"]) == ("pass_started", 0)
    assert (finished["kind"], finished["seq"]) == ("pass_finished", 1)
    assert {key: finished[key] for key in identity} == {key: started[key] for key in identity}


def test_a_dropped_start_record_still_takes_seq_0_so_the_end_record_shows_the_gap(cli_env, tmp_path, mocker):
    mocker.patch.object(reporting, "new_record", wraps=reporting.new_record, side_effect=[RuntimeError(), DEFAULT])
    (tmp_path / "hourly.toml").write_text(_reporting_section(tmp_path / "records.jsonl"))

    assert cli.main(["--config", "hourly.toml"]) == 0

    [finished] = _records(tmp_path / "records.jsonl")
    assert (finished["kind"], finished["seq"]) == ("pass_finished", 1)
    assert cli_env.warnings[-1] == "operational reporting dropped records: 1 (config: hourly)"


def test_duration_ms_is_the_monotonic_time_from_the_pass_started_record_to_the_end_not_from_making_the_reporter(
    tmp_path, mocker
):
    clock = mocker.patch.object(reporting, "monotonic_ns", return_value=10**9)
    log = RecordLog(str(tmp_path / "records.jsonl"))
    reporter = reporting.PassReporter(reporting.ReportingSettings(installation_id="site-a"), log, "hourly")

    clock.return_value = 5 * 10**9
    reporter.pass_started()
    clock.return_value = 5 * 10**9 + 1_500 * 10**6
    reporter.pass_finished(ZERO_STATS, discovery_complete=True)
    log.close()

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
        pytest.param(KubernetesClientError("forbidden", status=403), "exception", id="kubernetes-api-error"),
    ],
)
def test_an_error_that_ends_a_pass_gets_the_code_of_its_kind(error, code):
    assert reporting.error_code(error) == code


def test_a_pass_that_attributes_failed_training_jobs_ends_succeeded_with_its_counts(cli_env, tmp_path, mocker):
    failed_jobs = [{**_make_ctx("1"), "state": "FAILED"}, {**_make_ctx("2"), "state": "FAILED"}]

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
    assert _stubbed_pass(mocker, tmp_path, {"eca.discovery_incomplete": True}) == 1

    assert _pass_end(tmp_path / "records.jsonl") == {
        "status": "failed",
        "stage": "discover",
        "reason": {"code": "discovery_incomplete"},
        "counts": {"discovered": None, "started": 1, "attributed": 1, "succeeded": 1, "failed": 0, "conflicted": 0},
    }


def test_an_adapter_without_discovery_incomplete_fails_its_pass_before_any_verdict_and_stops_the_later_configurations(
    cli_env, tmp_path, mocker
):
    run = _StubbedRun(mocker, tmp_path / "configs", {"a": WINDOW, "b": WINDOW}, RECORDS, {})
    del run.stubs.eca.discovery_incomplete

    assert cli.main(run.argv) == 1

    run.stubs.output.write.assert_not_called()
    assert len(run.passes) == 1  # the second configuration never ran
    assert _pass_end(tmp_path / "records.jsonl") == {
        "status": "failed",
        "stage": "discover",
        "reason": {"code": "exception", "details": {"error_type": "AttributeError"}},
        "counts": {"discovered": None, "started": 0, "attributed": 0, "succeeded": 0, "failed": 0, "conflicted": 0},
    }


def test_a_pass_counts_each_started_execution_once_by_how_it_ended(cli_env, tmp_path, mocker):
    assert _stubbed_pass(mocker, tmp_path, _mixed_outcomes(), IDS) == 0

    assert _pass_end(tmp_path / "records.jsonl") == {
        "status": "partial",
        "reason": {"code": "contexts_failed"},
        "counts": {"discovered": 4, "started": 4, "attributed": 2, "succeeded": 1, "failed": 1, "conflicted": 1},
    }


@pytest.mark.parametrize(
    ("stage", "interrupted", "incomplete", "discovered", "started", "delivered"),
    [
        pytest.param("collect", "collector.collect.side_effect", False, 2, 1, 0, id="collect"),
        pytest.param("attribute", "attribution.create_attributor.side_effect", False, 2, 1, 0, id="attribute"),
        pytest.param("output", "output.write.side_effect", False, 2, 1, 0, id="output"),
        pytest.param("collect", "collector.collect.side_effect", True, None, 1, 0, id="after-incomplete-discovery"),
        pytest.param("output", "output.close.side_effect", False, 2, 2, 2, id="closing-outputs"),
    ],
)
def test_an_interrupted_pass_ends_interrupted_at_the_stage_it_reached_and_the_interrupt_propagates(
    cli_env, tmp_path, mocker, stage, interrupted, incomplete, discovered, started, delivered
):
    two_contexts = [_make_ctx("1"), _make_ctx("2")]
    settings = {"eca.discover_by_time_range.return_value": two_contexts, "eca.discovery_incomplete": incomplete}

    with pytest.raises(KeyboardInterrupt):
        _stubbed_pass(mocker, tmp_path, {**settings, interrupted: KeyboardInterrupt()})

    assert _pass_end(tmp_path / "records.jsonl") == {
        "status": "interrupted",
        "stage": stage,
        "counts": dict(
            discovered=discovered, started=started, attributed=delivered, succeeded=delivered, failed=0, conflicted=0
        ),
    }


def test_a_later_batch_collection_interrupt_reports_collect_without_counting_unstarted_contexts(
    cli_env, tmp_path, mocker
):
    """Report the gather stage after a prior batch already delivered a verdict."""
    settings = {
        "eca.discover_by_time_range.return_value": [_make_ctx("1"), _make_ctx("2")],
        "collector.collect_batch.side_effect": [{"1": [_make_obs(Source.APPLOG)]}, KeyboardInterrupt()],
    }
    selection = WINDOW + '\n[collection]\nmode = "batch"\nbatch_max_contexts = 1\n'

    with pytest.raises(KeyboardInterrupt):
        _stubbed_pass(mocker, tmp_path, settings, selection)

    assert _pass_end(tmp_path / "records.jsonl") == {
        "status": "interrupted",
        "stage": "collect",
        "counts": {"discovered": 2, "started": 1, "attributed": 1, "succeeded": 1, "failed": 0, "conflicted": 0},
    }


def test_a_system_exit_after_incomplete_discovery_ends_the_pass_failed_with_its_class_and_the_command_with_its_code(
    cli_env, tmp_path, mocker
):
    settings = {"eca.discovery_incomplete": True, "collector.collect.side_effect": SystemExit(3)}

    with pytest.raises(SystemExit) as exited:
        _stubbed_pass(mocker, tmp_path, settings)

    assert (exited.value.code, _pass_end(tmp_path / "records.jsonl")) == (
        3,
        {
            "status": "failed",
            "stage": "collect",
            "reason": {"code": "exception", "details": {"error_type": "SystemExit"}},
            "counts": {"discovered": None, "started": 1, "attributed": 0, "succeeded": 0, "failed": 0, "conflicted": 0},
        },
    )


def test_sigterm_ends_the_process_during_a_pass_with_its_start_record_whole_and_no_end_record(tmp_path):
    reporting_on = {"NVAB_REPORTING_INSTALLATION_ID": "site-a", "NVAB_REPORTING_LOG_FILE": "records.jsonl"}

    # The stand-in sacct sends SIGTERM to the CLI that runs it, while discovery waits for it.
    result = _run_cli(tmp_path, "kill -TERM $PPID; sleep 5", reporting_on)

    assert result.returncode == -signal.SIGTERM, result.stderr
    assert (tmp_path / "records.jsonl").read_text().endswith("\n")
    assert [record["kind"] for record in _records(tmp_path / "records.jsonl")] == ["pass_started"]


@pytest.mark.parametrize(
    ("section", "break_reporting", "proof"),
    [
        pytest.param(REPORTING, lambda mocker: None, '"kind":"pass_started"', id="on"),
        pytest.param(UNWRITABLE, lambda mocker: None, FIRST_DROP + "FileNotFoundError", id="log-unwritable"),
        pytest.param(RECORDS, _break_reporting, FIRST_DROP + "RuntimeError", id="reporting-raises"),
    ],
)
@pytest.mark.parametrize(
    ("configs", "settings", "exit_code", "pass_stats"),
    [
        pytest.param(
            {"p": WINDOW},
            lambda: {"eca.discover_by_time_range.return_value": []},
            0,
            [ZERO_STATS],
            id="no-work-in-window",
        ),
        pytest.param(
            {"p": IDS},
            _mixed_outcomes,
            0,
            [dict(attempted=4, started=4, attributed=2, succeeded=1, failed=1, conflicted=1)],
            id="mixed-outcomes",
        ),
        pytest.param(
            {"p": WINDOW},
            lambda: {"eca.discover_by_time_range.side_effect": RuntimeError("sacct failed")},
            1,
            [ZERO_STATS],
            id="discovery-raises",
        ),
        pytest.param(
            {"p": WINDOW},
            lambda: {"eca.discovery_incomplete": True},
            1,
            [dict(attempted=1, started=1, attributed=1, succeeded=1, failed=0, conflicted=0)],
            id="discovery-incomplete",
        ),
        pytest.param(
            {"p": WINDOW},
            lambda: {"attribution.get_attribution.side_effect": RuntimeError("no verdict")},
            1,
            [dict(attempted=1, started=1, attributed=0, succeeded=0, failed=1, conflicted=0)],
            id="every-execution-fails",
        ),
    ],
)
@pytest.mark.usefixtures("reader")  # so the on column records metrics through the SDK in every test order
def test_selected_jobs_verdicts_outputs_counters_and_the_exit_code_are_the_same_with_reporting_on_or_off(
    cli_env, tmp_path, mocker, capsys, configs, settings, exit_code, pass_stats, section, break_reporting, proof
):
    off = _StubbedRun(mocker, tmp_path / "off", configs, "", settings())
    off_code = cli.main(off.argv)
    break_reporting(mocker)
    on = _StubbedRun(mocker, tmp_path / "on", configs, section, settings())

    assert (cli.main(on.argv), on.seen()) == (off_code, off.seen())
    assert [stats for stats, _ in off.seen()[1]] == pass_stats
    assert (off_code, proof in capsys.readouterr().err + "".join(cli_env.texts)) == (exit_code, True)


def test_the_logs_close_before_the_final_metrics_push(cli_env, mocker):
    push = mocker.patch.object(cli.telemetry, "enable_metrics_from_env").return_value
    close = mocker.spy(reporting.RecordLogs, "close")
    push.shutdown.side_effect = lambda: close.assert_called_once()

    assert cli.main([]) == 0

    push.shutdown.assert_called_once()


# Pass metrics. The session reader keeps the points of every test, so each test has its own installation.


@pytest.mark.parametrize(
    ("configs", "settings", "installation", "ended"),
    [
        pytest.param(
            {"p": WINDOW},
            lambda: {"eca.discover_by_time_range.return_value": []},
            "no-work",
            {"status": "no_work", "reason": "", "stage": ""},
            id="no-matching-jobs",
        ),
        pytest.param(
            {"p": WINDOW},
            lambda: {"eca.discover_by_time_range.side_effect": FileNotFoundError("sacct")},
            "no-sacct",
            {"status": "failed", "reason": "missing_file", "stage": "discover"},
            id="sacct-missing",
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
def test_each_way_a_pass_ends_is_counted_once_under_the_status_reason_and_stage_of_its_pass_record(
    cli_env, reader, tmp_path, mocker, configs, settings, installation, ended
):
    cli.main(_StubbedRun(mocker, tmp_path / "configs", configs, _reporting(installation), settings()).argv)

    assert [point.value for point in _points(reader, PASSES, installation=installation, config="p", **ended)] == [1]


def test_a_pass_sets_its_start_time_before_discovery_and_its_end_time_after_it(cli_env, reader, tmp_path):
    before = time.time()
    _slurm_pass(tmp_path, f"sleep {SACCT_SECONDS}", section=_reporting("times"))
    after = time.time()

    [started] = _points(reader, LAST_STARTED, installation="times")
    [finished] = _points(reader, LAST_FINISHED, installation="times")
    assert before <= started.value
    assert started.value + SACCT_SECONDS <= finished.value <= after  # the start is set before discovery, the end after


def test_pass_metrics_carry_only_bounded_labels_and_no_identifier_or_unlabelled_configuration_name(
    cli_env, reader, tmp_path, mocker
):
    section = _reporting("labels", 'path = "test"')
    cli.main(_StubbedRun(mocker, tmp_path / "configs", {"nightly run": WINDOW}, section, {}).argv)

    pass_labels = {"installation": "labels", "config": ""}  # the records of the pass have no config
    assert [point.attributes for name in PASS_UNITS for point in _points(reader, name, installation="labels")] == [
        {**pass_labels, "status": "succeeded", "reason": "", "stage": ""},
        pass_labels,
        {**pass_labels, "status": "succeeded"},
        pass_labels,
        pass_labels,
        pass_labels,
        {**pass_labels, "outcome": "attributed"},
        {**pass_labels, "outcome": "failed"},
        {**pass_labels, "outcome": "conflicted"},
        pass_labels,
    ]


def test_a_pass_whose_records_cannot_be_built_sets_no_pass_metric(cli_env, reader, tmp_path, mocker):
    _break_reporting(mocker)
    discovery_raises = {"eca.discover_by_time_range.side_effect": RuntimeError("sacct failed")}

    cli.main(_StubbedRun(mocker, tmp_path / "configs", {"p": WINDOW}, _reporting("unbuilt"), discovery_raises).argv)

    assert [point for name in PASS_UNITS for point in _points(reader, name, installation="unbuilt")] == []


def test_a_pass_whose_records_are_built_but_cannot_be_written_still_sets_its_pass_metrics(
    cli_env, reader, tmp_path, mocker
):
    section = _reporting("unwritten", UNWRITABLE_LOG)
    cli.main(_StubbedRun(mocker, tmp_path / "configs", {"p": WINDOW}, section, {}).argv)

    assert cli_env.warnings[-1] == "operational reporting dropped records: 2 (config: p)"
    assert [len(_points(reader, name, installation="unwritten")) for name in PASS_UNITS] == [1, 1, 1, 1, 1, 1, 3, 1]


def test_two_passes_with_different_statuses_keep_the_end_time_of_each_status_and_the_start_time_of_the_second(
    cli_env, reader, tmp_path, mocker
):
    section = _reporting("two-passes")
    cli.main(_StubbedRun(mocker, tmp_path / "first", {"p": WINDOW}, section, {}).argv)
    between = time.time()
    cli.main(_StubbedRun(mocker, tmp_path / "second", {"p": WINDOW}, section, {"eca.discovery_incomplete": True}).argv)

    [started] = _points(reader, LAST_STARTED, installation="two-passes")
    [succeeded] = _points(reader, LAST_FINISHED, installation="two-passes", status="succeeded")
    [failed] = _points(reader, LAST_FINISHED, installation="two-passes", status="failed")
    assert succeeded.value <= between <= started.value <= failed.value


def test_a_pass_sets_the_count_gauges_to_the_counts_of_its_record(cli_env, reader, tmp_path, mocker):
    cli.main(_StubbedRun(mocker, tmp_path / "configs", {"p": IDS}, _reporting("counts"), _mixed_outcomes()).argv)

    shown = {"discovered": 4, "started": 4, "attributed": 2, "succeeded": 1, "failed": 1, "conflicted": 1}
    assert _counts_shown(reader, "counts") == shown


def test_the_duration_gauge_of_a_pass_is_the_duration_ms_of_its_record_in_seconds(reader):
    record = {"status": "succeeded", "counts": dict.fromkeys(Count, 0), "duration_ms": 1500}

    PassMetrics(installation="duration", config="p").finished(record)

    assert [point.value for point in _points(reader, LAST_DURATION, installation="duration")] == [1.5]


def test_a_pass_with_incomplete_discovery_shows_its_own_counts_and_no_discovered_count_of_an_earlier_pass(
    cli_env, reader, tmp_path, mocker
):
    section = _reporting("incomplete-after")
    cli.main(_StubbedRun(mocker, tmp_path / "first", {"p": IDS}, section, _mixed_outcomes()).argv)
    cli.main(_StubbedRun(mocker, tmp_path / "second", {"p": WINDOW}, section, {"eca.discovery_incomplete": True}).argv)

    shown = {"started": 1, "attributed": 1, "succeeded": 1, "failed": 0, "conflicted": 0}  # not the totals of both
    assert _counts_shown(reader, "incomplete-after") == shown
