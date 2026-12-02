# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Resolve physical fabric membership from evidence isolated to one workload."""

import json
import re
from dataclasses import dataclass
from datetime import datetime
from ipaddress import ip_address
from typing import Protocol, runtime_checkable
from uuid import UUID

from attribution_blueprint.types import ExecutionContext, Observation, Source


@dataclass(frozen=True)
class DomainEvidence:
    node: str
    domain: str
    # None denotes an explicitly host-level record supplied by a log hint.
    device: str | None = None
    source: str = ""
    # Raw metric sample times; None denotes an initialization/host log record.
    sample_times: frozenset[float] | None = None
    max_age_seconds: float = 0


@runtime_checkable
class NvlDomainCollector(Protocol):
    @property
    def nvl_domain_discovery_enabled(self) -> bool: ...

    def collect_nvl_domain_evidence(self, context: ExecutionContext) -> list[DomainEvidence]: ...


def domain_identifier(value: str, *, require_uuid: bool = False) -> str | None:
    """Normalize UUID encodings and reject unknown or zero identity values."""
    if not isinstance(value, str):
        return None
    value = value.strip()
    if not value.strip("0") or value.casefold() in {"n/a", "unknown", "not_supported", "nan"}:
        return None
    try:
        identifier = UUID(value)
    except ValueError:
        return None if require_uuid else value
    return str(identifier) if identifier.int else None


def _short_hostname(hostname: str) -> str:
    try:
        ip_address(hostname)
    except ValueError:
        return hostname.split(".", 1)[0]
    return hostname


def resolve_domains(
    nodes: list[str], evidence: list[DomainEvidence], *, devices_per_node: int = 1,
) -> dict[str, str]:
    """Keep only allocated hosts with consistent identity and enough GPU evidence.

    Conflicting or invalid identities remain unknown. No first/last-value or
    majority selection can hide a topology change during the workload.
    """
    allocation = {node.lower() for node in nodes}
    qualified: dict[str, list[str]] = {}
    for node in allocation:
        short = _short_hostname(node)
        if short != node:
            qualified.setdefault(short, []).append(node)
    domains: dict[str, set[str]] = {}
    devices: dict[str, dict[str, list[DomainEvidence]]] = {}
    whole_host: set[str] = set()
    unknown: set[str] = set()
    for item in evidence:
        node = item.node.lower()
        if node not in allocation:
            short = _short_hostname(node)
            if short in allocation:
                node = short
            elif node == short and len(qualified.get(short, [])) == 1:
                node = qualified[short][0]
        if node not in allocation:
            continue
        domain = domain_identifier(item.domain)
        if domain is None:
            unknown.add(node)
            continue
        domains.setdefault(node, set()).add(domain)
        if item.device is None:
            whole_host.add(node)
        elif item.device:
            devices.setdefault(node, {}).setdefault(item.source, []).append(item)
    return {
        node: next(iter(values))
        for node, values in domains.items()
        if node not in unknown and len(values) == 1
        and (node in whole_host or any(_device_coverage(records, devices_per_node) for records in devices.get(node, {}).values()))
    }


def _device_coverage(records: list[DomainEvidence], required: int) -> bool:
    """Count distinct devices only while their observed freshness intervals overlap."""
    snapshot = {item.device for item in records if item.sample_times is None}
    if len(snapshot) >= required:
        return True
    events = []
    for item in records:
        for timestamp in item.sample_times or ():
            events.append((timestamp, 1, item.device))
            events.append((timestamp + item.max_age_seconds, -1, item.device))
    active: dict[str, int] = {}
    for _, change, device in sorted(events, key=lambda event: (event[0], -event[1])):
        active[device] = active.get(device, 0) + change
        if active[device] == 0:
            del active[device]
        if len(active) >= required:
            return True
    return False


def compile_domain_pattern(pattern: str | None) -> re.Pattern | None:
    """Validate a source hint without prescribing an environment's log layout."""
    if pattern is None:
        return None
    compiled = re.compile(pattern)
    if "domain" not in compiled.groupindex:
        raise ValueError("nvl_domain_log_pattern requires a named 'domain' group")
    return compiled


_NCCL_FABRIC = re.compile(
    r"(?P<node>[^\s:]+):\d+:\d+\s+\[\d+\]\s+NCCL INFO MNNVL busId (?P<device>0x[0-9a-fA-F]+) "
    r"fabric UUID (?P<word0>[0-9a-fA-F]{1,16})\.(?P<word1>[0-9a-fA-F]{1,16}) "
    r"cliqueId \S+ state (?P<state>\d+)"
)


def log_domain_evidence(
    observations: list[Observation], *, start: datetime, end: datetime,
    pattern: str | None = None, trust_nccl: bool = False,
) -> list[DomainEvidence]:
    """Read timestamped log records with a source hint or opt-in NCCL decoding.

    NCCL's UUID words are native little-endian words on supported Linux x86/ARM
    deployments. Enable that decoder only for jobs without UUID overrides.
    """
    compiled = compile_domain_pattern(pattern)
    logs = [obs for obs in observations if obs.get("context", {}).get("source") in (Source.APPLOG, Source.SYSLOG)]
    trust_nccl = trust_nccl and not any(
        isinstance(obs.get("body"), str) and "NCCL_MNNVL_UUID" in obs["body"] for obs in logs
    )
    start_ns, end_ns = int(start.timestamp() * 10**9), int(end.timestamp() * 10**9)
    out: list[DomainEvidence] = []
    for observation in logs:
        try:
            entries = json.loads(observation["body"])
        except (ValueError, TypeError):
            continue
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            timestamp = entry.get("ts")
            if not isinstance(timestamp, int) or isinstance(timestamp, bool) or not start_ns <= timestamp <= end_ns:
                continue
            line = entry.get("body")
            if not isinstance(line, str):
                continue
            match = compiled.search(line) if compiled is not None else None
            native = False
            if match is None and trust_nccl:
                match = _NCCL_FABRIC.search(line)
                native = match is not None
            if match is None:
                continue
            groups = match.groupdict()
            resources = entry.get("resources")
            bound = [
                r["hostname"] for r in resources
                if isinstance(r, dict) and r.get("kind") == "node" and isinstance(r.get("hostname"), str)
                and r["hostname"]
            ] if isinstance(resources, list) else []
            node = groups.get("node") or (bound[0] if len(bound) == 1 else None)
            if not node:
                continue
            if len(bound) == 1:
                left, right = node.lower(), bound[0].lower()
                short = _short_hostname(left)
                if left != right and (short != _short_hostname(right) or (left != short and right != short)):
                    continue
            if native:
                raw = b"".join(int(groups[word], 16).to_bytes(8, "little") for word in ("word0", "word1"))
                domain = str(UUID(bytes=raw)) if groups["state"] == "3" else ""
            else:
                domain = groups.get("domain") or ""
            out.append(DomainEvidence(node, domain, groups.get("device"), source="nccl" if native else "logs"))
    return out
