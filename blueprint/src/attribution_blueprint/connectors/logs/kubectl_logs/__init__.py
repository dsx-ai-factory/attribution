# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Read application logs (pod stdout) from a Kubernetes cluster by shelling
to ``kubectl logs``.

Pairs with the kueue ExecutionContextAdapter: that adapter stamps a list of
pod names onto each context (`pod_names`), and this connector turns each
pod into one APPLOG Observation. The connector deliberately does NOT
re-derive the per-owner pod selector — the ECA already knows whether a
Workload is owned by a batch/v1 Job or a JobSet and chose the right label;
re-doing that resolution here would duplicate logic and add round-trips.

Kueue's own pod stdout retention is bounded by the container runtime
(typically ``/var/log/containers/*.log`` rotated to a few hundred MiB) and
by whether the pod itself still exists — once Kueue preemption, JobSet
retention, or admin ``kubectl delete pod`` removes the pod object,
``kubectl logs`` returns ``NotFound``. The connector counts that pod as a
failed read, like a pod whose ``kubectl logs`` fails or times out; the same
pod-GC limitation documented for the kueue ECA's node attribution applies here.

A pod name can be used again once its pod is deleted, and ``kubectl logs``
takes only the name. When the context's ``pod_placements`` give the UID of a
pod, the connector first checks that the live pod has that UID.
"""

from __future__ import annotations

import re
import subprocess
from collections import Counter, defaultdict
from collections.abc import Callable, Sequence, Set
from datetime import timezone

from loguru import logger

from attribution_blueprint.connectors.logs import entries_from_text, log_observation
from attribution_blueprint.connectors.logs.syslog import syslog_entries_from_text
from attribution_blueprint.exceptions import BlueprintComponentError, MCAError, PartialCollectionError
from attribution_blueprint.telemetry import track
from attribution_blueprint.types import (
    ExecutionContext,
    Observation,
    Source,
    TimeseriesEntry,
    assert_aware,
)

# Splits one pod's full `kubectl logs` stdout into entries. `node` is declared on
# each entry.
_ENTRIES_FOR_SOURCE: dict[Source, Callable[[str, ExecutionContext, str | None], list[TimeseriesEntry]]] = {
    Source.APPLOG: lambda text, context, node: entries_from_text(text, node),
    Source.SYSLOG: syslog_entries_from_text,
}

DEFAULT_MAX_BYTES_PER_POD = 16 * 1024 * 1024  # 16 MiB — caps a single pod
DEFAULT_TIMEOUT_SECONDS = 60

# kubectl prints an API error as "Error from server (<Reason>): <message>", and an Unauthorized one
# as "error: You must be logged in to the server (<message>)". Since kubectl 1.30, `kubectl logs`
# prints a pod it cannot find as "error: error from server (NotFound): <message> in namespace ...".
# When it cannot connect to the server, it prints "The connection to the server <host> was refused -
# ..." or "Unable to connect to the server: <error>", with "getting credentials: <error>" as the error
# when its credential plugin fails. Only the reason is kept, because the message can name the user, and
# the other texts, like the plugin's own stderr before them, can name the server or the user.
_SERVER_REASON_RE = re.compile(r"^(?:error: error|Error) from server \(([A-Za-z]{1,32})\)", re.MULTILINE)
_NOT_LOGGED_IN_RE = re.compile(r"^error: You must be logged in to the server \(", re.MULTILINE)
_NO_CREDENTIALS_RE = re.compile(r"^Unable to connect to the server: getting credentials: ", re.MULTILINE)
_REFUSED_RE = re.compile(r"^The connection to the server \S+ was refused", re.MULTILINE)
_CANNOT_CONNECT_RE = re.compile(r"^Unable to connect to the server: ", re.MULTILINE)
_FORBIDDEN = "Forbidden"
# The reasons for HTTP 503 and 429: the API server cannot serve the request now.
_UNAVAILABLE_REASONS = frozenset({"ServiceUnavailable", "TooManyRequests"})
# The kubelet's answer to `--previous` for a container that has not restarted.
_NO_PREVIOUS_CONTAINER_RE = re.compile(
    r'^Error from server \(BadRequest\): previous terminated container "[^"\n]*" in pod "[^"\n]*" not found$',
    re.MULTILINE,
)

_SIZE_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([a-zA-Z]*)\s*$")
_SIZE_SUFFIXES: dict[str, int] = {
    "": 1,
    "b": 1,
    "k": 1024,
    "kb": 1024,
    "m": 1024**2,
    "mb": 1024**2,
    "g": 1024**3,
    "gb": 1024**3,
}


class KubectlLogsPermissionError(BlueprintComponentError, PermissionError):
    """The API server forbade a read, kubectl was not logged in to it, or kubectl's credential plugin failed."""


class KubectlLogsConnectionError(BlueprintComponentError, ConnectionError):
    """kubectl could not connect to the API server, or the server answered ServiceUnavailable or TooManyRequests."""


class KubectlLogsTimeoutError(BlueprintComponentError, TimeoutError):
    """A `kubectl logs` command ran past `timeout_seconds`."""


class KubectlLogsRuntimeError(BlueprintComponentError, RuntimeError):
    """A `kubectl logs` command failed for another cause, or the pods failed with causes of different types."""


# What `_read_pod_logs` raises for a pod it could not read. An error starting kubectl (FileNotFoundError
# for a missing program, PermissionError for one that cannot be run) is none of them, so it stops the collection.
_READ_ERRORS = (
    KubectlLogsPermissionError,
    KubectlLogsConnectionError,
    KubectlLogsTimeoutError,
    KubectlLogsRuntimeError,
)


def _parse_size(value: int | str) -> int:
    if isinstance(value, int) and not isinstance(value, bool):
        size = value
    elif isinstance(value, str):
        m = _SIZE_RE.match(value)
        if not m:
            raise ValueError(f"unparseable size: {value!r}")
        number, suffix = m.group(1), m.group(2).lower()
        if suffix not in _SIZE_SUFFIXES:
            raise ValueError(f"unknown size suffix {suffix!r} in {value!r}")
        size = int(float(number) * _SIZE_SUFFIXES[suffix])
    else:
        raise TypeError(f"size must be int or str, got {type(value).__name__}")
    # `_tail_bytes` would keep the whole body for 0 (`raw[-0:]`) and cut its head for a negative cap.
    if size <= 0:
        raise ValueError(f"size must be positive, got {value!r}")
    return size


def _exit_error(
    error: subprocess.CalledProcessError,
) -> KubectlLogsPermissionError | KubectlLogsConnectionError | KubectlLogsRuntimeError:
    """Return the error for a failed `kubectl logs`, typed by its cause, keeping at most the Kubernetes reason."""
    stderr = error.stderr or ""
    if _NOT_LOGGED_IN_RE.search(stderr):
        return KubectlLogsPermissionError("permission denied (Unauthorized)")
    if _NO_CREDENTIALS_RE.search(stderr):
        return KubectlLogsPermissionError("unable to get credentials")
    if _REFUSED_RE.search(stderr):
        return KubectlLogsConnectionError("connection to the server refused")
    if _CANNOT_CONNECT_RE.search(stderr):
        return KubectlLogsConnectionError("unable to connect to the server")
    match = _SERVER_REASON_RE.search(stderr)
    if match is None:
        return KubectlLogsRuntimeError(f"exited {error.returncode}")
    if match[1] == _FORBIDDEN:
        return KubectlLogsPermissionError(f"permission denied ({_FORBIDDEN})")
    cause = f"exited {error.returncode} ({match[1]})"
    return KubectlLogsConnectionError(cause) if match[1] in _UNAVAILABLE_REASONS else KubectlLogsRuntimeError(cause)


def _pod_uids(context: ExecutionContext) -> dict[str, set[str]]:
    """Return the known UIDs of the context's pods by pod name.

    A name has several UIDs when its pod was deleted and created again within the context.
    """
    uids: dict[str, set[str]] = defaultdict(set)
    for placement in context.get("pod_placements") or []:
        if placement.get("pod_uid"):
            uids[placement["pod_name"]].add(placement["pod_uid"])
    return uids


def _tail_bytes(body: str, cap: int) -> str:
    """Keep only the trailing `cap` bytes of `body`. Crash symptoms
    (CUDA errors, NCCL aborts, OOM kills) typically land near the end of
    a training log, so tailing is the right truncation direction.
    """
    raw = body.encode("utf-8")
    if len(raw) <= cap:
        return body
    return raw[-cap:].decode("utf-8", errors="replace")


class KubectlLogsConnector:
    """Collector that emits one APPLOG (or SYSLOG) Observation per pod by
    shelling ``kubectl logs``.

    Reads ``context["namespace"]`` and ``context["pod_names"]``. A pod whose
    ``kubectl logs`` fails or times out, including a pod already deleted,
    produces a warning and counts as a failed read. With ``previous``, a pod
    with no previous container is read with no logs. ``context["pod_nodes"]``
    (pod -> node) stamps each entry with the node it came from.
    ``context["pod_placements"]`` gives the pods' UIDs: a live pod with another
    UID than its name has there is a newer pod, and counts as a failed read.
    The kueue ECA populates all four.
    """

    def __init__(
        self,
        *,
        kubectl_path: str = "kubectl",
        kubeconfig: str | None = None,
        context: str | None = None,
        container: str | None = None,
        timestamps: bool = True,
        previous: bool = False,
        since_context_start: bool = False,
        max_bytes_per_pod: int | str | None = DEFAULT_MAX_BYTES_PER_POD,
        source: Source = Source.APPLOG,
        timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
    ):
        self._kubectl_path = kubectl_path
        self._kubeconfig = kubeconfig
        self._context = context
        self._container = container
        self._timestamps = timestamps
        self._previous = previous
        self._since_context_start = since_context_start
        self._max_bytes = _parse_size(max_bytes_per_pod) if max_bytes_per_pod is not None else None
        self._source = source
        self._timeout_seconds = timeout_seconds

    @property
    def source(self) -> Source:
        return self._source

    # --- public protocol ---------------------------------------------------

    def collect(self, context: ExecutionContext) -> list[Observation]:
        """Read each pod's logs into one observation.

        Raises:
            PartialCollectionError: When a pod's output exceeds `max_bytes_per_pod`,
                or a pod's read fails or times out and another pod's read succeeds.
                It carries the observations of the pods read.
            KubectlLogsPermissionError: When every pod's read fails because the API server forbids
                it, kubectl is not logged in to it, or kubectl's credential plugin fails.
            KubectlLogsConnectionError: When every pod's read fails because kubectl cannot connect to
                the API server, or the server answers ServiceUnavailable or TooManyRequests.
            KubectlLogsTimeoutError: When every pod's read times out.
            KubectlLogsRuntimeError: When every pod's read fails for another cause, such as a deleted
                pod or a name that a newer pod reuses, or when the pods fail with causes of different
                types above.
        """
        # Naive datetimes would break --since-time rendering, and the
        # service rejects naive observations anyway. Fail at the
        # boundary, same discipline as the local_file connector.
        assert_aware(context["start_time"], "start_time")
        assert_aware(context["end_time"], "end_time")

        pod_names = context.get("pod_names") or []
        namespace = context.get("namespace") or ""
        if not pod_names:
            return []
        if not namespace:
            logger.warning(
                f"kubectl_logs: context {context.get('id')} has no namespace; "
                f"refusing to issue `kubectl logs` without -n (would target the default namespace)"
            )
            return []

        pod_nodes: dict[str, str] = context.get("pod_nodes") or {}
        pod_uids = _pod_uids(context)
        observations: list[Observation] = []
        issues: Counter[str] = Counter()
        failure_types: set[type[Exception]] = set()
        pods_read = 0
        for pod in pod_names:
            try:
                if pod in pod_uids:
                    self._check_pod_uid(pod, namespace, pod_uids[pod])
                body = self._read_pod_logs(pod, namespace, context)
            except _READ_ERRORS as error:
                issues[str(error)] += 1
                failure_types.add(type(error))
                continue
            pods_read += 1
            if not body:
                continue
            if self._max_bytes is not None and len(body.encode("utf-8")) > self._max_bytes:
                body = _tail_bytes(body, self._max_bytes)
                issues[f"kept the last {self._max_bytes} bytes (max_bytes_per_pod)"] += 1

            entries = _ENTRIES_FOR_SOURCE[self._source](body, context, pod_nodes.get(pod))
            obs = log_observation(source=self._source, entries=entries, context=context)
            observations.append(obs)
        if not issues:
            return observations
        reason = "kubectl logs: " + "; ".join(
            f"{issue} for {n} of {len(pod_names)} pods" for issue, n in issues.items()
        )
        if pods_read == 0:
            # Not chained to one pod's error: the reason counts every pod's cause.
            error_type = failure_types.pop() if len(failure_types) == 1 else KubectlLogsRuntimeError
            raise error_type(reason)
        raise PartialCollectionError(reason, observations)

    # --- private kubectl plumbing -----------------------------------------

    def _cluster_argv(self) -> list[str]:
        argv: list[str] = [self._kubectl_path]
        if self._kubeconfig:
            argv += ["--kubeconfig", self._kubeconfig]
        if self._context:
            argv += ["--context", self._context]
        return argv

    def _build_argv(self, pod: str, namespace: str, context: ExecutionContext) -> list[str]:
        argv = [*self._cluster_argv(), "logs", pod, "-n", namespace]
        if self._container:
            argv += ["-c", self._container]
        else:
            argv += ["--all-containers=true"]
        if self._timestamps:
            argv += ["--timestamps=true"]
        if self._previous:
            argv += ["--previous"]
        if self._since_context_start:
            # kubectl rejects fractional seconds on --since-time; serialize
            # to whole-second RFC3339 with a trailing Z.
            start = context["start_time"].astimezone(timezone.utc).replace(microsecond=0)
            argv += [f"--since-time={start.strftime('%Y-%m-%dT%H:%M:%SZ')}"]
        return argv

    def _check_pod_uid(self, pod: str, namespace: str, uids: Set[str]) -> None:
        """Check that the live pod is one of the context's pods, not a newer one with the same name.

        Raises:
            KubectlLogsRuntimeError: When the live pod has none of `uids`. The errors of `_run` apply too.
        """
        command = f"kubectl get pod {pod} -n {namespace}"
        argv = [*self._cluster_argv(), "get", "pod", pod, "-n", namespace, "-o", "jsonpath={.metadata.uid}"]
        if self._run("get", argv, command) not in uids:
            error = KubectlLogsRuntimeError("name reused by a newer pod")
            logger.warning(f"kubectl_logs: `{command}` {error}")
            raise error

    def _read_pod_logs(self, pod: str, namespace: str, context: ExecutionContext) -> str:
        """Return the pod's `kubectl logs` stdout, or an empty string when it has no previous container."""
        argv = self._build_argv(pod, namespace, context)
        return self._run("logs", argv, f"kubectl logs {pod} -n {namespace}")

    def _run(self, operation: str, argv: Sequence[str], command: str) -> str:
        """Run a kubectl command and return its stdout, or an empty string when the pod has no previous container.

        The message of an error raised here, which the warning repeats, keeps at most the
        Kubernetes reason from kubectl's error text.

        Args:
            operation: The kubectl command name that labels the request metrics.
            argv: The command line to run.
            command: The text that names the command in the log messages.

        Raises:
            KubectlLogsPermissionError: When the API server forbids the read, kubectl is not logged in
                to it, or kubectl's credential plugin fails.
            KubectlLogsConnectionError: When kubectl cannot connect to the API server, or the server
                answers ServiceUnavailable or TooManyRequests.
            KubectlLogsTimeoutError: When the command times out.
            KubectlLogsRuntimeError: When the command fails for another cause.
        """
        try:
            with track("kubectl_logs", operation) as call:
                result = subprocess.run(
                    argv,
                    check=True,
                    text=True,
                    capture_output=True,
                    timeout=self._timeout_seconds,
                )
                call.response_bytes = len(result.stdout.encode())
        except subprocess.CalledProcessError as e:
            if _NO_PREVIOUS_CONTAINER_RE.search(e.stderr or ""):
                logger.info(f"kubectl_logs: `{command}` found no previous container")
                return ""
            error = _exit_error(e)
            logger.warning(f"kubectl_logs: `{command}` {error}")
            raise error from e
        except subprocess.TimeoutExpired as e:
            logger.warning(f"kubectl_logs: `{command}` timed out after {self._timeout_seconds}s")
            raise KubectlLogsTimeoutError(f"timed out after {self._timeout_seconds}s") from e
        return result.stdout or ""


# --- MCA registration -----------------------------------------------------

from attribution_blueprint import mca_registry as _registry
from attribution_blueprint.mca_registry import _PARAM


def _build(spec: dict, ctx: dict) -> KubectlLogsConnector:
    from attribution_blueprint.mca import _coerce_int

    source: Source = ctx["source"]

    def _opt_bool(key: str, default: bool) -> bool:
        if key not in spec:
            return default
        v = spec[key]
        if isinstance(v, bool):
            return v
        if isinstance(v, str):
            if v.lower() in ("true", "yes", "1"):
                return True
            if v.lower() in ("false", "no", "0", ""):
                return False
        raise MCAError(f"log.{source.name.lower()}.kubectl_logs.{key} must be a bool, got {v!r}")

    timeout = spec.get("timeout_seconds")
    if timeout is None:
        timeout = DEFAULT_TIMEOUT_SECONDS
    else:
        timeout = _coerce_int(timeout, "log.kubectl_logs.timeout_seconds")
        if timeout <= 0:
            raise MCAError(f"log.kubectl_logs.timeout_seconds must be positive, got {timeout}")

    cap = spec.get("max_bytes_per_pod", DEFAULT_MAX_BYTES_PER_POD)
    try:
        max_bytes_per_pod = _parse_size(cap)
    except (TypeError, ValueError) as e:
        raise MCAError(
            f"log.{source.name.lower()}.kubectl_logs.max_bytes_per_pod must be a positive byte count "
            f"or size string such as 16MB, got {cap!r}"
        ) from e

    return KubectlLogsConnector(
        kubectl_path=spec.get("kubectl_path", "kubectl"),
        kubeconfig=spec.get("kubeconfig"),
        context=spec.get("context"),
        container=spec.get("container"),
        timestamps=_opt_bool("timestamps", True),
        previous=_opt_bool("previous", False),
        since_context_start=_opt_bool("since_context_start", False),
        max_bytes_per_pod=max_bytes_per_pod,
        source=source,
        timeout_seconds=timeout,
    )


_registry.register_component(
    framework="log",
    name="kubectl_logs",
    schema={
        "kubectl_path": _PARAM,
        "kubeconfig": _PARAM,
        "context": _PARAM,
        "container": _PARAM,
        "timestamps": _PARAM,
        "previous": _PARAM,
        "since_context_start": _PARAM,
        "max_bytes_per_pod": _PARAM,
        "timeout_seconds": _PARAM,
    },
    build=_build,
)


__all__ = [
    "KubectlLogsConnector",
    "DEFAULT_MAX_BYTES_PER_POD",
    "KubectlLogsPermissionError",
    "KubectlLogsConnectionError",
    "KubectlLogsTimeoutError",
    "KubectlLogsRuntimeError",
]
