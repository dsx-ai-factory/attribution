# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for KubectlLogsConnector.

The connector shells to `kubectl logs <pod> ...` for each pod listed on the
ExecutionContext's `pod_names` field. Tests stub `subprocess.run` and inspect
the resulting argv plus the emitted Observations. Tests of output decoding run
a stand-in kubectl script instead, so kubectl's bytes pass through subprocess.run.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from unittest.mock import MagicMock

import pytest
from loguru import logger
from nvidia_attribution_client import IngestSummaryV2, ObservationResponseV2

from attribution_blueprint import mca_registry
from attribution_blueprint.connectors.logs.kubectl_logs import (
    KubectlLogsConnectionError,
    KubectlLogsConnector,
    KubectlLogsPermissionError,
    KubectlLogsRuntimeError,
    KubectlLogsTimeoutError,
)
from attribution_blueprint.exceptions import BlueprintComponentError, MCAError, PartialCollectionError
from attribution_blueprint.mca import build_config
from attribution_blueprint.orchestrator import AttributionOrchestrator
from attribution_blueprint.types import Source

from ....test_telemetry import points

_POD_0, _POD_1 = "train-abc-trainer-0-0", "train-abc-trainer-0-1"
# kubectl can print a warning before its error, whose text names the user; the reason and warning must not copy it.
_FORBIDDEN = subprocess.CalledProcessError(
    1,
    "kubectl",
    stderr="Warning: example API warning\n"
    'Error from server (Forbidden): pods "p" is forbidden: User "system:serviceaccount:ns:sa" cannot get '
    'resource "pods/log" in API group "" in the namespace "kueue-demo"',
)
_NOT_FOUND = subprocess.CalledProcessError(1, "kubectl", stderr='Error from server (NotFound): pods "p" not found')
_NOT_FOUND_KUBECTL_1_30 = subprocess.CalledProcessError(
    1, "kubectl", stderr='error: error from server (NotFound): pods "p" not found in namespace "kueue-demo"'
)
_NOT_LOGGED_IN = subprocess.CalledProcessError(
    1,
    "kubectl",
    stderr="E1207 12:00:00.000000   4242 memcache.go:265] couldn't get current server API group list: "
    "the server has asked for the client to provide credentials\n"
    "error: You must be logged in to the server (the server has asked for the client to provide credentials)",
)
_NO_PREVIOUS_CONTAINER = subprocess.CalledProcessError(
    1,
    "kubectl",
    stderr="Warning: example API warning\n"
    'Error from server (BadRequest): previous terminated container "trainer" in pod "p" not found\n',
)
_WAITING = subprocess.CalledProcessError(
    1,
    "kubectl",
    stderr='Error from server (BadRequest): container "trainer" in pod "p" is waiting to start: ContainerCreating',
)
_UNREACHABLE = subprocess.CalledProcessError(
    1,
    "kubectl",
    stderr="E1207 12:00:00.000000   4242 memcache.go:265] couldn't get current server API group list: "
    'Get "https://192.0.2.10:6443/api?timeout=32s": dial tcp 192.0.2.10:6443: i/o timeout\n'
    "Unable to connect to the server: dial tcp 192.0.2.10:6443: i/o timeout",
)
_TIMEOUT = subprocess.TimeoutExpired("kubectl", 5)
# The built-in exception that each class of a failed read derives from, beside BlueprintComponentError, so that a
# caller's `except PermissionError` and the like still catch it.
_BUILT_IN = {
    KubectlLogsPermissionError: PermissionError,
    KubectlLogsConnectionError: ConnectionError,
    KubectlLogsTimeoutError: TimeoutError,
    KubectlLogsRuntimeError: RuntimeError,
}


def _text(observation: dict) -> str:
    """Rejoin an APPLOG observation's per-line entries into the kubectl stdout."""
    return "\n".join(entry["body"] for entry in json.loads(observation["body"]))


def _ctx(**extra) -> dict:
    base = {
        "id": "uid-1",
        "job_id": "kueue-demo/jobset-train-abc",
        "namespace": "kueue-demo",
        "nodes": ["kueue-demo-worker"],
        "start_time": datetime(2026, 5, 1, 12, 0, 0, tzinfo=timezone.utc),
        "end_time": datetime(2026, 5, 1, 12, 30, 0, tzinfo=timezone.utc),
        "pod_names": ["train-abc-trainer-0-0", "train-abc-trainer-0-1"],
    }
    base.update(extra)
    return base


