# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Map process addresses to the nodes their entries were collected on.

A producer can name the address of the process that wrote an entry, such as a
pod IP, on the entry's replica resource. Rules that find that address in a log
line, such as the ``ip=`` of a Ray worker prefix, then resolve it to the node.
"""

from collections.abc import Mapping
from typing import Any

from attribution_lib.observation.inbound import Format, Observation


class AddressNodes:
    """Address-to-node pairs accumulated from ingested observations.

    An address declared on more than one node names neither, and stays out of
    the mapping even if later entries name only one of them.
    """

    def __init__(self) -> None:
        self._nodes: dict[str, str] = {}
        self._ambiguous: set[str] = set()

    def add_observation(self, observation: Observation) -> None:
        """Record the replica addresses of an `entry_timeseries` observation's entries."""
        if observation.context.format != Format.ENTRY_TIMESERIES:
            return
        for entry in observation.lines:
            if isinstance(entry, Mapping):
                self._add_resources(entry.get("resources"))

    def mapping(self) -> dict[str, str]:
        """Return each unambiguous address and its node."""
        return dict(self._nodes)

    def _add_resources(self, resources: Any) -> None:
        if not isinstance(resources, list):
            return
        nodes = [r.get("hostname") for r in resources if isinstance(r, Mapping) and r.get("kind") == "node"]
        if len(nodes) != 1 or not isinstance(nodes[0], str) or not nodes[0]:
            return
        node = nodes[0].lower()
        for resource in resources:
            if isinstance(resource, Mapping) and resource.get("kind") == "replica":
                address = resource.get("address")
                if isinstance(address, str) and address:
                    self._add(address, node)

    def _add(self, address: str, node: str) -> None:
        if address in self._ambiguous:
            return
        known = self._nodes.setdefault(address, node)
        if known != node:
            del self._nodes[address]
            self._ambiguous.add(address)
