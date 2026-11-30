# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Resolve process addresses through the replica addresses an observation declares.

A producer can name the address of the process that wrote an entry, such as a
pod IP, on the entry's replica resource. Rules that find that address in a log
line of the same observation, such as the ``ip=`` of a Ray worker prefix, then
resolve it to the node of the entries that declare it.
"""

from collections.abc import Mapping
from contextlib import AbstractContextManager
from typing import Any

from attribution_lib.observation import Observation
from attribution_lib.observation.inbound import Format
from attribution_lib.utils import extended_hostname_mapping


def replica_address_mapping(observation: Observation) -> AbstractContextManager[None]:
    """Resolve the observation's replica addresses, over any mapping the caller set, while it is extracted."""
    return extended_hostname_mapping(replica_address_nodes(observation))


def replica_address_nodes(observation: Observation) -> dict[str, str]:
    """Map each replica address of the observation's in-window entries to the entry's node.

    An address declared on more than one node names neither.
    """
    if observation.context.format != Format.ENTRY_TIMESERIES:
        return {}
    interval = observation.context.time_interval
    start = interval.start.timestamp() * 1e9 if interval.start is not None else None
    end = interval.end.timestamp() * 1e9 if interval.end is not None else None
    nodes: dict[str, set[str]] = {}
    for entry in observation.lines:
        if not isinstance(entry, Mapping):
            continue
        ts = entry.get("ts")
        if isinstance(ts, int) and ((start is not None and ts < start) or (end is not None and ts > end)):
            continue
        for address, node in _declared_addresses(entry.get("resources")):
            nodes.setdefault(address, set()).add(node)
    return {address: found.pop() for address, found in nodes.items() if len(found) == 1}


def _declared_addresses(resources: Any) -> list[tuple[str, str]]:
    """Return (address, node) for each replica address of an entry that declares exactly one node."""
    if not isinstance(resources, list):
        return []
    declared = [r for r in resources if isinstance(r, Mapping)]
    hostnames = [r.get("hostname") for r in declared if r.get("kind") == "node"]
    if len(hostnames) != 1 or not isinstance(hostnames[0], str) or not hostnames[0]:
        return []
    node = hostnames[0].lower()
    addresses = (r.get("address") for r in declared if r.get("kind") == "replica")
    return [(address, node) for address in addresses if isinstance(address, str) and address]
