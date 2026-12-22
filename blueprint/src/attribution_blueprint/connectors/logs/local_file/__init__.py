# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Read log evidence from local files on the same host as the blueprint."""

import json
import re
from pathlib import Path
from typing import Optional

from loguru import logger

from attribution_blueprint.connectors.logs import DEFAULT_TIME_INTERVAL, entries_from_text, log_observation
from attribution_blueprint.connectors.logs.syslog import syslog_entries_from_text
from attribution_blueprint.exceptions import MCAError, PartialCollectionError
from attribution_blueprint.types import (
    ExecutionContext,
    Observation,
    Source,
    TimeseriesEntry,
    assert_aware,
)

DEFAULT_MAX_BYTES = 2 * 1024 * 1024 * 1024  # 2 GB

# Node-scoped sources read one child directory per context node, so every entry
# declares its node. The service drops a HEALTH_CHECK or SYSLOG entry with no node
# it can identify, and it can read a node only out of an RFC 3164 line.
_PER_NODE_SOURCES = frozenset({Source.SYSLOG, Source.HEALTH_CHECK})

# Suffix multipliers for human-readable byte sizes. Binary (1024^n) — matches
# how dd/du/free report by default and how filesystem caps are typically set.
_SIZE_SUFFIXES: dict[str, int] = {
    "": 1,
    "b": 1,
    "k": 1024,
    "kb": 1024,
    "m": 1024**2,
    "mb": 1024**2,
    "g": 1024**3,
    "gb": 1024**3,
    "t": 1024**4,
    "tb": 1024**4,
}

_SIZE_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([a-zA-Z]*)\s*$")


def parse_size(value: int | str) -> int:
    """Coerce ``2`` / ``"500MB"`` / ``"2G"`` / ``"1.5gb"`` into raw bytes."""
    if isinstance(value, int):
        return value
    if not isinstance(value, str):
        raise TypeError(f"size must be int or str, got {type(value).__name__}")
    m = _SIZE_RE.match(value)
    if not m:
        raise ValueError(f"unparseable size: {value!r}")
    number, suffix = m.group(1), m.group(2).lower()
    if suffix not in _SIZE_SUFFIXES:
        raise ValueError(f"unknown size suffix {suffix!r} in {value!r}")
    return int(float(number) * _SIZE_SUFFIXES[suffix])


