# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Verify that a workload's address-to-node map is in effect while rules run."""

import json
from unittest.mock import Mock

import pytest
from attribution_lib.observation.inbound import Source as ObservationSource
from attribution_lib.utils import get_hostname, hostname_mapping

from app.attributor import AttributorWrapper
from app.v2.observation import ObservationContextV2, ObservationV2, TimeIntervalV2
from tests.conftest import make_up_attributor_info
from tests.test_basic_functionality import END, START

WORKER_IP = "192.0.2.24"
RAY_LINE = f"(TrainWorker pid=4321, ip={WORKER_IP}) NCCL WARN Cuda failure an illegal memory access was encountered"


@pytest.mark.parametrize(
    ("version", "address_nodes", "resolved"),
    [
        ("v2", {WORKER_IP: "node1"}, "node1"),
        ("v2", None, WORKER_IP),
        ("v1", None, WORKER_IP),
    ],
)
def test_address_nodes_resolve_while_ingesting_and_attributing(client, monkeypatch, version, address_nodes, resolved):
    # The client fixture starts the app, which loads the rules engine the wrapper needs.
    overrides = {"address_nodes": address_nodes} if address_nodes is not None else {}
    wrapper = AttributorWrapper.new(make_up_attributor_info(version, **overrides))
    seen = []

    def resolve(*_args, **_kwargs):
        seen.append(get_hostname(WORKER_IP))

    # Rules resolve addresses both when ingest extracts events and when attribute runs.
    monkeypatch.setattr(wrapper.attributor, "ingest", resolve)
    monkeypatch.setattr(wrapper.attributor, "attribute", resolve)
    try:
        wrapper.ingest(Mock())
        wrapper.attribute()
    finally:
        wrapper.close()

    assert seen == [resolved, resolved]


def test_address_nodes_keep_the_callers_mapping(client, monkeypatch):
    # An embedding runtime wraps service calls in its own mapping, such as a reverse-DNS snapshot.
    wrapper = AttributorWrapper.new(make_up_attributor_info("v2", address_nodes={WORKER_IP: "node1"}))
    seen = []

    def resolve(*_args, **_kwargs):
        seen.append((get_hostname("192.0.2.25"), get_hostname(WORKER_IP)))

    monkeypatch.setattr(wrapper.attributor, "ingest", resolve)
    try:
        with hostname_mapping({"192.0.2.25": "node2", WORKER_IP: "dns-name"}):
            wrapper.ingest(Mock())
    finally:
        wrapper.close()

    assert seen == [("node2", "node1")]


@pytest.mark.parametrize(
    "resources",
    [
        pytest.param([{"kind": "node", "hostname": "node0"}], id="collected_on_the_head"),
        pytest.param(None, id="no_resources"),
    ],
)
def test_a_ray_forwarded_line_is_recorded_on_the_mapped_node(client, resources):
    wrapper = AttributorWrapper.new(make_up_attributor_info("v2", address_nodes={WORKER_IP: "node3"}))
    entry = {"body": RAY_LINE, "ts": int(START.timestamp() * 1e9) + 1}
    if resources is not None:
        entry["resources"] = resources
    observation = ObservationV2(
        context=ObservationContextV2(
            time_interval=TimeIntervalV2(start=START, end=END), source=ObservationSource.APPLOG
        ),
        body=json.dumps([entry]),
    )
    try:
        wrapper.ingest(observation)
        rows = wrapper.attributor.event_stream.query_raw(
            "SELECT resources FROM events WHERE source_datum = ?", [RAY_LINE]
        )
    finally:
        wrapper.close()

    assert rows
    assert all("node3" in row[0] and "node0" not in row[0] for row in rows)
