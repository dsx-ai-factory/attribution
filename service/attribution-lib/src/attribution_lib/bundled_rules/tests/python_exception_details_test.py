# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Retain exception summaries as evidence for the generic Python fallback."""

import pytest

from attribution_lib import core
from attribution_lib.bundled_rules.tests._shared import default_job_info
from attribution_lib.decision_trace import build_decision_graph
from attribution_lib.decision_trace_recorder import DecisionRecorder
from attribution_lib.observation.inbound import Source as ObservationSource
from test_support.helpers import line_entries


@pytest.fixture
def attribute_logs(attribution_test_builder):
    """Attribute synthetic logs without an application-specific error rule."""

    def _attribute(lines, *, declared_node=None, timestamp_ns=None):
        job = default_job_info(nodes=["node01", "node02"], ranks_per_node=2, exit_code_signal=None)
        entries = line_entries(lines)
        if declared_node is not None:
            for entry in entries:
                entry["resources"] = [{"kind": "node", "hostname": declared_node}]
        if timestamp_ns is not None:
            for entry in entries:
                entry["ts"] = timestamp_ns
        extracted = attribution_test_builder(
            job_info=job, data=entries, source=ObservationSource.APPLOG, insert_tflops_line=False
        )
        bad_nodes = core.calculate_bad_nodes(
            event_stream=extracted.event_stream, job_info=job, applog_in=extracted.observation_source
        )
        recorder = DecisionRecorder(job.id)
        result = core.attribute(
            event_stream=extracted.event_stream,
            job_info=job,
            bad_node_result=bad_nodes,
            extract_job_metadata_from_logfile=False,
            recorder=recorder,
        )
        return result, build_decision_graph(recorder, result)

    return _attribute


@pytest.mark.parametrize(
    "prefix", ["", "0: ", "[rank0]: ", "[rank 0]: ", "[rank: 0]: ", "[default0]:[rank0]: "]
)
@pytest.mark.parametrize(
    "error", ["ValueError: invalid batch shape", "custom.errors.TrainingException: bad batch"]
)
def test_generic_exception_reports_summary_and_original_line(attribute_logs, prefix, error):
    result, graph = attribute_logs(
        [
            prefix + "Traceback (most recent call last):",
            prefix + '  File "/app/train.py", line 20, in train',
            prefix + "    raise ValueError('invalid batch shape')",
            prefix + error,
            prefix + "worker exiting after exception",
        ],
        declared_node="node01",
    )

    outcome = result.outcome_attr.value()
    assert outcome.root_cause_symptom == "Python Exception"
    assert outcome.outcome == "Fail User"
    assert outcome.doc == "python-exception"
    source = result.outcome_attr.one_source()
    assert source.datum == prefix + error
    assert source.line_num == 4
    assert source.rule == "PythonExceptionSummary"
    assert any(node.datum == source.datum and node.line_num == 4 for node in graph.nodes)


def test_interleaved_rank_without_traceback_does_not_supply_summary(attribute_logs):
    result, _ = attribute_logs(
        [
            '0:   File "/app/train.py", line 20, in train',
            "1: ValueError: unrelated error on the same node",
            "2: ValueError: unrelated error on another node",
            "0: ValueError: invalid batch shape",
        ]
    )

    source = result.outcome_attr.one_source()
    assert source.datum == "0: ValueError: invalid batch shape"
    assert source.line_num == 4
    assert {node.hostname for node in source.resources} == {"node01"}


def test_chained_exception_reports_final_summary(attribute_logs):
    result, _ = attribute_logs(
        [
            '0:   File "/app/train.py", line 20, in read_batch',
            "0: ValueError: invalid batch shape",
            "0: During handling of the above exception, another exception occurred:",
            "0: Traceback (most recent call last):",
            '0:   File "/app/train.py", line 30, in train',
            "0: RuntimeError: training aborted",
        ]
    )

    assert result.outcome_attr.one_source().datum == "0: RuntimeError: training aborted"
    assert result.outcome_attr.one_source().line_num == 6


def test_summary_preserves_declared_timestamp_and_node(attribute_logs):
    result, _ = attribute_logs(
        ['  File "/app/train.py", line 20, in train', "ValueError: invalid batch shape"],
        declared_node="node02",
        timestamp_ns=1_704_103_260_000_000_000,
    )

    source = result.outcome_attr.one_source()
    assert source.datum == "ValueError: invalid batch shape"
    assert source.time.timestamp() == 1_704_103_260
    assert {node.hostname for node in source.resources} == {"node02"}


@pytest.mark.parametrize(
    "tail", [[], ["0: handled ValueError: bad input"], ["0:     raise ValueError('bad input')"]]
)
def test_incomplete_traceback_keeps_keyword_fallback(attribute_logs, tail):
    frame = '0:   File "/app/train.py", line 20, in train'
    result, _ = attribute_logs([frame, *tail])

    assert result.outcome_attr.value().root_cause_symptom == "Python Exception"
    assert result.outcome_attr.one_source().datum == ""


def test_exception_summary_without_traceback_does_not_create_failure(attribute_logs):
    result, _ = attribute_logs(["0: ValueError: invalid batch shape"])

    assert "Python Exception" not in result.symptoms


def test_specific_exception_retains_priority(attribute_logs):
    result, _ = attribute_logs(
        [
            '0:   File "/app/train.py", line 20, in load_checkpoint',
            "0: FileNotFoundError: [Errno 2] No such file or directory: '/data/checkpoint.pt'",
        ]
    )

    assert result.outcome_attr.value().root_cause_symptom == "No such file or directory"
    assert "Python Exception" not in result.symptoms