class LocalFileLogConnector:
    """Collector that reads one or more log files from disk and emits one
    Observation per file.

    Each entry in ``log_path_templates`` may be a literal path, or a path with
    Python-format placeholders (``{std_out}``, ``{std_err}``, ``{job_id}``,
    ``{name}``, ``{user_name}``, ``{start_time_ns}``, ``{end_time_ns}``).
    For APPLOG, after substitution, if the path resolves to a directory, every
    regular file directly inside the directory is read (non-recursive); if it
    resolves to a file, that file is read. For SYSLOG and HEALTH_CHECK, each path is a base
    directory containing one child directory per context node. Missing APPLOG
    paths warn. When no other configured APPLOG path exists and can be
    inspected and listed, ``collect`` raises :class:`MCAError` naming them so the
    run reports the evidence gap; when another path does, it raises
    :class:`PartialCollectionError` with the evidence read and the missing
    paths. A path that cannot be inspected, such as one below a parent directory
    that denies access or a symlink loop, warns and is skipped. Missing
    SYSLOG and HEALTH_CHECK node directories warn.
    A file whose name ends in ``.jsonl`` is read as one JSON entry per line
    and sent unchanged; for SYSLOG and HEALTH_CHECK such a path names the file directly
    instead of a base directory.

    ``max_bytes_per_file`` defaults to :data:`DEFAULT_MAX_BYTES` (2 GB) so a
    runaway multi-GB training log can't OOM the blueprint. Larger files are
    capped to the **last** N bytes; smaller files are read in full. Pass an
    explicit value (int bytes or string like ``"500MB"``) to override, or
    ``None`` to disable the cap entirely. Tailing is correct here because
    crash symptoms (XID, NV_ERR_, NCCL aborts) typically appear near the end
    of the file rather than the beginning.
    """

    def __init__(
        self,
        *,
        log_path_templates: list[str],
        source: Source = Source.APPLOG,
        max_bytes_per_file: int | str | None = DEFAULT_MAX_BYTES,
    ):
        if not log_path_templates:
            raise ValueError("local_file: at least one path template required")
        self._templates = list(log_path_templates)
        self._source = source
        self._max_bytes = parse_size(max_bytes_per_file) if max_bytes_per_file is not None else None
        # collect() sets only truncated, when it cuts a file to max_bytes_per_file. It does not report a skipped or
        # failed read, so not_queried and first_failure keep their values.
        self.not_queried, self.truncated = False, False
        self.first_failure: Exception | None = None

    @property
    def source(self) -> Source:
        return self._source

    def collect(self, context: ExecutionContext) -> list[Observation]:
        """Read the configured log paths for one execution context.

        Args:
            context: Execution context that supplies path placeholders and,
                for SYSLOG, the node directories to read.

        Returns:
            One observation per readable, non-empty file.

        Raises:
            MCAError: For APPLOG, when a rendered path is missing and no
                other rendered path exists and can be inspected and listed.
            PartialCollectionError: For APPLOG, when a rendered path is missing
                and another one exists and can be inspected and listed. It
                carries the observations read from the paths that exist.
        """
        # Reject naive datetimes at the boundary; the service rejects them and
        # attribution_lib has paths that crash on them.
        assert_aware(context["start_time"], "start_time")
        assert_aware(context["end_time"], "end_time")
        self.truncated = False
        if self._source in _PER_NODE_SOURCES:
            return self._collect_syslog(context)
        observations: list[Observation] = []
        seen: set[Path] = set()
        missing: list[Path] = []
        found_input = False
        for template in self._templates:
            rendered = self._render_template(template, context)
            if rendered is None:
                continue
            configured = Path(rendered)
            # The initial stat() raises PermissionError when a parent dir denies access,
            # and iterdir() raises it when the leaf dir can't be listed (common with
            # Lustre user dirs). Such a path yields no evidence, so it does not count as
            # input. The stat() check is needed because is_dir() returns False instead
            # of raising on Python 3.14.
            try:
                # Check the configured path before directory expansion and before the
                # resolved-target dedup: an existing empty directory is still input, and
                # dangling symlinks to one target are distinct missing inputs.
                if _is_missing(configured):
                    if configured not in missing:
                        logger.warning(
                            f"local_file {self._source.name}: no file at {configured} for ctx {context.get('id')}"
                        )
                        missing.append(configured)
                    continue
                paths = self._resolve_paths(configured)
            except PermissionError as e:
                logger.warning(
                    f"local_file: permission denied inspecting {configured} for ctx {context.get('id')}: {e}"
                )
                continue
            except OSError as e:
                logger.warning(f"local_file: cannot inspect {configured} for ctx {context.get('id')}: {e}")
                continue
            found_input = True
            for path in paths:
                resolved = path.resolve()
                if resolved in seen:
                    continue
                seen.add(resolved)
                observation = self._file_observation(path, context)
                if observation is not None:
                    observations.append(observation)
        if not missing:
            return observations
        paths = ", ".join(str(path) for path in missing)
        reason = f"local_file {self._source.name}: configured input not found: {paths}"
        if not found_input:
            raise MCAError(reason)
        raise PartialCollectionError(reason, observations)

    def _file_observation(self, path: Path, context: ExecutionContext) -> Optional[Observation]:
        """Read one file into an observation, or ``None`` when there is nothing to send."""
        # Distinguish "file does not exist" (silent skip) from
        # "file exists but we can't read it" (warn). `path.is_file()`
        # alone collapses both EACCES and ENOENT to False; check
        # explicitly so permission-denied attempts are visible in logs
        # (and downstream eval filters can exclude them deliberately).
        try:
            is_file = path.is_file()
        except PermissionError as e:
            logger.warning(f"local_file: permission denied stat'ing {path} for ctx {context.get('id')}: {e}")
            return None
        if not is_file:
            if path.exists():
                logger.warning(f"local_file: {path} exists but is not a regular file (ctx {context.get('id')})")
            else:
                logger.debug(f"local_file: no file at {path} for ctx {context.get('id')}")
            return None
        try:
            body = self._read(path)
        except PermissionError as e:
            logger.warning(f"local_file: permission denied reading {path} for ctx {context.get('id')}: {e}")
            return None
        if not body:
            return None

        if path.suffix == ".jsonl":
            entries = _jsonl_entries(path, body, context)
            if not entries:
                return None
        else:
            entries = entries_from_text(body)

        return log_observation(source=self._source, entries=entries, context=context)

    def _collect_syslog(self, context: ExecutionContext) -> list[Observation]:
        """Collect static syslog or health-check files from one child directory per context node.

        Args:
            context: Execution context whose ``nodes`` identify required
                child directories below each configured base path.

        Returns:
            One observation per readable, non-empty file, each entry tagged
            with the directory's node.
        """
        observations: list[Observation] = []
        seen: set[Path] = set()
        found_syslog_input = False
        for template in self._templates:
            rendered = self._render_template(template, context)
            if rendered is None:
                continue
            base = Path(rendered)
            if base.suffix == ".jsonl":
                resolved = base.resolve()
                if resolved in seen:
                    continue
                seen.add(resolved)
                found_syslog_input = True
                try:
                    is_file = base.is_file()
                except PermissionError:
                    is_file = True  # _file_observation reports the denial
                if not is_file:
                    logger.warning(
                        f"local_file {self._source.name}: expected syslog file {base} for ctx {context.get('id')}; skipping"
                    )
                    continue
                observation = self._file_observation(base, context)
                if observation is not None:
                    observations.append(observation)
                continue
            try:
                base_is_dir = base.is_dir()
            except PermissionError as e:
                logger.warning(
                    f"local_file {self._source.name}: permission denied stat'ing {base} for ctx {context.get('id')}: {e}"
                )
                continue
            if base_is_dir is False:
                logger.warning(
                    f"local_file {self._source.name}: expected syslog base directory {base} for ctx {context.get('id')}; skipping"
                )
                continue

            for node in context["nodes"]:
                node_dir = base / node
                try:
                    node_is_dir = node_dir.is_dir()
                except PermissionError as e:
                    logger.warning(
                        f"local_file {self._source.name}: permission denied stat'ing {node_dir} "
                        f"for node {node} ctx {context.get('id')}: {e}"
                    )
                    continue
                if node_is_dir is False:
                    logger.debug(
                        f"local_file {self._source.name}: missing syslog directory {node_dir} "
                        f"for node {node} ctx {context.get('id')}"
                    )
                    continue
                found_syslog_input = True
                try:
                    paths = sorted(p for p in node_dir.iterdir() if p.is_file())
                except PermissionError as e:
                    logger.warning(
                        f"local_file {self._source.name}: permission denied listing {node_dir} "
                        f"for node {node} ctx {context.get('id')}: {e}"
                    )
                    continue

                for path in paths:
                    resolved = path.resolve()
                    if resolved in seen:
                        continue
                    if path.suffix == ".jsonl":
                        # Node directories hold raw logs; pre-shaped entries are configured
                        # as the path itself. Parsing this as raw syslog would drop every line.
                        # Not recorded in `seen`, so the same file still reads when it is also
                        # configured as a path, in either order.
                        logger.warning(
                            f"local_file {self._source.name}: skipping {path}, a .jsonl file is read only when "
                            f"configured as the path itself (ctx {context.get('id')})"
                        )
                        continue
                    seen.add(resolved)
                    try:
                        body = self._read(path)
                    except PermissionError as e:
                        logger.warning(
                            f"local_file {self._source.name}: permission denied reading {path} "
                            f"for node {node} ctx {context.get('id')}: {e}"
                        )
                        continue
                    if body == "":
                        continue
                    # A health check reports after the job ends, so date its yearless
                    # lines against the health-check window end, not the job end.
                    window_end = DEFAULT_TIME_INTERVAL[self._source](context)["end"]
                    entries = syslog_entries_from_text(body, context, node=node, window_end=window_end)
                    observations.append(log_observation(source=self._source, entries=entries, context=context))
        if found_syslog_input is False:
            logger.warning(f"local_file {self._source.name}: no syslog directories found for ctx {context.get('id')}")
        return observations

    def _resolve_paths(self, path: Path) -> list[Path]:
        """Expand one rendered path into the files to read.

        Args:
            path: Rendered configured path; a directory expands to the regular
                files directly inside it.

        Returns:
            The files to read.

        Raises:
            PermissionError: When the directory cannot be listed. On Python 3.14
                ``Path.is_dir()`` returns ``False`` instead of raising when the
                path cannot be stat'ed, so callers check it with
                :func:`_is_missing` first.
        """
        if path.is_dir():
            return sorted(p for p in path.iterdir() if p.is_file())
        return [path]

    def _render_template(self, template: str, context: ExecutionContext) -> str | None:
        """Render one local-file path template against an execution context.

        Args:
            template: Python-format path template from connector config.
            context: Execution context that supplies supported placeholders.

        Returns:
            Rendered path text, or ``None`` when the template is invalid or
            resolves to an empty path.
        """
        # `{std_out}` / `{std_err}` are pre-rendered by each ECA — the
        # Slurm ECA, for instance, resolves `%j`/`%x`/`${SLURM_*}` before
        # writing these to the context (see
        # `connectors/execution_contexts/slurm/filename_patterns.py`),
        # so by the time we see them they're fully-resolved filesystem
        # paths. The local_file connector therefore only handles generic
        # Python `.format()` placeholders against cross-cutting
        # `ExecutionContext` fields. Adding new placeholders here means
        # extending the cross-cutting `ExecutionContext` TypedDict, not
        # baking scheduler-specific token syntax into this file.
        std_out = context.get("std_out")
        if std_out is None:
            std_out = ""
        std_err = context.get("std_err")
        if std_err is None:
            std_err = ""
        job_id = context.get("job_id")
        if job_id is None or job_id == "":
            job_id = context.get("id", "")
        name = context.get("name")
        if name is None:
            name = ""
        user_name = context.get("user_name")
        if user_name is None:
            user_name = ""
        try:
            rendered = template.format(
                std_out=std_out,
                std_err=std_err,
                job_id=job_id,
                name=name,
                user_name=user_name,
                start_time_ns=int(context["start_time"].timestamp() * 1e9),
                end_time_ns=int(context["end_time"].timestamp() * 1e9),
            )
        except KeyError as e:
            logger.warning(f"local_file template missing kwarg {e}; skipping")
            return None
        if rendered == "":
            return None
        return rendered

    def _read(self, path: Path) -> str:
        with path.open("rb") as fh:
            if self._max_bytes is None:
                data = fh.read()
            else:
                filesize = path.stat().st_size
                if filesize > self._max_bytes:
                    logger.debug(
                        f"local_file: {path} is {filesize}B > cap {self._max_bytes}B, reading last {self._max_bytes}B"
                    )
                    self.truncated = True
                    start = filesize - self._max_bytes
                    if path.suffix == ".jsonl":
                        # The tail usually starts mid-record, and that fragment would fail JSON
                        # parsing and skip the whole file, so drop everything up to the first
                        # newline. Starting one byte early makes an aligned tail cut only that
                        # newline. Trimming the capped buffer keeps memory bounded.
                        fh.seek(start - 1)
                        data = fh.read()
                        cut = data.find(b"\n")
                        data = data[cut + 1 :] if cut >= 0 else b""
                    else:
                        fh.seek(start)
                        data = fh.read()
                else:
                    data = fh.read()
        return data.decode("utf-8", errors="replace")


