# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Installation expectations: what an operator expects of each installation, kept in monitoring configuration.

Components report facts; whether a fact is a problem depends on what the
installation owner expects, such as how often a configuration runs, which
outputs and evidence sources are required, and when maintenance is planned.
The expectations file says so, and ``render_rules`` turns it into Prometheus
and Loki rules. No registration service is involved, and an installation that
never reports stays visible because its expectation exists.
"""

from __future__ import annotations

import re
from collections.abc import Hashable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

import yaml

from attribution_blueprint.exceptions import BlueprintComponentError
from attribution_blueprint.operations import is_label, is_version

_DURATION = re.compile(r"(\d+)([smhd])")
_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400}
SCHEDULES = ("scheduled", "continuous", "on_demand")
# How a check's own alerts reach people: paged, as tickets, or not at all, such as for a test configuration whose
# jobs inject errors on purpose.
ALERT_LEVELS = ("page", "ticket", "none")
COMPONENTS = ("blueprint", "attribution_service", "kubernetes_daemon")
VERSIONED_COMPONENTS = ("blueprint", "attribution_service")
# Labels that every log-flood alert sets itself, so a host label of the same name would lose the host.
_ALERT_LABELS = ("severity", "installation", "owner")
# One LogQL label matcher with a double-quoted value, such as job=~"app[0-9]{2}".
_MATCHER = r'[a-zA-Z_][a-zA-Z0-9_]*\s*(?:=~|!~|!=|=)\s*"(?:[^"\\]|\\.)*"'
_STREAM_SELECTOR = re.compile(rf"\{{\s*{_MATCHER}(?:\s*,\s*{_MATCHER})*\s*\}}")
# The operator and quoted value of each matcher, read left to right through a well-formed selector.
_MATCHER_VALUE = re.compile(r'(=~|!~|!=|=)\s*"((?:[^"\\]|\\.)*)"')
# Loki compiles regex values as RE2, which has no lookaround and no backreferences.
_NOT_RE2 = re.compile(r"\(\?<?[=!]|\\[1-9]")


def _regexes_compile(selector: str) -> bool:
    """Whether every regex matcher value of a well-formed stream selector is a regex that Loki can compile."""
    for operator, quoted in _MATCHER_VALUE.findall(selector):
        if operator not in ("=~", "!~"):
            continue
        pattern = re.sub(r"\\(.)", r"\1", quoted)
        if _NOT_RE2.search(pattern):
            return False
        try:
            re.compile(pattern)
        except re.error:
            return False
    return True


class ExpectationsError(BlueprintComponentError):
    """The expectations file breaks the format; the message lists every problem."""


class _UniqueKeyLoader(yaml.SafeLoader):
    """A safe loader that rejects a repeated mapping key, which would otherwise silently replace the first value."""

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[Any, Any]:
        seen = set()
        for key_node, _value in node.value:
            key = self.construct_object(key_node, deep=deep)
            if not isinstance(key, Hashable):
                continue  # The safe loader reports an unhashable key itself.
            if key in seen:
                raise yaml.constructor.ConstructorError(
                    "while constructing a mapping", node.start_mark, f"found duplicate key {key!r}", key_node.start_mark
                )
            seen.add(key)
        return super().construct_mapping(node, deep=deep)


@dataclass(frozen=True)
class Tier:
    """How quickly alerts for installations of one maturity tier fire.

    Attributes:
        window_seconds: How far back a rule looks for failures.
        interval_seconds: How often the rules evaluate.
        consecutive_checks: Failing evaluations in a row before an alert fires.
    """

    window_seconds: int
    interval_seconds: int
    consecutive_checks: int

    @property
    def for_seconds(self) -> int:
        """Return how long a condition must hold before the alert fires."""
        return (self.consecutive_checks - 1) * self.interval_seconds


# Newer, less proven installations page sooner; mature ones tolerate longer windows.
DEFAULT_TIERS: dict[str, Tier] = {
    "M5": Tier(1800, 60, 3),
    "M4": Tier(1800, 300, 3),
    "M3": Tier(3600, 300, 4),
    "M2": Tier(10800, 300, 5),
    "M1": Tier(10800, 300, 5),
    "M0": Tier(259200, 300, 5),
}
DEFAULT_TIER = "M3"
DEFAULT_STALL_SECONDS = 1800


@dataclass(frozen=True)
class Check:
    """One configuration of an installation and how often it must report."""

    config: str
    path: str | None
    schedule: str
    deadline_seconds: int | None
    stall_seconds: int
    catch_up_seconds: int | None = None
    alerts: str = "page"


@dataclass(frozen=True)
class Window:
    """A planned maintenance window, in Unix seconds."""

    start: int
    end: int


@dataclass(frozen=True)
class LogFlood:
    """A log stream whose per-host volume is watched, because one flooding host slows or cuts off evidence queries."""

    selector: str
    host_label: str
    max_lines_per_minute: int


@dataclass(frozen=True)
class Kafka:
    """Limits for an installation that reads execution contexts from Kafka."""

    consumer_group: str
    max_lag: int
    max_unacknowledged_age_seconds: int


@dataclass(frozen=True)
class Installation:
    """What the owner expects of one installation."""

    installation: str
    owner: str
    tier: str
    environment: str | None = None
    retired: bool = False
    checks: tuple[Check, ...] = ()
    required_outputs: tuple[str, ...] = ()
    required_sources: tuple[str, ...] = ()
    components: tuple[str, ...] = ()
    target_versions: Mapping[str, str] = field(default_factory=dict)
    maintenance: tuple[Window, ...] = ()
    latency_slo_seconds: int | None = None
    min_completeness: float | None = None
    kafka: Kafka | None = None
    log_flood: LogFlood | None = None
    # The Attribution Service this installation calls; installations that share one name the same Service.
    service: str | None = None
    # How long after a job ends its evidence is expected to be complete, so attribution waits at least this long.
    evidence_delay_seconds: int | None = None


@dataclass(frozen=True)
class Expectations:
    """Every installation's expectations and the alert timing of each maturity tier."""

    installations: tuple[Installation, ...]
    tiers: Mapping[str, Tier]

    def __post_init__(self) -> None:
        unknown = sorted({inst.tier for inst in self.installations} - set(self.tiers))
        if unknown:
            raise ExpectationsError(f"installations use tiers with no timing: {', '.join(unknown)}")

    @classmethod
    def load(cls, path: str | Path) -> Expectations:
        """Read and check an expectations file. Raises ExpectationsError listing every problem."""
        with open(path, encoding="utf-8") as stream:
            try:
                document = yaml.load(stream, Loader=_UniqueKeyLoader)
            # A file that is not UTF-8 fails while it is read, and an impossible date such as 2026-02-30 while
            # YAML builds it; UnicodeDecodeError is a ValueError.
            except (yaml.YAMLError, ValueError) as error:
                raise ExpectationsError(f"not valid YAML: {error}") from error
        return cls.parse(document)

    @classmethod
    def parse(cls, document: Any) -> Expectations:
        """Check a parsed expectations document. Raises ExpectationsError listing every problem."""
        parser = _Parser()
        expectations = parser.expectations(document)
        if parser.problems:
            raise ExpectationsError("; ".join(parser.problems))
        return expectations