def _stub_logs(mocker, by_pod: dict[str, str], *, errors: dict[str, Exception] | None = None):
    """Make `subprocess.run` return per-pod stdout, or raise the pod's
    exception from `errors`, with kubectl's text encoded as UTF-8."""
    errors = errors or {}

    def _side_effect(cmd, **_kwargs):
        # `kubectl logs <pod> [flags...]` - first positional after "logs"
        # is the pod name.
        argv = list(cmd)
        try:
            pod = argv[argv.index("logs") + 1]
        except (ValueError, IndexError):  # pragma: no cover - defensive
            pod = ""
        error = errors.get(pod)
        if isinstance(error, subprocess.CalledProcessError):
            raise subprocess.CalledProcessError(error.returncode, error.cmd, stderr=error.stderr.encode())
        if error is not None:
            raise error
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout=by_pod.get(pod, "").encode(), stderr=b"")

    return mocker.patch("subprocess.run", side_effect=_side_effect)


def _stand_in_kubectl(tmp_path, commands: dict[str, str]) -> str:
    """Write a kubectl that runs, for each pod in `commands`, its shell command."""
    arms = "".join(f"{pod}) {command} ;;\n" for pod, command in commands.items())
    kubectl = tmp_path / "kubectl"
    kubectl.write_text(f"#!/bin/sh\ncase $2 in\n{arms}esac\n")
    kubectl.chmod(0o755)
    return str(kubectl)


def test_emits_one_observation_per_pod(mocker):
    """Happy path: both pods return non-empty stdout → two Observations,
    body matches kubectl stdout exactly, source/resources are set."""
    _stub_logs(
        mocker,
        {
            "train-abc-trainer-0-0": "rank=0\nstep=100\n",
            "train-abc-trainer-0-1": "rank=1\nCUDA error: device-side assert\nexit 42\n",
        },
    )
    conn = KubectlLogsConnector()
    obs = conn.collect(_ctx())

    assert len(obs) == 2
    bodies = {_text(o) for o in obs}
    assert "rank=0\nstep=100\n" in bodies
    assert any("CUDA error: device-side assert" in b for b in bodies)
    for o in obs:
        assert o["context"]["source"] == Source.APPLOG
        assert o["context"]["time_interval"] == {"start": None, "end": None}


def test_skips_empty_bodies(mocker):
    """A pod with no output (kubectl returns 0 but empty stdout) must not
    produce an Observation - submitting empty bodies to the attribution
    service is pure noise."""
    _stub_logs(
        mocker,
        {"train-abc-trainer-0-0": "", "train-abc-trainer-0-1": "rank=1\n"},
    )
    conn = KubectlLogsConnector()
    obs = conn.collect(_ctx())
    assert len(obs) == 1
    assert _text(obs[0]) == "rank=1\n"


