# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import json
import os
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock
from uuid import uuid4

import pytest

from attribution_blueprint.connectors.attribution import AttributionConnector
from attribution_blueprint.connectors.metrics.promql import PromQLMetricsConnector
from attribution_blueprint.connectors.metrics.promql.link_state import CARRIER_DOWN_METRIC, INFINIBAND_LINK_DOWN_METRIC
from attribution_blueprint.orchestrator import AttributionOrchestrator
from attribution_blueprint.types import Source

_ORIGIN = datetime(2026, 1, 1, tzinfo=UTC)
_EPOCH = int(_ORIGIN.timestamp())
_LINK_DOWN = "link down(east-west)"


def _time(seconds):
    return _ORIGIN + timedelta(seconds=seconds)


def _series(device, samples, **labels):
    return {
        "metric": {"net_host_name": "node-01", "s_cluster": "example", "device": device, **labels},
        "values": [[_EPOCH + offset, str(value)] for offset, value in samples],
    }


def _context(*, start, end):
    return {
        "id": f"link-state-{uuid4().hex}",
        "workload_type": "slurm",
        "state": "FAILED",
        "nodes": ["node-01"],
        "start_time": _time(start),
        "end_time": _time(end),
    }


def _connector(mocker, series, *, metric=CARRIER_DOWN_METRIC):
    conn = PromQLMetricsConnector(endpoint="http://127.0.0.1", cluster="example")

    def post(url, *, data, timeout):
        response = Mock()
        result = series if data["query"].startswith(f"{metric}{{") else []
        response.json.return_value = {"status": "success", "data": {"resultType": "matrix", "result": result}}
        return response

    mocker.patch.object(conn._session, "post", side_effect=post)
    return conn


@pytest.mark.parametrize(
    ("series", "expected"),
    [
        pytest.param([_series("port0", [(30, 1), (31, 2), (45, 2)])], [], id="fractional-start-excludes-pre-run-value"),
        pytest.param(
            [_series("port0", [(31, 1), (135.125, 2), (195, 2)])],
            [(135 * 10**9, "port0")],
            id="emit-once-with-whole-second-timestamp",
        ),
        pytest.param(
            [
                _series("port0", [(31, 1), (91, 1), (135, 2)]),
                _series("lo", [(-1100, 0), (31, 0), (90, 0), (134, 0), (195, 0)], pod="exporter-a"),
                _series("lo", [(31.1, 0), (90.1, 0), (134.9, 0)], pod="exporter-b"),
            ],
            [(135 * 10**9, "port0")],
            id="matches-max-despite-staggered-timestamps",
        ),
        pytest.param(
            [
                _series("port0", [(31, 1), (135, 2)]),
                _series("lo", [(31, 0), (90, 0), (135, 0)]),
            ],
            [],
            id="fewer-samples-than-most-sampled-device",
        ),
        pytest.param(
            [
                _series("port0", [(31, 1), (135, 1)], instance="target-a"),
                _series("port0", [(31, 7), (135, 7)], instance="target-b"),
            ],
            [],
            id="parallel-flat-targets-do-not-look-like-a-step",
        ),
        pytest.param(
            [
                _series("port0", [(31, 1), (90, 1)], pod="exporter-a"),
                _series("port0", [(120, 2), (135, 2)], pod="exporter-b"),
                _series("lo", [(31, 0), (90, 0), (120, 0), (135, 0)]),
            ],
            [],
            id="nonoverlapping-label-sets-do-not-look-like-a-step",
        ),
        pytest.param(
            [
                _series("port0", [(31, 1), (90, 1)], pod="exporter-a"),
                _series("port0", [(60, 2), (135, 2)], pod="exporter-b"),
            ],
            [],
            id="overlapping-label-sets-do-not-look-like-a-step",
        ),
        pytest.param(
            [_series("port0", [(31, 1), (60, "NaN"), (135, 1)])], [], id="stale-marker-does-not-count-as-a-change"
        ),
    ],
)
def test_bundled_carrier_emits_only_supported_changes_at_scrape_time(mocker, series, expected):
    observations = _connector(mocker, series).collect(_context(start=30.5, end=210))
    entries = json.loads(observations[0]["body"]) if observations else []
    assert [(entry["ts"] - _EPOCH * 10**9, entry["body"].split("component: ")[1]) for entry in entries] == expected


@pytest.mark.parametrize("metric", [CARRIER_DOWN_METRIC, INFINIBAND_LINK_DOWN_METRIC])
@pytest.mark.parametrize("labels", [{}, {"interface": "port0"}], ids=["missing", "renamed"])
def test_link_down_keeps_node_evidence_without_device_label(mocker, metric, labels):
    series = [
        {
            "metric": {"net_host_name": "node-01", **labels},
            "values": [[_EPOCH + 31, "1"], [_EPOCH + 135, "2"]],
        }
    ]
    (observation,) = _connector(mocker, series, metric=metric).collect(_context(start=17, end=210))
    (entry,) = json.loads(observation["body"])
    assert entry["ts"] == (_EPOCH + 135) * 10**9
    assert entry["resources"] == [{"kind": "node", "hostname": "node-01"}]
    assert f"metric_name: {metric}, metric_value: 1.0," in entry["body"]
    assert entry["body"].endswith("component: None")


