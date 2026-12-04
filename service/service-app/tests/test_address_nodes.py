# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Verify that a workload's address-to-node map reaches the job and names nodes."""

import http
import json

import pytest
from attribution_lib.observation.inbound import Source as ObservationSource

from app.attributor import AttributorWrapper
from app.v2.observation import ObservationContextV2, ObservationV2, TimeIntervalV2
from tests.conftest import make_up_attributor_info
from tests.test_basic_functionality import END, START

WORKER_IP = "192.0.2.24"
RAY_LINE = f"(TrainWorker pid=4321, ip={WORKER_IP}) NCCL WARN Cuda failure an illegal memory access was encountered"


def test_v2_address_nodes_reach_the_job_info():
    info = make_up_attributor_info("v2", address_nodes={WORKER_IP: "Node1"})

    assert dict(info.to_lib_jobinfo().address_nodes) == {WORKER_IP: "node1"}


@pytest.mark.parametrize("version", ["v1", "v2"])
def test_a_workload_without_address_nodes_has_an_empty_map(version):
    assert dict(make_up_attributor_info(version).to_lib_jobinfo().address_nodes) == {}


@pytest.mark.parametrize("address_nodes", [{"node1": "node1"}, {WORKER_IP: ""}])
def test_an_invalid_address_map_returns_422(client, address_nodes):
    info = make_up_attributor_info("v2", address_nodes=address_nodes)

    response = client.post("/v2/attributor", content=info.model_dump_json())

    assert response.status_code == http.HTTPStatus.UNPROCESSABLE_ENTITY, response.text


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
