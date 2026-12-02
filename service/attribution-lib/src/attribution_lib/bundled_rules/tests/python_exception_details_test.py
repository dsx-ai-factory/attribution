# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Retain exception summaries as evidence for the generic Python fallback."""

from datetime import timedelta

import pytest

from attribution_lib import core
from attribution_lib.attributor import Attributor
from attribution_lib.bundled_rules.common.python_tracebacks import PYTHON_EXCEPTION_EVENT
from attribution_lib.bundled_rules.tests._shared import default_job_info
from attribution_lib.checkpoint_backends import MemoryCheckpointBackend
from attribution_lib.decision_trace import build_decision_graph
from attribution_lib.decision_trace_recorder import DecisionRecorder
from attribution_lib.event_helpers import query_events_with_source
from attribution_lib.observation.inbound import Context, Format, Observation, TimeInterval
from attribution_lib.observation.inbound import Source as ObservationSource
from test_support.helpers import line_entries


@pytest.fixture
def attribute_logs(attribution_test_builder):
    """Attribute synthetic logs without an application-specific error rule."""

    def _attribute(lines, *, declared_node=None, declared_nodes=None, timestamp_ns=None):
        job = default_job_info(nodes=["node01", "node02"], ranks_per_node=2, exit_code_signal=None)
        entries = line_entries(lines)
        if declared_node is not None:
            for entry in entries:
                entry["resources"] = [{"kind": "node", "hostname": declared_node}]
        if declared_nodes is not None:
            for entry, node in zip(entries, declared_nodes, strict=True):
                entry["resources"] = [{"kind": "node", "hostname": node}]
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
    "prefix", ["", "0: ", "[rank0]: ", "[rank 0]: ", "[rank: 0]: ", "[default0]: ", "[default0]:[rank0]: "]
)
@pytest.mark.parametrize(
    "error",
    [
        "ValueError: invalid batch shape",
        "custom.errors.TrainingException: bad batch",
        "subprocess.TimeoutExpired: command timed out",
        "__main__.TrainingAbort: invalid batch",
        "TrainingAbort",
        r"KeyError: 'first\nsecond'",
        r"KeyError: 'can\'t find key'",
    ],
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


@pytest.mark.parametrize(
    ("worker", "other_worker"),
    [
        ("[default0]: ", "[default1]: "),
        ("0: [default0]: ", "1: [default0]: "),
        ("0: [rank0]: ", "1: [rank0]: "),
    ],
)
def test_interleaved_worker_labels_do_not_supply_another_workers_summary(
    attribute_logs, worker, other_worker
):
    result, _ = attribute_logs(
        [
            worker + '  File "/app/train.py", line 20, in train',
            other_worker + "ValueError: unrelated input",
            worker + "RuntimeError: training aborted",
        ],
        declared_node="node01",
    )

    assert result.outcome_attr.one_source().datum == worker + "RuntimeError: training aborted"
    assert result.outcome_attr.one_source().line_num == 3


def test_unlabelled_multinode_traceback_retains_summary(attribute_logs):
    result, _ = attribute_logs(['  File "/app/train.py", line 20, in train', "ValueError: invalid batch"])

    assert result.outcome_attr.one_source().datum == "ValueError: invalid batch"
    assert result.outcome_attr.one_source().line_num == 2


def test_same_local_rank_on_different_declared_nodes_does_not_supply_summary(attribute_logs):
    result, _ = attribute_logs(
        [
            '[default0]:   File "/app/train.py", line 20, in train',
            "[default0]: ValueError: unrelated input",
            "[default0]: RuntimeError: training aborted",
        ],
        declared_nodes=["node01", "node02", "node01"],
    )

    source = result.outcome_attr.one_source()
    assert source.datum == "[default0]: RuntimeError: training aborted"
    assert {node.hostname for node in source.resources} == {"node01"}


def test_escaped_prompt_containing_traceback_text_stays_filtered(attribute_logs):
    result, _ = attribute_logs([r'0: input prompt: File "/app/train.py", line 20\nValueError: example'])

    assert "Python Exception" not in result.symptoms


def test_escaped_exception_does_not_bypass_other_exclusions(attribute_logs):
    result, _ = attribute_logs(
        ['0:   File "/app/train.py", line 20, in train', r"0: ValueError: NCCL INFO example\ntext"]
    )

    assert result.outcome_attr.one_source().datum == ""


@pytest.mark.parametrize("prefix", ["", "0: ", "[default0]: ", "[rank0]: "])
@pytest.mark.parametrize("code", ["    missing.Error", "    TrainingAbort", "    pass"])
def test_indented_source_code_is_not_an_exception_summary(attribute_logs, prefix, code):
    result, _ = attribute_logs(
        [
            prefix + '  File "/app/train.py", line 20, in train',
            prefix + code,
            prefix + "NameError: name 'missing' is not defined",
        ],
        declared_node="node01",
    )

    assert result.outcome_attr.one_source().datum == prefix + "NameError: name 'missing' is not defined"
    assert result.outcome_attr.one_source().line_num == 3


def test_complete_traceback_does_not_keep_consuming_unrelated_lines(attribute_logs, caplog):
    result, _ = attribute_logs(
        [
            '0:   File "/app/train.py", line 20, in train',
            "0: ValueError: invalid batch",
            *["0: WARNING: cleanup continues"] * 101,
        ]
    )

    assert result.outcome_attr.one_source().datum == "0: ValueError: invalid batch"
    assert not any("PythonExceptionSummary" in record.message for record in caplog.records)


@pytest.fixture
def batch_logs(event_manager):
    """Run cached and cold attribution with the same job and close owned managers."""
    job = default_job_info(nodes=["node01", "node02"], ranks_per_node=2, exit_code_signal=None)
    context = Context(
        time_interval=TimeInterval(job.job_start_time, job.job_start_time + timedelta(hours=1)),
        source=ObservationSource.APPLOG,
        format=Format.ENTRY_TIMESERIES,
        timezone=job.timezone,
    )
    managers = set()

    def _attribute(lines, backend):
        attributor = Attributor.new(event_manager.create_stream(str(job.id)), job)
        attributor.ingest_batch([Observation(context, line_entries(lines))], backend)
        managers.add(attributor.event_stream.mgr)
        result = attributor.attribute(backend)
        stream = attributor.event_stream
        event_type = stream.mgr.types.get_id(PYTHON_EXCEPTION_EVENT)
        summaries = [
            source
            for _, _, _, source in query_events_with_source(stream, event_type, order_by="e.line_num ASC")
        ]
        return result.outcome_attr.one_source(), summaries

    yield _attribute
    for manager in managers:
        if manager is not event_manager:
            manager.close()


@pytest.mark.parametrize("cached_count", [119, 120, 121])
def test_cached_traceback_keeps_summary_and_original_line_number(batch_logs, cached_count):
    lines = [
        *["0: padding"] * 119,
        '0:   File "/app/train.py", line 20, in train',
        "0: ValueError: invalid batch",
    ]
    backend = MemoryCheckpointBackend()
    batch_logs(lines[:cached_count], backend)

    cached, summaries = batch_logs(lines, backend)
    cold, _ = batch_logs(lines, MemoryCheckpointBackend())

    assert cached.datum == cold.datum == "0: ValueError: invalid batch"
    assert cached.line_num == cold.line_num == 121
    assert len(summaries) == 1


def test_cached_chained_traceback_replaces_earlier_summary(batch_logs):
    initial = ['0:   File "/app/train.py", line 20, in read_batch', "0: ValueError: invalid batch"]
    lines = [
        *initial,
        "0: During handling of the above exception, another exception occurred:",
        '0:   File "/app/train.py", line 30, in train',
        "0: RuntimeError: training aborted",
    ]
    backend = MemoryCheckpointBackend()
    batch_logs(initial, backend)

    cached, summaries = batch_logs(lines, backend)
    cold, cold_summaries = batch_logs(lines, MemoryCheckpointBackend())

    assert cached.datum == cold.datum == "0: RuntimeError: training aborted"
    assert cached.line_num == cold.line_num == 5
    assert len(summaries) == len(cold_summaries) == 2
    assert [(source.datum, source.line_num) for source in summaries] == [
        ("0: ValueError: invalid batch", 2),
        ("0: RuntimeError: training aborted", 5),
    ]
