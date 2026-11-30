# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Replica addresses map to the nodes their entries declare, and rules resolve them."""

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from attribution_lib.address_nodes import replica_address_nodes
from attribution_lib.attributor import Attributor
from attribution_lib.checkpoint_backends import MemoryCheckpointBackend
from attribution_lib.hostlist import parse_hostlist
from attribution_lib.job_info import JobInfoBuilder
from attribution_lib.observation import Observation
from attribution_lib.observation.inbound import (
    Context as ObservationContext,
    Format as ObservationFormat,
    Observation as InboundObservation,
    Source as ObservationSource,
    TimeInterval,
)
from attribution_lib.resources import Replica, Resource
from attribution_lib.utils import extended_hostname_mapping, get_hostname, hostname_mapping
from test_support.helpers import make_node_to_ranks

TZ = ZoneInfo("UTC")
START = datetime(2024, 1, 1, 12, 0, tzinfo=TZ)
HEAD_IP = "192.0.2.1"
WORKER_IP = "192.0.2.3"
RAY_LINE = f"(TrainWorker pid=4321, ip={WORKER_IP}) NCCL WARN Cuda failure an illegal memory access was encountered"


def _entry(body, node=None, replica=None, address=None, minute=1):
    entry = {"body": body, "ts": int((START + timedelta(minutes=minute)).timestamp() * 1e9)}
    resources = []
    if node is not None:
        resources.append({"kind": "node", "hostname": node})
    if replica is not None:
        resources.append({"kind": "replica", "name": replica, **({"address": address} if address else {})})
    if resources:
        entry["resources"] = resources
    return entry


def _inbound(entries, source=ObservationSource.APPLOG, fmt=ObservationFormat.ENTRY_TIMESERIES):
    context = ObservationContext(
        time_interval=TimeInterval(START, START + timedelta(hours=1)), source=source, format=fmt, timezone=TZ
    )
    return InboundObservation(context, entries)


def _nodes(entries, **kwargs):
    return replica_address_nodes(Observation.from_inbound_observation(_inbound(entries, **kwargs)))


@pytest.fixture
def job_info():
    return (
        JobInfoBuilder(
            id="address-nodes",
            node_to_ranks=make_node_to_ranks(parse_hostlist("node[1-3]"), 1),
            framework="pytorch",
            type="batch",
            state="FAILED",
            cluster="test_cluster",
            job_start_time=START,
            source_name="test",
            timezone=TZ,
        )
        .job_end_time(START + timedelta(hours=1))
        .build()
    )


class TestReplicaAddressNodes:
    def test_maps_each_address_to_its_entries_node(self):
        entries = [
            _entry("a", "Node1", "head-0", HEAD_IP),
            _entry("b", "node3", "worker-0", WORKER_IP),
            _entry("c", "node3", "worker-0", WORKER_IP),
            _entry("d", "node2", "worker-1"),
            {"body": "untimed", "resources": [{"kind": "node", "hostname": "node2"}]},
        ]
        assert _nodes(entries) == {HEAD_IP: "node1", WORKER_IP: "node3"}

    def test_an_address_on_two_nodes_names_neither(self):
        entries = [_entry("a", "node2", "worker-0", WORKER_IP), _entry("b", "node3", "worker-1", WORKER_IP)]
        assert _nodes(entries) == {}

    def test_entries_outside_the_window_add_nothing(self):
        entries = [_entry("a", "node2", "worker-0", WORKER_IP, minute=-5), _entry("b", "node3", "worker-1", HEAD_IP)]
        assert _nodes(entries) == {HEAD_IP: "node3"}

    @pytest.mark.parametrize(
        "resources",
        [
            pytest.param([{"kind": "replica", "name": "worker-0", "address": WORKER_IP}], id="no_node"),
            pytest.param(
                [
                    {"kind": "node", "hostname": "node2"},
                    {"kind": "node", "hostname": "node3"},
                    {"kind": "replica", "name": "worker-0", "address": WORKER_IP},
                ],
                id="two_nodes",
            ),
            pytest.param("AllJobResources", id="all_job_resources"),
        ],
    )
    def test_entries_without_exactly_one_node_add_nothing(self, resources):
        assert _nodes([{"body": "a", "resources": resources}]) == {}

    def test_other_formats_add_nothing(self):
        assert _nodes(["a"], source=ObservationSource.JOB_KEYWORDS, fmt=ObservationFormat.STRING_LIST) == {}


def test_replica_address_is_optional_and_not_part_of_the_key():
    with_address = Resource.validate_python({"kind": "replica", "name": "worker-0", "address": WORKER_IP})
    assert with_address == Replica(name="worker-0")
    assert with_address.address == WORKER_IP
    assert Replica(name="worker-0").address is None


def test_extended_hostname_mapping_keeps_the_callers_mapping():
    with hostname_mapping({HEAD_IP: "node1", WORKER_IP: "dns-name"}):
        with extended_hostname_mapping({WORKER_IP: "node3"}):
            assert get_hostname(HEAD_IP) == "node1"
            assert get_hostname(WORKER_IP) == "node3"
        assert get_hostname(WORKER_IP) == "dns-name"
    assert get_hostname(WORKER_IP) == WORKER_IP


def _ray_line_resources(event_stream):
    rows = event_stream.query_raw("SELECT resources FROM events WHERE source_datum = ?", [RAY_LINE])
    assert rows
    (resources,) = {row[0] for row in rows}
    return resources


# Ray forwards the worker's line into the driver's log on the head node.
APPLOG = [
    _entry(RAY_LINE, "node1", "head-0", HEAD_IP, minute=2),
    _entry("worker started", "node3", "worker-0", WORKER_IP, minute=1),
]


def test_ingest_resolves_a_ray_prefix_through_replica_addresses(request, event_manager, job_info):
    attributor = Attributor.new(event_manager.create_stream(request.node.name), job_info)
    attributor.ingest(_inbound(APPLOG))

    resources = _ray_line_resources(attributor.attribute().event_stream)
    assert "node3" in resources
    assert "node1" not in resources


def test_ingest_batch_resolves_a_ray_prefix_through_replica_addresses(request, event_manager, job_info):
    attributor = Attributor.new(event_manager.create_stream(request.node.name), job_info)
    backend = MemoryCheckpointBackend()
    attributor.ingest_batch([_inbound(APPLOG)], backend)

    resources = _ray_line_resources(attributor.attribute(backend).event_stream)
    assert "node3" in resources
    assert "node1" not in resources


def test_without_addresses_a_ray_line_keeps_the_collected_node(request, event_manager, job_info):
    attributor = Attributor.new(event_manager.create_stream(request.node.name), job_info)
    attributor.ingest(_inbound([_entry(RAY_LINE, "node1", "head-0", minute=2)]))

    assert "node1" in _ray_line_resources(attributor.attribute().event_stream)


def test_the_callers_mapping_resolves_addresses_the_observation_does_not_declare(request, event_manager, job_info):
    attributor = Attributor.new(event_manager.create_stream(request.node.name), job_info)
    with hostname_mapping({WORKER_IP: "node2"}):
        attributor.ingest(_inbound([_entry(RAY_LINE, "node1", "head-0", HEAD_IP, minute=2)]))

    assert "node2" in _ray_line_resources(attributor.attribute().event_stream)