@pytest.mark.parametrize(
    ("error", "kind", "reason"),
    [
        pytest.param(
            _FORBIDDEN,
            KubectlLogsPermissionError,
            "kubectl logs: permission denied (Forbidden) for 1 of 1 pods",
            id="forbidden",
        ),
        pytest.param(
            _NOT_LOGGED_IN,
            KubectlLogsPermissionError,
            "kubectl logs: permission denied (Unauthorized) for 1 of 1 pods",
            id="not-logged-in",
        ),
        pytest.param(
            subprocess.CalledProcessError(
                1,
                "kubectl",
                stderr="example-plugin: no cached token for user@example.com\n"
                "E1207 12:00:00.000000   4242 memcache.go:265] couldn't get current server API group list: "
                'Get "https://192.0.2.10:6443/api?timeout=32s": getting credentials: exec: executable example-plugin '
                "failed with exit code 1\n"
                "Unable to connect to the server: getting credentials: exec: executable example-plugin failed with "
                "exit code 1",
            ),
            KubectlLogsPermissionError,
            "kubectl logs: unable to get credentials for 1 of 1 pods",
            id="credential-plugin-failed",
        ),
        pytest.param(
            subprocess.CalledProcessError(
                1,
                "kubectl",
                stderr="E1207 12:00:00.000000   4242 memcache.go:265] couldn't get current server API group list: "
                'Get "https://192.0.2.10:6443/api?timeout=32s": dial tcp 192.0.2.10:6443: connect: connection refused\n'
                "The connection to the server 192.0.2.10:6443 was refused - did you specify the right host or port?",
            ),
            KubectlLogsConnectionError,
            "kubectl logs: connection to the server refused for 1 of 1 pods",
            id="connection-refused",
        ),
        pytest.param(
            _UNREACHABLE,
            KubectlLogsConnectionError,
            "kubectl logs: unable to connect to the server for 1 of 1 pods",
            id="unable-to-connect",
        ),
        pytest.param(
            subprocess.CalledProcessError(
                1,
                "kubectl",
                stderr="Error from server (ServiceUnavailable): the server is currently unable to handle the request",
            ),
            KubectlLogsConnectionError,
            "kubectl logs: exited 1 (ServiceUnavailable) for 1 of 1 pods",
            id="service-unavailable",
        ),
        pytest.param(
            subprocess.CalledProcessError(
                1, "kubectl", stderr="Error from server (TooManyRequests): the server has received too many requests"
            ),
            KubectlLogsConnectionError,
            "kubectl logs: exited 1 (TooManyRequests) for 1 of 1 pods",
            id="too-many-requests",
        ),
        pytest.param(
            _NOT_FOUND, KubectlLogsRuntimeError, "kubectl logs: exited 1 (NotFound) for 1 of 1 pods", id="deleted-pod"
        ),
        pytest.param(
            _NOT_FOUND_KUBECTL_1_30,
            KubectlLogsRuntimeError,
            "kubectl logs: exited 1 (NotFound) for 1 of 1 pods",
            id="deleted-pod-kubectl-1.30",
        ),
        pytest.param(
            _WAITING,
            KubectlLogsRuntimeError,
            "kubectl logs: exited 1 (BadRequest) for 1 of 1 pods",
            id="container-waiting",
        ),
        pytest.param(
            subprocess.CalledProcessError(1, "kubectl", stderr=f"Error from server ({'A' * 33}): x"),
            KubectlLogsRuntimeError,
            "kubectl logs: exited 1 for 1 of 1 pods",
            id="reason-over-32-letters",
        ),
        pytest.param(
            subprocess.CalledProcessError(1, "kubectl", stderr="Error from server (dial tcp 192.0.2.10:6443): x"),
            KubectlLogsRuntimeError,
            "kubectl logs: exited 1 for 1 of 1 pods",
            id="reason-not-letters",
        ),
        pytest.param(
            subprocess.CalledProcessError(
                1,
                "kubectl",
                stderr="I1207 12:00:00.000000   4242 retry.go:1] last answers: Error from server (Forbidden); "
                "error: You must be logged in to the server (x); "
                "Unable to connect to the server: getting credentials: x; "
                "The connection to the server x was refused; "
                'Error from server (BadRequest): previous terminated container "c" in pod "p" not found',
            ),
            KubectlLogsRuntimeError,
            "kubectl logs: exited 1 for 1 of 1 pods",
            id="kubectl-texts-not-at-line-start",
        ),
        pytest.param(
            subprocess.CalledProcessError(2, "kubectl", stderr=""),
            KubectlLogsRuntimeError,
            "kubectl logs: exited 2 for 1 of 1 pods",
            id="exit-code-not-1",
        ),
        pytest.param(
            _TIMEOUT, KubectlLogsTimeoutError, "kubectl logs: timed out after 5s for 1 of 1 pods", id="timeout"
        ),
    ],
)
def test_a_failed_read_of_the_only_pod_raises_the_error_type_of_its_cause(mocker, error, kind, reason):
    """The reason names the cause without kubectl's error text."""
    _stub_logs(mocker, {}, errors={_POD_0: error})

    with pytest.raises(_BUILT_IN[kind]) as excinfo:
        KubectlLogsConnector(timeout_seconds=5).collect(_ctx(pod_names=[_POD_0]))

    assert type(excinfo.value) is kind
    assert isinstance(excinfo.value, BlueprintComponentError)
    assert str(excinfo.value) == reason


