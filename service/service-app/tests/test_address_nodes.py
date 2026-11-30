# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Verify that a workload's address-to-node map names the node in a Ray-forwarded line."""

import json
from datetime import datetime, timedelta, timezone

import pytest

from tests.conftest import make_up_attributor_info, post_attributor


@pytest.mark.parametrize(("address_nodes", "blamed"), [({"192.0.2.24": "node-b"}, "node-b"), (None, "node-a")])
def test_address_nodes_name_the_node_of_a_ray_forwarded_line(client, address_nodes, blamed):
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    end = start + timedelta(minutes=5)
    info = make_up_attributor_info(
        "v2",
        nodes={"node-a": [0], "node-b": [1]},
        status="FAILED",
        job_start_time=start,
        job_end_time=end,
        timezone="UTC",
        address_nodes=address_nodes,
    )
    att_id = post_attributor(client, info)
    # The driver on node-a logs the worker's line, so it is declared on node-a.
    line = "(TrainWorker pid=4321, ip=192.0.2.24) AttributeError: 'Transformer' object has no attribute 'layers'"
    response = client.post(
        f"/v2/attributor/{att_id}/observation",
        json={
            "context": {"source": "applog", "time_interval": {"start": start.isoformat(), "end": end.isoformat()}},
            "body": json.dumps(
                [
                    {
                        "body": line,
                        "ts": int((start + timedelta(seconds=20)).timestamp() * 1e9),
                        "resources": [{"kind": "node", "hostname": "node-a"}],
                    }
                ]
            ),
        },
    )
    assert response.status_code == 201, response.text
    response = client.get(f"/v2/attributor/{att_id}/attribution")
    assert response.status_code == 200, response.text
    sites = [site for values in response.json()["symptoms"].values() for site in values if site["type"] == "NodeSource"]
    assert {site["node"] for site in sites if site["status"] == "bad"} == {blamed}
