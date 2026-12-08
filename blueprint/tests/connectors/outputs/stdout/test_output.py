# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import json
import os
import subprocess
import sys
import threading
from collections.abc import Callable
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from attribution_blueprint.connectors.outputs.stdout import StdoutOutput

SERVICE_RESPONSES = json.loads((Path(__file__).parents[3] / "fixtures" / "service_responses.json").read_text())


def _make_context() -> dict:
    return {
        "id": "ctx-1",
        "nodes": ["node001", "node002"],
        "start_time": datetime(2026, 5, 1, 0, 0, 0, tzinfo=timezone.utc),
        "end_time": datetime(2026, 5, 1, 1, 0, 0, tzinfo=timezone.utc),
    }


def test_write_emits_one_json_line(capsys):
    out = StdoutOutput()
    out.write(_make_context(), {"verdict": "ok"})

    captured = capsys.readouterr().out
    lines = captured.splitlines()
    assert len(lines) == 1

    parsed = json.loads(lines[0])
    assert set(parsed.keys()) == {"context", "attribution"}
    assert parsed["context"]["id"] == "ctx-1"
    assert parsed["attribution"] == {"verdict": "ok"}


def test_two_writes_two_lines(capsys):
    out = StdoutOutput()
    out.write(_make_context(), {"verdict": "a"})
    out.write(_make_context(), {"verdict": "b"})

    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 2
    assert json.loads(lines[0])["attribution"] == {"verdict": "a"}
    assert json.loads(lines[1])["attribution"] == {"verdict": "b"}


def test_datetime_serializes(capsys):
    out = StdoutOutput()
    out.write(_make_context(), {"verdict": "ok"})

    captured = capsys.readouterr().out
    parsed = json.loads(captured.splitlines()[0])
    assert isinstance(parsed["context"]["start_time"], str)
    assert "2026-05-01" in parsed["context"]["start_time"]


def test_close_when_python_has_no_stdout_does_not_raise(monkeypatch):
    monkeypatch.setattr(sys, "stdout", None)

    assert StdoutOutput().close() is None


class _Service(BaseHTTPRequestHandler):
    """Answer the create, attribution and delete calls of one attribution with the recorded Service responses."""

    def do_POST(self) -> None:
        self.rfile.read(int(self.headers["Content-Length"]))
        self._reply(SERVICE_RESPONSES["create_response"])

    def do_GET(self) -> None:
        self._reply(SERVICE_RESPONSES["attribution_response"])

    def do_DELETE(self) -> None:
        self._reply({})

    def _reply(self, body: dict) -> None:
        data = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, format: str, *args: object) -> None:
        """Keep the stand-in's requests out of the test output."""


@pytest.fixture
def config(tmp_path):
    """Write a config for one static job, attributed by a local stand-in Service, with the default stdout output."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Service)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    path = tmp_path / "attribution.toml"
    path.write_text(
        f'[attribution]\nservice_url = "http://127.0.0.1:{server.server_port}"\n'
        '[eca]\ncomponent = "static"\n[eca.static]\nid = "job-1"\nnodes = ["node-001"]\n'
        'start_time = "2026-05-01T00:00:00Z"\nend_time = "2026-05-01T01:00:00Z"\n'
    )
    yield path
    server.shutdown()
    server.server_close()


def _run_cli(config: Path, *, stdout: int, stderr: int = subprocess.PIPE) -> subprocess.CompletedProcess[str]:
    """Run the CLI in a new process whose stdout is block-buffered, as Python buffers a pipe or a file."""
    outside = ("ATTRIBUTION_", "NVAB_", "LOGURU_", "PYTHONUNBUFFERED")
    env = {key: value for key, value in os.environ.items() if not key.startswith(outside)}
    env["PYTHONIOENCODING"] = "utf-8"  # the child writes in the encoding that this test decodes
    command = [sys.executable, "-m", "attribution_blueprint.cli", "--config", str(config)]
    return subprocess.run(command, stdout=stdout, stderr=stderr, env=env, encoding="utf-8", timeout=60, check=False)


def _closed_pipe() -> int:
    """Return the write end of a pipe whose reader has closed."""
    read, write = os.pipe()
    os.close(read)
    return write


def _run_cli_with_stdout(config: Path, open_stdout: Callable[[], int]) -> subprocess.CompletedProcess[str]:
    """Run the CLI with stdout on the file descriptor that `open_stdout` returns, then close that descriptor."""
    stdout = open_stdout()
    try:
        return _run_cli(config, stdout=stdout)
    finally:
        os.close(stdout)


def test_close_writes_the_buffered_lines_before_the_run_summary(config):
    result = _run_cli(config, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)

    assert result.returncode == 0
    assert result.stdout.index('{"context": {"id": "job-1"') < result.stdout.index("Attribution complete: 1/1")


@pytest.mark.parametrize(
    ("open_stdout", "warning"),
    [
        pytest.param(_closed_pipe, "StdoutOutput.close failed: [Errno 32] Broken pipe", id="closed-pipe"),
        pytest.param(
            lambda: os.open("/dev/full", os.O_WRONLY),
            "StdoutOutput.close failed: [Errno 28] No space left on device",
            id="full-device",
            marks=pytest.mark.skipif(not os.path.exists("/dev/full"), reason="this platform has no /dev/full"),
        ),
    ],
)
def test_failed_flush_at_close_is_logged(config, open_stdout, warning):
    result = _run_cli_with_stdout(config, open_stdout)

    assert warning in result.stderr


def test_close_leaves_stdout_open_so_python_exits_120_on_a_closed_pipe(config):
    result = _run_cli_with_stdout(config, _closed_pipe)

    # Python flushes stdout again at exit, and exits with status 120 when that flush fails.
    assert result.returncode == 120