@pytest.mark.parametrize(
    ("error", "warning"),
    [
        pytest.param(
            _FORBIDDEN,
            "kubectl_logs: `kubectl logs train-abc-trainer-0-0 -n kueue-demo` permission denied (Forbidden)",
            id="forbidden-names-the-user",
        ),
        pytest.param(
            _UNREACHABLE,
            "kubectl_logs: `kubectl logs train-abc-trainer-0-0 -n kueue-demo` unable to connect to the server",
            id="unreachable-names-the-server",
        ),
    ],
)
def test_a_failed_pod_read_warns_with_its_cause_only(mocker, error, warning):
    """kubectl's error text can name the user or the server, so the warning keeps only the cause."""
    _stub_logs(mocker, {_POD_1: "rank=1\n"}, errors={_POD_0: error})
    logged: list[str] = []
    sink = logger.add(
        lambda message: logged.append(message.record["message"]), level="WARNING", filter=None, enqueue=False
    )
    try:
        with pytest.raises(PartialCollectionError):
            KubectlLogsConnector().collect(_ctx())
    finally:
        logger.remove(sink)

    assert logged == [warning]


def test_a_pod_with_no_previous_container_is_read_with_no_logs(mocker):
    """With `previous`, kubectl fails for a container that never restarted; that pod is no evidence, not a failure."""
    _stub_logs(mocker, {_POD_1: "rank=1\n"}, errors={_POD_0: _NO_PREVIOUS_CONTAINER})

    obs = KubectlLogsConnector(previous=True).collect(_ctx())

    assert [_text(o) for o in obs] == ["rank=1\n"]


def test_a_pod_with_no_previous_container_logs_info_not_a_warning(mocker):
    """With `previous`, a container that never restarted is expected, so it is logged at info level, not warned."""
    _stub_logs(mocker, {_POD_1: "rank=1\n"}, errors={_POD_0: _NO_PREVIOUS_CONTAINER})
    logged: list[tuple[str, str]] = []
    sink = logger.add(
        lambda message: logged.append((message.record["level"].name, message.record["message"])),
        level="INFO",
        filter=None,
        enqueue=False,
    )
    try:
        KubectlLogsConnector(previous=True).collect(_ctx())
    finally:
        logger.remove(sink)

    assert logged == [
        ("INFO", "kubectl_logs: `kubectl logs train-abc-trainer-0-0 -n kueue-demo` found no previous container")
    ]


def test_an_empty_read_beside_a_failed_one_reports_partial_without_observations(mocker):
    """An empty log is a successful read, so one failed pod makes the collection partial, not failed."""
    _stub_logs(mocker, {_POD_1: ""}, errors={_POD_0: _NOT_FOUND})

    with pytest.raises(PartialCollectionError) as excinfo:
        KubectlLogsConnector().collect(_ctx())

    assert excinfo.value.observations == []


@pytest.mark.parametrize(
    ("errors", "kind", "reason"),
    [
        pytest.param(
            {_POD_0: _FORBIDDEN, _POD_1: _NOT_LOGGED_IN},
            KubectlLogsPermissionError,
            "kubectl logs: permission denied (Forbidden) for 1 of 2 pods; permission denied (Unauthorized) for 1 of 2 "
            "pods",
            id="causes-of-one-type",
        ),
        pytest.param(
            {_POD_0: _FORBIDDEN, _POD_1: _TIMEOUT},
            KubectlLogsRuntimeError,
            "kubectl logs: permission denied (Forbidden) for 1 of 2 pods; timed out after 5s for 1 of 2 pods",
            id="causes-of-different-types",
        ),
    ],
)
def test_every_pod_read_failing_raises_the_type_the_pods_share_else_runtime_error(mocker, errors, kind, reason):
    """The error counts each cause and is not chained to one pod's error."""
    _stub_logs(mocker, {}, errors=errors)

    with pytest.raises(_BUILT_IN[kind]) as excinfo:
        KubectlLogsConnector(timeout_seconds=5).collect(_ctx())

    assert type(excinfo.value) is kind
    assert isinstance(excinfo.value, BlueprintComponentError)
    assert (str(excinfo.value), excinfo.value.__cause__) == (reason, None)


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(FileNotFoundError(2, "No such file or directory", "kubectl"), id="missing"),
        pytest.param(PermissionError(13, "Permission denied", "kubectl"), id="not-executable"),
    ],
)
def test_a_kubectl_program_that_cannot_start_raises_its_error_at_the_first_pod(mocker, error):
    """Starting kubectl is not a pod read, so its error ends the collection at the first pod."""
    run = _stub_logs(mocker, {}, errors={_POD_0: error, _POD_1: error})

    with pytest.raises(type(error)) as excinfo:
        KubectlLogsConnector().collect(_ctx())

    assert (excinfo.value, run.call_count) == (error, 1)


