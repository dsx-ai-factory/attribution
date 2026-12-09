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
import time
import uuid
from collections.abc import Mapping
from functools import partial
from io import FileIO
from pathlib import Path
from unittest.mock import DEFAULT, MagicMock

import pytest
from loguru import logger

from attribution_blueprint import cli, reporting
from attribution_blueprint.connectors.attribution import AttributorConflictError
from attribution_blueprint.connectors.execution_contexts.slurm import SlurmExecutionContextAdapter
from attribution_blueprint.mca import build_config
from attribution_blueprint.operations import OperationalRecord
from attribution_blueprint.orchestrator import AttributionOrchestrator
from attribution_blueprint.reporting import RecordLog, RecordLogs
from attribution_blueprint.types import Source

from .test_operations_credentials import PASSWORD
from .test_operations_records import TOKEN
from .test_orchestrator import _make_attribution_mock, _make_ctx, _make_obs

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
IDS = '[eca.slurm]\nids = "2,1,3,4"\n'  # not sorted, so a hook that sorts them in place shows
REPORTING = '[reporting]\ninstallation_id = "site-a"'
RECORDS = f'{REPORTING}\nlog_file = "records.jsonl"'  # in the directory the CLI runs in
UNWRITABLE = f'{REPORTING}\nlog_file = "missing-dir/records.jsonl"'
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
    (configs / "a.toml").write_text(_reporting_section(tmp_path / "missing-dir" / "records.jsonl"))  # drops a record
    (configs / "b.toml").write_text(f"[reporting]\n{section}\n")

    with pytest.raises(SystemExit) as raised:
        cli.main(["--configs", str(configs)])

    error = capsys.readouterr().err
    assert raised.value.code == 2
    assert f"error: {problem}\n" in error
    assert TOKEN not in error
    assert cli_env.warnings[-1] == "operational reporting dropped records: 1 (config: a)"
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

    [record] = _records(tmp_path / log_file)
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

    daily, hourly = _records(log_file)
    assert lines_at_discovery == [1, 2]
    assert (daily["kind"], daily["installation_id"], daily["component"]) == ("pass_started", "site-a", "blueprint")
    assert (daily["path"], daily["seq"], daily["config"]) == ("test", 0, "daily")
    assert (hourly["seq"], hourly["config"], "path" in hourly) == (0, "hourly", False)
    assert re.fullmatch(r"[0-9a-f]{32}", daily["pass_id"])
    assert daily["pass_id"] != hourly["pass_id"]


def test_a_configuration_file_name_that_does_not_end_in_toml_is_kept_whole_as_config(cli_env, tmp_path):
    (tmp_path / "hourly.conf").write_text(_reporting_section(tmp_path / "records.jsonl"))

    assert cli.main(["--config", "hourly.conf"]) == 0

    [record] = _records(tmp_path / "records.jsonl")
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

    [line] = [line for line in capsys.readouterr().err.splitlines() if line.startswith('{"schema_version":')]
    record = json.loads(line)
    assert (record["kind"], "config" in record) == ("pass_started", False)
    assert TOKEN not in line
    assert cli_env.warnings == warnings
    assert not cli_env.mention(TOKEN)


@pytest.mark.parametrize("section", ["", "[reporting]\n"], ids=["no-section", "empty-section"])
def test_reporting_off_writes_no_record_and_logs_nothing_about_reporting(cli_env, tmp_path, mocker, capsys, section):
    (tmp_path / "nightly run.toml").write_text(section)  # not a label, which reporting would warn about
    orchestrator = mocker.spy(cli, "AttributionOrchestrator")

    assert cli.main(["--config", "nightly run.toml"]) == 0

    assert '"kind":' not in capsys.readouterr().err
    assert not cli_env.mention("operational")
    assert orchestrator.call_args.kwargs["observer"] is reporting.NO_REPORTING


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
        "operational reporting dropped records: 1 (config: none)",
    ]
    assert not cli_env.mention("reporting bug")


