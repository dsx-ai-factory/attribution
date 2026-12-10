# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""End-to-end coverage for GPU teardown evidence that follows an application error."""

from datetime import datetime, timedelta

import pytest

from attribution_lib.attributor import Attributor
from attribution_lib.job_info import Scheduler
from attribution_lib.observation.inbound import (
    Context as InboundContext,
    Format as ObservationFormat,
    Observation as InboundObservation,
    Source as ObservationSource,
    TimeInterval,
)
from test_support.helpers import make_applog_entry, make_syslog_entry

_NODES = ["node-a", "node-b", "node-c"]
_NVLINK_TEARDOWN = (
    "XID-145-RLW_RXPIPE-8",
    "XID-145-MultiCategory",
    "XID-137-NVLINK_PRIV_ERR",
    "XID-94-CONTAINED_ERROR-SM",
)


def _ns(time: datetime) -> int:
    return int(time.timestamp() * 1_000_000_000)


def _xid_145(node: str, time: datetime, error_code: str, error_status: str) -> dict:
    return make_syslog_entry(
        body=(
            "NVRM: Xid (PCI:0000:01:00): 145, pid=1234, name=python, RLW Nonfatal XC0 i0 Link 00 "
            f"({error_code} {error_status} 0x00000000 0x00000000 0x00000000 0x00000000)"
        ),
        node=node,
        timestamp_ns=_ns(time),
    )


def _nvlink_burst(node: str, time: datetime) -> list[dict]:
    """Return the XID 94, XID 145 RLW_RXPIPE 0x8 and XID 137 lines a peer logs when shared memory goes away."""
    return [
        make_syslog_entry(
            body="NVRM: Xid (PCI:0000:01:00): 94, pid=1234, name=python, Contained: SM (0x1). RST: No, D-RST: No",
            node=node,
            timestamp_ns=_ns(time),
        ),
        _xid_145(node, time + timedelta(milliseconds=70), "0x04080006", "0x00000008"),
        make_syslog_entry(
            body=(
                "NVRM: Xid (PCI:0000:01:00): 137, pid=1234, name=python, "
                "RLW_RXPIPE interrupt hit on link 0 on GPU0: PRIV Error"
            ),
            node=node,
            timestamp_ns=_ns(time + timedelta(milliseconds=71)),
        ),
    ]


def _contained_error(node: str, time: datetime) -> dict:
    return make_applog_entry(
        body="1: RuntimeError: CUDA error: Invalid access of peer GPU memory over nvlink or a hardware error",
        hostname=node,
        timestamp_ns=_ns(time),
    )


def _s3_error(node: str, time: datetime) -> dict:
    return make_applog_entry(
        body="0: botocore.exceptions.ClientError: An error occurred (AccessDenied) when calling the GetObject operation",
        hostname=node,
        timestamp_ns=_ns(time),
    )


@pytest.fixture
def job_info(simple_job_factory, timezone):
    job_start = datetime(2024, 1, 1, 10, 0, tzinfo=timezone)
    return simple_job_factory(
        job_id="test-job-teardown",
        state="FAILED",
        start_timestamp=int(job_start.timestamp()),
        end_timestamp=int((job_start + timedelta(minutes=30)).timestamp()),
        nodes=_NODES,
        exit_code_signal=1,
        scheduler=Scheduler.SLURM,
    )


@pytest.fixture
def error_time(job_info):
    return job_info.job_start_time + timedelta(minutes=20)


@pytest.fixture
def attribute(request, event_manager, job_info, timezone):
    def _attribute(syslog_lines, applog_lines):
        interval = TimeInterval(job_info.job_start_time, job_info.job_end_time)
        stream = event_manager.create_stream(request.node.name)
        attributor = Attributor.new(stream, job_info)
        for source, lines in ((ObservationSource.SYSLOG, syslog_lines), (ObservationSource.APPLOG, applog_lines)):
            context = InboundContext(
                time_interval=interval,
                source=source,
                format=ObservationFormat.ENTRY_TIMESERIES,
                timezone=timezone,
            )
            attributor.ingest(InboundObservation(context=context, lines=lines))
        return attributor.attribute()

    return _attribute