@pytest.mark.parametrize(
    ("errors", "report"),
    [
        pytest.param(
            {_POD_0: _FORBIDDEN},
            ("partial", "kubectl logs: permission denied (Forbidden) for 1 of 2 pods", 1, "partial"),
            id="one-pod-forbidden",
        ),
        pytest.param(
            {_POD_0: _FORBIDDEN, _POD_1: _FORBIDDEN},
            ("error", "kubectl logs: permission denied (Forbidden) for 2 of 2 pods", 0, "none"),
            id="every-pod-forbidden",
        ),
        pytest.param(
            {_POD_0: _NO_PREVIOUS_CONTAINER, _POD_1: _NO_PREVIOUS_CONTAINER},
            ("ok", "", 0, "none"),
            id="every-pod-without-previous-container",
        ),
    ],
)
def test_pod_read_outcomes_reach_the_connector_report_and_evidence_status(mocker, errors, report):
    _stub_logs(mocker, {_POD_1: "rank=1\n"}, errors=errors)
    attribution = MagicMock()
    attribution.create_attributor.return_value = "attributor-1"
    attribution.ingest_observation.return_value = ObservationResponseV2(
        observation_id=1, ingest=IngestSummaryV2(accepted=1, dropped={}), model_type="ObservationResponseV2"
    )
    attribution.get_attribution.return_value = {"verdict": {}}
    eca = MagicMock()
    eca.discover_by_ids.return_value = [_ctx()]
    orchestrator = AttributionOrchestrator(
        execution_context_adapters=[eca],
        log_connectors=[KubectlLogsConnector(previous=True)],
        metrics_connectors=[],
        attribution=attribution,
        outputs=[],
    )

    [result] = orchestrator.analyze(ids=["uid-1"])

    [connector_report] = result["connector_reports"]
    assert (
        connector_report["status"],
        connector_report["reason"],
        connector_report["observation_count"],
        result["evidence_status"],
    ) == report


def test_bytes_that_are_not_valid_utf8_become_replacement_characters(tmp_path):
    """Output with them counts as read, and a failed command whose error text has them counts with its cause."""
    kubectl = _stand_in_kubectl(
        tmp_path,
        {
            _POD_0: r"printf 'rank=0 \377 loss=nan\n'",
            _POD_1: r"""printf 'Error from server (NotFound): pods "\377" not found\n' >&2; exit 1""",
        },
    )

    with pytest.raises(PartialCollectionError) as excinfo:
        KubectlLogsConnector(kubectl_path=kubectl).collect(_ctx())

    assert str(excinfo.value) == "kubectl logs: exited 1 (NotFound) for 1 of 2 pods"
    assert [_text(o) for o in excinfo.value.observations] == ["rank=0 \ufffd loss=nan\n"]


def test_crlf_and_cr_end_a_line_as_in_text_mode(tmp_path):
    kubectl = _stand_in_kubectl(tmp_path, {_POD_0: r"printf 'step 1\rstep 2\r\nloss=nan\n'"})

    [observation] = KubectlLogsConnector(kubectl_path=kubectl).collect(_ctx(pod_names=[_POD_0]))

    assert _text(observation) == "step 1\nstep 2\nloss=nan\n"


def test_the_cap_and_the_response_size_count_the_bytes_that_kubectl_writes(tmp_path, reader):
    """kubectl writes 4 bytes that decode to three U+FFFD and a newline, 10 bytes in UTF-8, within a 4-byte cap."""
    kubectl = _stand_in_kubectl(tmp_path, {_POD_0: r"printf '\377\377\377\n'"})

    def size():
        return sum(point.value for point in points(reader, "kubectl_logs", "response.size"))

    before = size()
    observations = KubectlLogsConnector(kubectl_path=kubectl, max_bytes_per_pod=4).collect(_ctx(pod_names=[_POD_0]))

    assert ([_text(o) for o in observations], size() - before) == (["\ufffd\ufffd\ufffd\n"], 4)