def test_the_drop_warnings_of_each_log_name_the_configs_of_its_passes_so_far_once_each_in_order(
    cli_env, tmp_path, mocker
):
    shared, missing = tmp_path / "shared", tmp_path / "missing"
    shared.mkdir()
    for name, log_dir in [("a", shared), ("b", missing), ("c", shared), (TOKEN, missing)]:
        (tmp_path / f"{name}.toml").write_text(_reporting_section(log_dir / "records.jsonl"))
    # each pass removes the shared log's directory after its record, so only the first record to that log is written
    discover = mocker.patch.object(SlurmExecutionContextAdapter, "discover", return_value=[])
    discover.side_effect = lambda: shutil.rmtree(shared, ignore_errors=True) or DEFAULT

    assert cli.main([f"--config={name}.toml" for name in ["a", "b", "c", TOKEN, "a"]]) == 0

    assert cli_env.warnings == [
        FIRST_DROP + "FileNotFoundError (No such file or directory) (config: b)",
        FIRST_DROP + "FileNotFoundError (No such file or directory) (config: a, c)",
        NO_CONFIG_WARNING,
        "operational reporting dropped records: 2 (config: a, c)",
        "operational reporting dropped records: 2 (config: b, none)",
    ]
    assert not cli_env.mention(TOKEN)


class _StubbedRun:
    """One CLI run of ``configs`` on the real orchestrator, with stub connectors.

    Each connector is a child of one mock, so ``mock_calls`` keeps every call to a connector in order. The
    configuration's ``reporting`` and the CLI's check for incomplete discovery stay real.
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


def _mixed_outcomes() -> dict[str, object]:
    """Four executions: delivered, without a verdict, with a verdict that no output accepted, and conflicted."""
    return {
        "eca.discover_by_ids.return_value": [_make_ctx("1"), _make_ctx("2"), _make_ctx("3"), _make_ctx("4")],
        "attribution.create_attributor.side_effect": ["attr-1", "attr-2", "attr-3", AttributorConflictError("4")],
        "attribution.get_attribution.side_effect": [{"verdict": {}}, RuntimeError("no verdict"), {"verdict": {}}],
        "output.write.side_effect": [None, RuntimeError("output down")],
    }


@pytest.mark.parametrize(
    ("section", "break_reporting", "proof"),
    [
        pytest.param(REPORTING, lambda mocker: None, '"kind":"pass_started"', id="on"),
        pytest.param(UNWRITABLE, lambda mocker: None, FIRST_DROP + "FileNotFoundError", id="log-unwritable"),
        pytest.param(RECORDS, _break_reporting, FIRST_DROP + "RuntimeError", id="reporting-raises"),
    ],
)
@pytest.mark.parametrize(
    ("configs", "settings", "exit_code"),
    [pytest.param({"p": IDS}, _mixed_outcomes, 0, id="mixed-outcomes")],
)
def test_selected_jobs_verdicts_outputs_counters_and_the_exit_code_are_the_same_with_reporting_on_or_off(
    cli_env, tmp_path, mocker, capsys, configs, settings, exit_code, section, break_reporting, proof
):
    off = _StubbedRun(mocker, tmp_path / "off", configs, "", settings())
    off_code = cli.main(off.argv)
    break_reporting(mocker)
    on = _StubbedRun(mocker, tmp_path / "on", configs, section, settings())

    assert (cli.main(on.argv), on.seen()) == (off_code, off.seen())
    assert (off_code, proof in capsys.readouterr().err + "".join(cli_env.texts)) == (exit_code, True)


def test_the_logs_close_before_the_final_metrics_push(cli_env, mocker):
    push = mocker.patch.object(cli.telemetry, "enable_metrics_from_env").return_value
    close = mocker.spy(reporting.RecordLogs, "close")
    push.shutdown.side_effect = lambda: close.assert_called_once()

    assert cli.main([]) == 0

    push.shutdown.assert_called_once()