def _bad_nodes(result) -> set[str]:
    return {node for node, group in result.bad_nodes_attr.my_bad_nodes.items() if any(group.attributions.symptoms())}


def test_nvlink_burst_after_another_ranks_s3_error_is_teardown(attribute, error_time):
    """One rank fails on S3; 13 s later two peers log the NVLink burst and fail with cudaErrorContained."""
    burst_time = error_time + timedelta(seconds=13)
    syslog = [*_nvlink_burst("node-a", burst_time), *_nvlink_burst("node-b", burst_time)]
    applog = [_s3_error("node-c", error_time), _contained_error("node-a", burst_time)]

    result = attribute(syslog, applog)

    outcome = result.outcome_attr.value()
    assert outcome.outcome == "Fail User"
    assert outcome.root_cause_symptom == "S3 Exception"
    assert _bad_nodes(result) == set()
    for node in ("node-a", "node-b"):
        node_symptoms = result.bad_nodes_attr.my_bad_nodes[node].attributions
        for symptom in _NVLINK_TEARDOWN:
            assert node_symptoms._data[symptom].has_interesting()
    assert result.bad_nodes_attr.my_bad_nodes["node-a"].attributions._data["cudaErrorContained"].has_interesting()


def test_xid_45_after_a_python_exception_is_teardown(attribute, error_time):
    """An exception on one rank, then XID 45 on every node 5 s later as the job is torn down."""
    applog = [
        make_applog_entry(
            body="0: AssertionError: global_batch_size (12) must be divisible by micro_batch_size (4) * data_parallel_size (8)",
            hostname="node-c",
            timestamp_ns=_ns(error_time),
        )
    ]
    syslog = [
        make_syslog_entry(
            body="NVRM: Xid (PCI:0000:01:00): 45, pid=1234, name=python, Ch 00000010",
            node=node,
            timestamp_ns=_ns(error_time + timedelta(seconds=5)),
        )
        for node in _NODES
    ]

    result = attribute(syslog, applog)

    outcome = result.outcome_attr.value()
    assert outcome.outcome == "Fail User"
    assert outcome.root_cause_symptom == "Python Exception: AssertionError: batch size not divisible"
    # The rank that raised the exception stays bad for it; no node stays bad for XID 45.
    assert _bad_nodes(result) == {"node-c"}
    for node in _NODES:
        assert "XID-45-PREEMPTIVE_REMOVAL" not in result.bad_nodes_attr.my_bad_nodes[node].attributions


def test_nvlink_burst_without_an_application_error_is_kept(attribute, error_time):
    result = attribute(_nvlink_burst("node-a", error_time), [])

    outcome = result.outcome_attr.value()
    assert outcome.root_cause_symptom == "XID-145-MultiCategory"
    assert _bad_nodes(result) == {"node-a"}


def test_nvlink_burst_long_after_the_application_error_is_kept(attribute, error_time):
    burst_time = error_time + timedelta(minutes=6)

    result = attribute(_nvlink_burst("node-a", burst_time), [_s3_error("node-c", error_time)])

    assert result.outcome_attr.value().root_cause_symptom == "XID-145-MultiCategory"
    assert _bad_nodes(result) == {"node-a"}


def test_application_error_on_the_node_with_the_burst_is_not_its_cause(attribute, error_time):
    """An error logged with the burst on its own node may be reporting a real fault, so the XIDs stay."""
    applog = [_s3_error("node-a", error_time + timedelta(milliseconds=500))]

    result = attribute(_nvlink_burst("node-a", error_time), applog)

    assert result.outcome_attr.value().root_cause_symptom == "XID-145-MultiCategory"
    assert _bad_nodes(result) == {"node-a"}


def test_other_xid_145_statuses_after_an_application_error_are_kept(attribute, error_time):
    """XID 145 RLW_REMAP status 0x40 is a hardware fault, whatever came before it."""
    syslog = [_xid_145("node-a", error_time + timedelta(seconds=13), "0x04080004", "0x00000040")]

    result = attribute(syslog, [_s3_error("node-c", error_time)])

    outcome = result.outcome_attr.value()
    assert outcome.outcome == "Fail InfraHW"
    assert outcome.root_cause_symptom == "XID-145-InfraHW"
    assert _bad_nodes(result) == {"node-a"}