def test_output_is_decoded_as_utf8_where_the_default_text_encoding_is_ascii(tmp_path):
    """A new process under the C locale with UTF-8 mode off, where Python's default text encoding is ASCII."""
    kubectl = _stand_in_kubectl(tmp_path, {_POD_0: r"printf '\342\226\210\n'"})
    script = (
        "import codecs, locale, sys\nfrom datetime import datetime, timezone\n"
        "from attribution_blueprint.connectors.logs.kubectl_logs import KubectlLogsConnector\n"
        "now = datetime.now(timezone.utc)\n"
        f"context = {{'namespace': 'ns', 'pod_names': [{_POD_0!r}], 'start_time': now, 'end_time': now}}\n"
        "[observation] = KubectlLogsConnector(kubectl_path=sys.argv[1]).collect(context)\n"
        "print(codecs.lookup(locale.getpreferredencoding(False)).name)\nprint(observation['body'])\n"
    )
    env = {**os.environ, "LC_ALL": "C", "PYTHONUTF8": "0", "PYTHONCOERCECLOCALE": "0"}

    result = subprocess.run(
        [sys.executable, "-c", script, kubectl], env=env, capture_output=True, text=True, timeout=60
    )

    assert result.stdout == 'ascii\n[{"body": "\\u2588"}, {"body": ""}]\n', result.stderr


def test_returns_empty_when_pod_names_absent(mocker):
    """If the ECA didn't populate `pod_names` (e.g. all pods gc'd before
    discovery), the connector returns [] without issuing any kubectl call."""
    run_mock = _stub_logs(mocker, {})
    conn = KubectlLogsConnector()
    ctx = _ctx()
    ctx.pop("pod_names")
    obs = conn.collect(ctx)
    assert obs == []
    assert run_mock.call_count == 0


def test_argv_uses_all_containers_and_timestamps_by_default(mocker):
    """Distributed-training pods routinely have a sidecar (init container,
    logging agent, etc.); collecting only the primary container hides
    crash output written to other containers. Default to
    `--all-containers=true` and `--timestamps=true` so the body fed to
    the attribution service has the per-line timestamp prefix rules can
    match on."""
    run_mock = _stub_logs(mocker, {"train-abc-trainer-0-0": "x"})
    KubectlLogsConnector().collect(_ctx(pod_names=["train-abc-trainer-0-0"]))
    argv = run_mock.call_args_list[0].args[0]
    assert "--all-containers=true" in argv
    assert "--timestamps=true" in argv
    assert "-n" in argv and "kueue-demo" in argv


def test_argv_uses_container_filter_when_configured(mocker):
    """When `container` is set, the connector requests only that container's
    logs and drops `--all-containers=true`."""
    run_mock = _stub_logs(mocker, {"train-abc-trainer-0-0": "x"})
    KubectlLogsConnector(container="trainer").collect(_ctx(pod_names=["train-abc-trainer-0-0"]))
    argv = run_mock.call_args_list[0].args[0]
    assert "-c" in argv and "trainer" in argv
    assert "--all-containers=true" not in argv


def test_argv_adds_previous_when_configured(mocker):
    """`previous=True` requests the previous container instance's logs
    (e.g. the one that crashed before a restart). Off by default - most
    Workload failures are terminal and `--previous` would return nothing."""
    run_mock = _stub_logs(mocker, {"train-abc-trainer-0-0": "x"})
    KubectlLogsConnector(previous=True).collect(_ctx(pod_names=["train-abc-trainer-0-0"]))
    argv = run_mock.call_args_list[0].args[0]
    assert "--previous" in argv


def test_argv_passes_kubeconfig_and_context(mocker):
    run_mock = _stub_logs(mocker, {"train-abc-trainer-0-0": "x"})
    conn = KubectlLogsConnector(
        kubectl_path="/usr/local/bin/kubectl",
        kubeconfig="/tmp/kc",
        context="kind-kueue-demo",
    )
    conn.collect(_ctx(pod_names=["train-abc-trainer-0-0"]))
    argv = run_mock.call_args_list[0].args[0]
    assert argv[0] == "/usr/local/bin/kubectl"
    assert "--kubeconfig" in argv and "/tmp/kc" in argv
    assert "--context" in argv and "kind-kueue-demo" in argv