def test_bundled_ib_counter_keeps_ports_separate(mocker):
    series = [
        _series("ib0", [(31, 1), (135, 2)], port="1"),
        # A flat second port starts later; merging ports would invent a change at +165s.
        _series("ib0", [(165, 7), (195, 7)], port="2"),
    ]
    observations = _connector(mocker, series, metric=INFINIBAND_LINK_DOWN_METRIC).collect(_context(start=17, end=210))
    entries = json.loads(observations[0]["body"])
    assert [(entry["ts"], entry["body"].split("metric_value: ")[1].split(",")[0]) for entry in entries] == [
        ((_EPOCH + 135) * 10**9, "1.0")
    ]


def test_carrier_presence_is_measured_on_the_same_target(mocker):
    series = [
        _series("port0", [(31, 1), (135, 2)], instance="target-a"),
        _series("lo", [(31, 0), (135, 0)], instance="target-a"),
        _series("lo", [(31, 0), (60, 0), (135, 0)], instance="target-b"),
    ]
    observations = _connector(mocker, series).collect(_context(start=17, end=210))
    assert [entry["ts"] for entry in json.loads(observations[0]["body"])] == [(_EPOCH + 135) * 10**9]


@pytest.mark.parametrize(
    ("change_time", "kept"),
    [
        pytest.param(119.5, False, id="before-end-of-job-window"),
        pytest.param(120.5, True, id="at-end-of-job-cutoff"),
        pytest.param(900.5, True, id="at-job-end"),
        pytest.param(901, False, id="after-job-end"),
    ],
)
def test_bundled_carrier_reports_only_scrapes_in_the_end_of_job_window(mocker, change_time, kept):
    series = [_series("port0", [(change_time - 30, 1), (change_time, 2)])]
    connector = _connector(mocker, series)
    observations = connector.collect(_context(start=17, end=900.5))
    assert connector._session.post.call_args_list[1].kwargs["data"]["time"] == _EPOCH + 901
    assert bool(observations) == kept


@pytest.mark.integration
@pytest.mark.parametrize(
    ("series", "watchdog", "end", "expected_outcome", "expected_root", "expected_nodes"),
    [
        pytest.param(
            [
                _series("lo", [(t, 0) for t in range(0, 1621, 60)]),
                _series("vf0", [(t, 1 if t < 1020 else 2) for t in range(0, 1621, 60) if t not in (180, 240, 300)]),
            ],
            1560,
            1620,
            "Fail MultiCategory",
            "PyTorch NCCL watchdog",
            [],
            id="vf-handover-does-not-become-eligible-later",
        ),
        pytest.param(
            [_series("port0", [(120, 1), (135, 2), (195, 2)]), _series("lo", [(120, 0), (135, 0), (195, 0)])],
            150,
            210,
            "Fail InfraHW",
            _LINK_DOWN,
            ["node-01"],
            id="port-fault-before-watchdog-stays-before-watchdog",
        ),
    ],
)
def test_scrape_time_link_state_verdict(mocker, series, watchdog, end, expected_outcome, expected_root, expected_nodes):
    service_url = os.environ.get("ATTRIBUTION_TEST_SERVICE_URL")
    if not service_url:
        pytest.skip("set ATTRIBUTION_TEST_SERVICE_URL to a disposable test Service")
    ctx = _context(start=17, end=end)
    execution = Mock()
    execution.discover.return_value = [ctx]
    applog = Mock(source=Source.APPLOG)
    applog.collect.return_value = [
        {
            "context": {"source": Source.APPLOG, "time_interval": {"start": ctx["start_time"], "end": ctx["end_time"]}},
            "body": json.dumps(
                [
                    {
                        "ts": (_EPOCH + watchdog) * 10**9,
                        "resources": [{"kind": "node", "hostname": "node-01"}],
                        "body": "0: [Rank 0] Watchdog caught collective operation timeout: WorkNCCL(SeqNum=1) ran for 600s",
                    }
                ]
            ),
        }
    ]
    pipeline = AttributionOrchestrator(
        execution_context_adapters=[execution],
        log_connectors=[applog],
        metrics_connectors=[_connector(mocker, series)],
        attribution=AttributionConnector(service_url),
        outputs=[Mock()],
    )
    (result,) = pipeline.analyze()
    assert result["verdict"]["attribution_outcome"] == expected_outcome
    assert result["verdict"]["root_symptom"]["symptom"] == expected_root
    assert sorted({site["node"] for site in result["symptoms"].get(_LINK_DOWN, [])}) == expected_nodes