class _Parser:
    """Collect every problem in one pass, so an operator fixes the file once."""

    def __init__(self) -> None:
        self.problems: list[str] = []

    def expectations(self, document: Any) -> Expectations:
        if not isinstance(document, Mapping):
            self.problems.append("the file must be a mapping with an installations list")
            return Expectations((), DEFAULT_TIERS)
        custom = document.get("tiers")
        tiers = {**DEFAULT_TIERS, **self._tiers({} if custom is None else custom)}
        entries = document.get("installations")
        if not isinstance(entries, list) or not entries:
            self.problems.append("installations must be a non-empty list")
            entries = []
        installations = tuple(self._installation(i, entry, tiers) for i, entry in enumerate(entries))
        names = [inst.installation for inst in installations]
        for name in sorted({n for n in names if names.count(n) > 1}):
            self.problems.append(f"installation {name!r} is listed twice")
        return Expectations(installations, tiers)

    def _tiers(self, value: Any) -> dict[str, Tier]:
        if not isinstance(value, Mapping):
            self.problems.append("tiers must be a mapping of tier name to timing")
            return {}
        tiers = {}
        for name, timing in value.items():
            where = f"tier {name!r}"
            if not is_label(name) or not isinstance(timing, Mapping):
                self.problems.append(f"{where} needs a label name and window, interval and consecutive_checks")
                continue
            checks = timing.get("consecutive_checks")
            if isinstance(checks, bool) or not isinstance(checks, int) or checks < 1:
                self.problems.append(f"{where}: consecutive_checks must be a positive whole number")
                checks = 1
            tiers[name] = Tier(
                self._duration(timing.get("window"), f"{where}: window"),
                self._duration(timing.get("interval"), f"{where}: interval"),
                checks,
            )
        return tiers

    def _installation(self, index: int, entry: Any, tiers: Mapping[str, Tier]) -> Installation:
        where = f"installations[{index}]"
        if not isinstance(entry, Mapping):
            self.problems.append(f"{where} must be a mapping")
            return Installation(f"invalid-{index}", "unknown", DEFAULT_TIER)
        name = self._label(entry.get("installation"), f"{where}.installation")
        where = f"installation {name!r}"
        tier = entry.get("tier", DEFAULT_TIER)
        if not isinstance(tier, str) or tier not in tiers:
            self.problems.append(f"{where}: tier must be one of {', '.join(sorted(tiers))}")
            tier = DEFAULT_TIER
        components = self._labels(entry.get("components", ["blueprint"]), f"{where}.components")
        for component in components:
            if component not in COMPONENTS:
                self.problems.append(f"{where}: component {component!r} must be one of {', '.join(COMPONENTS)}")
        versions = entry.get("target_versions")
        if versions is None:
            versions = {}
        if not isinstance(versions, Mapping) or not all(
            c in VERSIONED_COMPONENTS and is_version(str(v)) for c, v in versions.items()
        ):
            self.problems.append(
                f"{where}: target_versions must map {' or '.join(VERSIONED_COMPONENTS)} to versions;"
                " no metric reports other components' versions"
            )
            versions = {}
        retired = entry.get("retired", False)
        if not isinstance(retired, bool):
            self.problems.append(f"{where}: retired must be true or false")
        slo = entry.get("latency_slo")
        delay = entry.get("evidence_delay")
        return Installation(
            installation=name,
            owner=self._label(entry.get("owner"), f"{where}.owner"),
            tier=tier,
            environment=None
            if entry.get("environment") is None
            else self._label(entry["environment"], f"{where}.environment"),
            retired=retired is True,
            checks=self._checks(where, entry.get("checks")),
            required_outputs=self._labels(entry.get("required_outputs", []), f"{where}.required_outputs"),
            required_sources=self._labels(entry.get("required_sources", []), f"{where}.required_sources"),
            components=components,
            target_versions={str(c): str(v) for c, v in versions.items()},
            maintenance=tuple(
                self._window(where, i, w)
                for i, w in enumerate(self._list(entry.get("maintenance"), f"{where}.maintenance"))
            ),
            latency_slo_seconds=None if slo is None else self._duration(slo, f"{where}.latency_slo"),
            min_completeness=self._fraction(entry.get("min_completeness"), f"{where}.min_completeness"),
            kafka=self._kafka(entry.get("kafka"), f"{where}.kafka"),
            log_flood=self._log_flood(entry.get("log_flood"), f"{where}.log_flood"),
            service=None if entry.get("service") is None else self._label(entry["service"], f"{where}.service"),
            evidence_delay_seconds=None if delay is None else self._duration(delay, f"{where}.evidence_delay"),
        )

    def _checks(self, where: str, value: Any) -> tuple[Check, ...]:
        checks = tuple(self._check(where, i, c) for i, c in enumerate(self._list(value, f"{where}.checks")))
        # Two entries for one check would record its expectation series twice with different values.
        keys = [(c.path, c.config) for c in checks]
        for path, config in sorted({k for k in keys if keys.count(k) > 1}, key=str):
            self.problems.append(f"{where}: check {config!r} on path {path!r} is listed twice")
        return checks

    def _check(self, where: str, index: int, entry: Any) -> Check:
        where = f"{where}.checks[{index}]"
        if not isinstance(entry, Mapping):
            self.problems.append(f"{where} must be a mapping")
            return Check("invalid", None, "on_demand", None, DEFAULT_STALL_SECONDS)
        schedule = entry.get("schedule", "scheduled")
        if schedule not in SCHEDULES:
            self.problems.append(f"{where}.schedule must be one of {', '.join(SCHEDULES)}")
            schedule = "scheduled"
        alerts = entry.get("alerts", "page")
        if alerts not in ALERT_LEVELS:
            self.problems.append(f"{where}.alerts must be one of {', '.join(ALERT_LEVELS)}")
            alerts = "page"
        deadline = entry.get("deadline")
        if schedule != "on_demand" and deadline is None:
            self.problems.append(f"{where}.deadline is required unless the schedule is on_demand")
        return Check(
            config=self._label(entry.get("config"), f"{where}.config"),
            path=None if entry.get("path") is None else self._label(entry["path"], f"{where}.path"),
            schedule=schedule,
            deadline_seconds=None
            if deadline is None or schedule == "on_demand"
            else self._duration(deadline, f"{where}.deadline"),
            stall_seconds=self._duration(entry.get("stall_after", f"{DEFAULT_STALL_SECONDS}s"), f"{where}.stall_after"),
            alerts=alerts,
            catch_up_seconds=None
            if entry.get("catch_up_after", deadline) is None or schedule == "on_demand"
            else self._duration(entry.get("catch_up_after", deadline), f"{where}.catch_up_after"),
        )

    def _window(self, where: str, index: int, entry: Any) -> Window:
        where = f"{where}.maintenance[{index}]"
        try:
            start = _moment(entry["start"])
            end = _moment(entry["end"])
        except (KeyError, TypeError, ValueError):
            self.problems.append(f"{where} needs start and end times with a time zone, such as 2026-12-01T00:00:00Z")
            return Window(0, 0)
        if end <= start:
            self.problems.append(f"{where}: end must be after start")
        return Window(start, end)

    def _list(self, value: Any, where: str) -> list[Any]:
        if value is None:
            return []
        if not isinstance(value, list):
            self.problems.append(f"{where} must be a list")
            return []
        return value

    def _label(self, value: Any, where: str) -> str:
        if not is_label(value):
            self.problems.append(f"{where} must be a label of letters, digits, '.', '_' and '-', at most 64 characters")
            return "invalid"
        return str(value)

    def _labels(self, value: Any, where: str) -> tuple[str, ...]:
        return tuple(self._label(item, f"{where}[{i}]") for i, item in enumerate(self._list(value, where)))

    def _log_flood(self, value: Any, where: str) -> LogFlood | None:
        if value is None:
            return None
        if not isinstance(value, Mapping):
            self.problems.append(f"{where} must be a mapping with selector, host_label and max_lines_per_minute")
            return None
        selector = value.get("selector")
        if not isinstance(selector, str) or not _STREAM_SELECTOR.fullmatch(selector.strip()):
            self.problems.append(f'{where}.selector must be one LogQL stream selector, such as {{job="syslog"}}')
            selector = "{}"
        elif not _regexes_compile(selector):
            self.problems.append(f"{where}.selector has a regex matcher value that Loki cannot compile")
        host = value.get("host_label", "host_name")
        if not isinstance(host, str) or not re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]*", host) or host in _ALERT_LABELS:
            self.problems.append(f"{where}.host_label must be a label name other than {', '.join(_ALERT_LABELS)}")
            host = "host_name"
        limit = value.get("max_lines_per_minute")
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            self.problems.append(f"{where}.max_lines_per_minute must be a positive whole number")
            limit = 1
        return LogFlood(selector.strip(), host, limit)

    def _kafka(self, value: Any, where: str) -> Kafka | None:
        if value is None:
            return None
        if not isinstance(value, Mapping):
            self.problems.append(f"{where} must be a mapping with consumer_group")
            return None
        max_lag = value.get("max_lag", 10_000)
        if isinstance(max_lag, bool) or not isinstance(max_lag, int) or max_lag < 1:
            self.problems.append(f"{where}.max_lag must be a positive whole number of records")
            max_lag = 10_000
        return Kafka(
            consumer_group=self._label(value.get("consumer_group"), f"{where}.consumer_group"),
            max_lag=max_lag,
            max_unacknowledged_age_seconds=self._duration(
                value.get("max_unacknowledged_age", "15m"), f"{where}.max_unacknowledged_age"
            ),
        )

    def _fraction(self, value: Any, where: str) -> float | None:
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, int | float) or not 0 < value <= 1:
            self.problems.append(f"{where} must be a fraction above 0 and at most 1, such as 0.95")
            return None
        return float(value)

    def _duration(self, value: Any, where: str) -> int:
        match = _DURATION.fullmatch(str(value)) if value is not None else None
        if match is None or int(match.group(1)) == 0:
            self.problems.append(f"{where} must be a duration such as 90s, 30m, 2h or 1d")
            return 60
        return int(match.group(1)) * _UNITS[match.group(2)]


def _moment(value: Any) -> int:
    moment = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if moment.tzinfo is None:
        raise ValueError("no time zone")
    return int(moment.timestamp())
