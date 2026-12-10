# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Only the task's own OutOfMemoryError makes a Ray memory-monitor kill the job's root cause.

The raylet summary counts every worker the memory monitor killed on its node, for any job on the Ray cluster, and
Ray forwards it to every driver. A killed task may also have been retried successfully. So the summary is context,
never the verdict.
"""

import pytest

from attribution_lib import core
from attribution_lib.bundled_rules.tests._shared import default_job_info
from attribution_lib.observation.inbound import Source as ObservationSource
from attribution_lib.utils import hostname_mapping
from test_support.helpers import line_entries

_OOM_SYMPTOM = "OOM kill of user task"
_OOM_ERROR = (
    "ray.exceptions.OutOfMemoryError: 1 worker(s) were killed due to the node running low on memory. "
    "Memory on the node (IP: 192.0.2.24, ID: 5e1d2c3b4a596875e1d2c3b4a596875e1d2c3b4a596875e1d2c3b4a5) "
    "was 29.12GB used / 30.00GB limit (0.970671)"
)
_RAYLET_SUMMARY = (
    "(raylet, ip=192.0.2.24) 1 Workers (tasks / actors) killed due to memory pressure (OOM), 0 Workers crashed due "
    "to other reasons at node (ID: 5e1d2c3b4a596875e1d2c3b4a596875e1d2c3b4a596875e1d2c3b4a5, IP: 192.0.2.24) over "
    "the last time period. To see more information about the Workers killed on this node, use "
    "`ray logs raylet.out -ip 192.0.2.24`"
)


@pytest.fixture
def attribute_logs(attribution_test_builder):
    """Attribute applog lines for a two-node job whose node02 is at the IP Ray reports.

    Args:
        attribution_test_builder: Fixture that extracts events from log entries.

    Returns:
        A function that takes log lines and returns the attribution result.
    """

    def _attribute(lines):
        job = default_job_info(nodes=["node01", "node02"])
        with hostname_mapping({"192.0.2.24": "node02"}):
            extracted = attribution_test_builder(
                job_info=job, data=line_entries(lines), source=ObservationSource.APPLOG, insert_tflops_line=False
            )
            bad_nodes = core.calculate_bad_nodes(
                event_stream=extracted.event_stream, job_info=job, applog_in=extracted.observation_source
            )
            return core.attribute(
                event_stream=extracted.event_stream,
                job_info=job,
                bad_node_result=bad_nodes,
                extract_job_metadata_from_logfile=False,
            )

    return _attribute


def test_raylet_summary_alone_does_not_set_the_root_cause(attribute_logs):
    without_summary = attribute_logs([]).outcome_attr.value()
    with_summary = attribute_logs([_RAYLET_SUMMARY]).outcome_attr.value()

    assert with_summary.root_cause_symptom != _OOM_SYMPTOM
    assert (with_summary.outcome, with_summary.root_cause_symptom) == (
        without_summary.outcome,
        without_summary.root_cause_symptom,
    )


def test_task_oom_error_with_raylet_summary_is_one_fail_user_diagnosis(attribute_logs):
    result = attribute_logs([_OOM_ERROR, _RAYLET_SUMMARY])

    outcome = result.outcome_attr.value()
    assert outcome.outcome == "Fail User"
    assert outcome.root_cause_symptom == _OOM_SYMPTOM
    # The summary is not failure evidence for the symptom: the task's own error is its only bad source.
    assert [source.rule for source in result.symptoms[_OOM_SYMPTOM]] == ["RayMemoryMonitorOomKill"]


# Some clusters name nodes by their IP address, and Ray reports a node by the address of the pod or container its
# raylet runs in, which the job's address map resolves to the node.
_HEAD_NODE = "198.51.100.7"
_WORKER_NODE = "198.51.100.8"


def _attribute_on_address_named_nodes(builder, lines, address_nodes=None):
    """Attribute applog lines for a job whose nodes are named by their IP addresses.

    Args:
        builder: The ``attribution_test_builder`` fixture.
        lines: Applog lines.
        address_nodes: The job's address-to-node map, or None for a job without one.

    Returns:
        The bad-node result and the job outcome.
    """
    job = default_job_info(nodes=[_HEAD_NODE, _WORKER_NODE])
    if address_nodes is not None:
        job = job._replace(address_nodes=address_nodes)
    extracted = builder(
        job_info=job, data=line_entries(lines), source=ObservationSource.APPLOG, insert_tflops_line=False
    )
    bad_nodes = core.calculate_bad_nodes(
        event_stream=extracted.event_stream, job_info=job, applog_in=extracted.observation_source
    )
    result = core.attribute(
        event_stream=extracted.event_stream,
        job_info=job,
        bad_node_result=bad_nodes,
        extract_job_metadata_from_logfile=False,
    )
    return bad_nodes, result.outcome_attr.value()


@pytest.mark.parametrize(
    ("address_nodes", "error", "expected_bad_nodes"),
    [
        pytest.param({"192.0.2.24": _WORKER_NODE}, _OOM_ERROR, {_WORKER_NODE}, id="pod-address-in-address-map"),
        pytest.param(None, _OOM_ERROR.replace("192.0.2.24", _WORKER_NODE), {_WORKER_NODE}, id="node-own-address"),
        pytest.param({}, _OOM_ERROR, set(), id="unmapped-pod-address-is-job-level"),
    ],
)
def test_oom_error_names_a_node_whose_name_is_an_ip_address(
    attribution_test_builder, address_nodes, error, expected_bad_nodes
):
    bad_nodes, outcome = _attribute_on_address_named_nodes(attribution_test_builder, [error], address_nodes)

    assert (outcome.outcome, outcome.root_cause_symptom) == ("Fail User", _OOM_SYMPTOM)
    assert set(bad_nodes.my_bad_nodes.attributions) == expected_bad_nodes