def test_truncates_large_bodies_to_last_n_bytes_and_reports_partial(mocker):
    """Multi-GB training logs would OOM the blueprint and dwarf any
    actually-useful symptom signal in the upload to the attribution
    service. Cap the per-pod body length, keeping the TAIL (where crash
    symptoms typically land) - matches `local_file`'s discipline. The
    dropped head makes the collection partial."""
    big = "noise\n" * 10000 + "CUDA error: device-side assert\nexit 42\n"
    _stub_logs(mocker, {"train-abc-trainer-0-0": big})
    conn = KubectlLogsConnector(max_bytes_per_pod=64)
    with pytest.raises(PartialCollectionError) as excinfo:
        conn.collect(_ctx(pod_names=["train-abc-trainer-0-0"]))
    assert str(excinfo.value) == "kubectl logs: kept the last 64 bytes (max_bytes_per_pod) for 1 of 1 pods"
    obs = excinfo.value.observations
    assert len(obs) == 1
    body = _text(obs[0])
    assert len(body.encode("utf-8")) <= 64
    # The cap keeps the tail, so the crash line survives.
    assert "exit 42" in body
    assert "CUDA error" in body
    # 60000-byte noise prefix is fully discarded; only a tail of "noise"
    # lines that still fit under the cap (alongside the crash output)
    # survives. The byte-length assertion above is the load-bearing check.


@pytest.mark.parametrize(
    ("cap", "log", "kept"),
    [
        pytest.param(1, b"rank=1", ["1"], id="last-byte"),
        # The 3-byte cap cuts the 4-byte character after its first byte, the 1-byte cap after its third.
        pytest.param(3, "rank=\U0001f600".encode(), [], id="cut-character-adds-no-observation"),
        pytest.param(1, "rank=\U0001f600".encode(), [], id="character-cut-after-its-third-byte"),
        # The kept bytes continue no character, or one that is not valid UTF-8.
        pytest.param(1, b"A\x80", ["\ufffd"], id="byte-after-ascii-is-replaced"),
        pytest.param(3, b"\xe2\x82AB", ["\ufffdAB"], id="byte-of-incomplete-sequence-is-replaced"),
    ],
)
def test_a_configured_cap_keeps_the_last_bytes_without_the_rest_of_a_cut_character(mocker, cap, log, kept):
    mocker.patch("subprocess.run", return_value=subprocess.CompletedProcess(args=[], returncode=0, stdout=log))
    conn = mca_registry.get_component("log", "kubectl_logs").build(
        {"max_bytes_per_pod": cap}, ctx={"framework": "log", "source": Source.APPLOG}
    )
    with pytest.raises(PartialCollectionError) as excinfo:
        conn.collect(_ctx(pod_names=["train-abc-trainer-0-0"]))
    assert [_text(o) for o in excinfo.value.observations] == kept


@pytest.mark.parametrize(
    ("cap", "error"),
    [
        pytest.param(0, ValueError, id="zero"),
        pytest.param(-1, ValueError, id="negative"),
        pytest.param("0.5", ValueError, id="fraction-rounding-to-zero"),
        pytest.param(True, TypeError, id="boolean"),
    ],
)
def test_the_connector_rejects_a_cap_that_is_not_a_positive_size(cap, error):
    with pytest.raises(error, match="size must be"):
        KubectlLogsConnector(max_bytes_per_pod=cap)


def test_an_explicit_none_cap_in_python_settings_is_a_configuration_error():
    settings = {"log": {"applog": {"component": "kubectl_logs", "kubectl_logs": {"max_bytes_per_pod": None}}}}
    with pytest.raises(MCAError) as exc:
        build_config(settings)
    assert str(exc.value) == (
        "log.applog.kubectl_logs.max_bytes_per_pod must be a positive byte count or size string such as 16MB, got None"
    )


@pytest.mark.parametrize("cap", [pytest.param(64, id="at-the-cap"), pytest.param(None, id="cap-disabled")])
def test_output_not_over_the_cap_does_not_report_partial(mocker, cap):
    _stub_logs(mocker, {"train-abc-trainer-0-0": "x" * 64})

    obs = KubectlLogsConnector(max_bytes_per_pod=cap).collect(_ctx(pod_names=["train-abc-trainer-0-0"]))

    assert len(obs) == 1


def test_multi_byte_output_over_the_cap_in_bytes_reports_partial(mocker):
    """The cap counts UTF-8 bytes: "█" is 3 bytes, so 23 characters are 67 bytes."""
    _stub_logs(mocker, {"train-abc-trainer-0-0": "█" * 22 + "\n"})

    with pytest.raises(PartialCollectionError) as excinfo:
        KubectlLogsConnector(max_bytes_per_pod=64).collect(_ctx(pod_names=["train-abc-trainer-0-0"]))

    assert str(excinfo.value) == "kubectl logs: kept the last 64 bytes (max_bytes_per_pod) for 1 of 1 pods"
    assert [_text(o) for o in excinfo.value.observations] == ["█" * 21 + "\n"]