from attribution_blueprint import mca_registry as _registry  # noqa: E402
from attribution_blueprint.mca_registry import _PARAM  # noqa: E402
from attribution_blueprint.types import Source as _Source  # noqa: E402


def _build(spec: dict, ctx: dict) -> "LocalFileLogConnector":
    source: _Source = ctx["source"]
    paths = spec.get("paths")
    if not paths:
        raise MCAError(f"log.{source.name.lower()}.local_file requires paths")
    if isinstance(paths, str):
        paths = [paths]
    kwargs: dict = {"log_path_templates": list(paths), "source": source}
    # Only forward max_bytes if explicitly set so the constructor default
    # (DEFAULT_MAX_BYTES) applies for omitted config.
    if "max_bytes" in spec:
        kwargs["max_bytes_per_file"] = spec["max_bytes"]
    return LocalFileLogConnector(**kwargs)


_registry.register_component(
    framework="log",
    name="local_file",
    schema={"paths": _PARAM, "max_bytes": _PARAM},
    build=_build,
)


def _is_missing(path: Path) -> bool:
    """Return whether ``path`` does not exist.

    Args:
        path: Rendered configured path to stat.

    Returns:
        ``True`` only for a missing path.

    Raises:
        OSError: When ``path`` cannot be inspected for another reason, such as
            a parent directory that denies access (:class:`PermissionError`) or
            a symlink loop, so the caller can warn and skip it without counting
            it as input.
    """
    try:
        path.stat()
    except (FileNotFoundError, NotADirectoryError):
        return True
    return False


def _jsonl_entries(path: Path, body: str, context: ExecutionContext) -> Optional[list[TimeseriesEntry]]:
    """Parse one JSON value per non-blank line, or `None` when any line is not JSON."""
    entries: list[TimeseriesEntry] = []
    # Not splitlines(): raw U+2028/U+2029 are legal inside JSON strings and would split a line.
    for line_number, line in enumerate(body.split("\n"), start=1):
        if line.strip() == "":
            continue
        try:
            entries.append(json.loads(line))
        except json.JSONDecodeError:
            logger.warning(
                f"local_file: skipping {path}, line {line_number} is not valid JSON (ctx {context.get('id')})"
            )
            return None
    return entries


__all__ = ["LocalFileLogConnector", "DEFAULT_MAX_BYTES", "parse_size"]