def test_since_time_bounds_to_context_start(mocker):
    """`--since-time=<rfc3339>` keeps the upload small by skipping log
    lines from before the workload's evidence window. Default behavior
    uses context.start_time; the connector serializes it without
    sub-second precision (kubectl rejects fractional seconds)."""
    run_mock = _stub_logs(mocker, {"train-abc-trainer-0-0": "x"})
    KubectlLogsConnector(since_context_start=True).collect(_ctx(pod_names=["train-abc-trainer-0-0"]))
    argv = run_mock.call_args_list[0].args[0]
    assert "--since-time=2026-05-01T12:00:00Z" in argv


def test_source_can_be_overridden_to_syslog(mocker):
    """`source` defaults to APPLOG (container stdout = application log).
    A user pointing the connector at a node-agent's stdout (e.g. a
    DaemonSet that tails kernel ring buffer) can switch the source to
    SYSLOG so the right service-side rules fire."""
    _stub_logs(mocker, {"train-abc-trainer-0-0": "2026-05-01T12:00:03Z kernel: oops\nundated line\n"})
    conn = KubectlLogsConnector(source=Source.SYSLOG)
    obs = conn.collect(_ctx(pod_names=["train-abc-trainer-0-0"]))
    assert obs[0]["context"]["source"] == Source.SYSLOG
    assert obs[0]["context"]["time_interval"]["start"] == datetime(2026, 5, 1, 12, 0, 0, tzinfo=timezone.utc)
    assert json.loads(obs[0]["body"]) == [{"body": "2026-05-01T12:00:03Z kernel: oops", "ts": 1777636803000000000}]


@pytest.mark.parametrize("source", [Source.APPLOG, Source.SYSLOG])
def test_pod_nodes_stamps_node_only_on_mapped_pods(mocker, source):
    """`pod_nodes` declares the node on every entry of a scheduled pod; a pod
    absent from the mapping emits entries without resources."""
    line = "2026-05-01T12:00:03Z rank=0 step=100\n"
    _stub_logs(mocker, {"train-abc-trainer-0-0": line, "train-abc-trainer-0-1": line})
    conn = KubectlLogsConnector(source=source)
    obs = conn.collect(_ctx(pod_nodes={"train-abc-trainer-0-0": "node005"}))

    # Observations come back in `pod_names` order.
    mapped, unmapped = (json.loads(o["body"]) for o in obs)
    assert mapped and all(e["resources"] == [{"kind": "node", "hostname": "node005"}] for e in mapped)
    assert unmapped and all("resources" not in e for e in unmapped)


def test_rejects_naive_datetimes():
    """`assert_aware` discipline - naive start/end would break the
    `--since-time` rendering and the service rejects naive observations
    anyway."""
    conn = KubectlLogsConnector()
    ctx = _ctx()
    ctx["start_time"] = datetime(2026, 5, 1, 12, 0, 0)  # naive
    with pytest.raises(ValueError):
        conn.collect(ctx)


def test_namespace_absent_returns_empty(mocker):
    """`kubectl logs <pod>` without `-n <ns>` would target the default
    namespace and almost certainly fetch the wrong logs. If the ECA
    didn't stamp a namespace, refuse to issue any kubectl call rather
    than producing misleading evidence."""
    run_mock = _stub_logs(mocker, {})
    conn = KubectlLogsConnector()
    ctx = _ctx()
    ctx["namespace"] = ""
    obs = conn.collect(ctx)
    assert obs == []
    assert run_mock.call_count == 0


def test_mca_registration(mocker):
    """The MCA registry must wire `log.kubectl_logs` to the build function
    so configs can select this connector via TOML / CLI / env."""
    from attribution_blueprint import mca_registry

    spec = mca_registry.get_component("log", "kubectl_logs")
    assert spec.framework == "log"
    assert spec.name == "kubectl_logs"
    # Schema must expose the configurable knobs so the help-discovery and
    # env-var passthrough machinery can route values to the builder.
    assert {"kubectl_path", "container", "previous", "since_context_start"}.issubset(spec.schema)
