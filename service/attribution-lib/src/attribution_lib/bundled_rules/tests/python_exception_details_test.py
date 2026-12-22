# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Retain exception summaries as evidence for the generic Python fallback."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from functools import partial
from zoneinfo import ZoneInfo

import pytest

import attribution_lib
from attribution_lib import core
from attribution_lib.attributor import Attributor
from attribution_lib.bundled_rules.common.python_tracebacks import PYTHON_EXCEPTION_EVENT, summary_matches_keyword
from attribution_lib.bundled_rules.tests._shared import default_job_info
from attribution_lib.checkpoint_backends import MemoryCheckpointBackend
from attribution_lib.decision_trace import build_decision_graph
from attribution_lib.decision_trace_recorder import DecisionRecorder
from attribution_lib.event_helpers import query_events_with_source
from attribution_lib.ingest_summary import DropReason, IngestSummary
from attribution_lib.job_info import JobInfoBuilder
from attribution_lib.observation.inbound import Context, Format, Observation, TimeInterval
from attribution_lib.observation.inbound import Source as ObservationSource
from attribution_lib.resources import Node, Replica, ResourceSet
from attribution_lib.rule_types.definitions import RefinerContext
from attribution_lib.rules_engine import process_observation_source
from attribution_lib.sources import SourceSet, SymptomSet
from test_support.helpers import line_entries


@pytest.fixture
def attribute_logs(attribution_test_builder):
    """Attribute synthetic logs without an application-specific error rule."""

    def _attribute(lines, *, declared_node=None, declared_nodes=None, declared_replicas=None, timestamp_ns=None):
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
        if declared_replicas is not None:
            for entry, replica in zip(entries, declared_replicas, strict=True):
                entry.setdefault("resources", []).append({"kind": "replica", "name": replica})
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
            prefix + "    raise " + error.split(":", 1)[0] + "('invalid batch shape')",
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


@pytest.mark.parametrize("tail", [[], ["0: handled ValueError: bad input"], ["0:     raise ValueError('bad input')"]])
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
def test_interleaved_worker_labels_do_not_supply_another_workers_summary(attribute_logs, worker, other_worker):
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


@pytest.mark.parametrize("label", ["input prompt", "prompt", "Prompt", "INFO", "srun"])
def test_escaped_prompt_containing_traceback_text_stays_filtered(attribute_logs, label):
    result, _ = attribute_logs([label + r': File "/app/train.py", line 20\nValueError: example'])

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

    def _attribute(lines, backend, *, additional_logs=(), observation_times=()):
        attributor = Attributor.new(event_manager.create_stream(str(job.id)), job)
        observations = []
        for index, log in enumerate([lines, *additional_logs]):
            entries = line_entries(log)
            if observation_times:
                for entry in entries:
                    entry["ts"] = observation_times[index]
            observations.append(Observation(context, entries))
        attributor.ingest_batch(observations, backend)
        managers.add(attributor.event_stream.mgr)
        result = attributor.attribute(backend)
        stream = attributor.event_stream
        event_type = stream.mgr.types.get_id(PYTHON_EXCEPTION_EVENT)
        summaries = [
            source for _, _, _, source in query_events_with_source(stream, event_type, order_by="e.line_num ASC")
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


@pytest.mark.parametrize(
    "noise",
    [
        "WARNING:root:retrying",
        "INFO: still running",
        "srun: error: task exited",
        "progress",
        "prompt: example",
        "Loss: 0.5",
        "Epoch: 12",
        "Finished",
    ],
)
@pytest.mark.parametrize("complete", [False, True])
def test_log_messages_do_not_complete_a_traceback(attribute_logs, noise, complete):
    lines = ['0:   File "/app/train.py", line 20, in train', "0: " + noise]
    if complete:
        lines.append("0: ValueError: invalid batch")
    result, _ = attribute_logs(lines)
    assert result.outcome_attr.one_source().datum == ("0: ValueError: invalid batch" if complete else "")


def test_pods_on_same_node_do_not_share_pending_tracebacks(attribute_logs):
    result, _ = attribute_logs(
        ['  File "/app/train.py", line 20, in train', "ValueError: unrelated pod", "RuntimeError: training aborted"],
        declared_node="node01",
        declared_replicas=["trainer-a", "trainer-b", "trainer-a"],
    )
    assert result.outcome_attr.one_source().datum == "RuntimeError: training aborted"


@pytest.mark.parametrize("error", ["Warning: training interrupted", "StopIteration", "BaseExceptionGroup: failures"])
def test_builtin_exception_names_without_error_suffix(attribute_logs, error):
    result, _ = attribute_logs(['0:   File "/app/train.py", line 20, in train', "0: " + error])
    assert result.outcome_attr.one_source().datum == "0: " + error


@pytest.mark.parametrize("other_producer", ["same", "rank", "node", "replica"])
@pytest.mark.parametrize("complete", [False, True])
def test_ingestion_selects_summary_for_latest_traceback(attribute_logs, other_producer, complete):
    prefix = "1: " if other_producer == "rank" else "0: "
    lines = [
        '0:   File "/app/train.py", line 10, in previous',
        "0: ValueError: handled input",
        prefix + '  File "/app/train.py", line 20, in train',
    ]
    if complete:
        lines.append(prefix + "RuntimeError: training aborted")
    result, _ = attribute_logs(
        lines,
        declared_nodes=["node01", "node01"] + ["node02" if other_producer == "node" else "node01"] * (len(lines) - 2),
        declared_replicas=["trainer-a", "trainer-a"]
        + ["trainer-b" if other_producer == "replica" else "trainer-a"] * (len(lines) - 2),
    )
    assert result.outcome_attr.one_source().datum == (prefix + "RuntimeError: training aborted" if complete else "")


def test_ingestion_uses_latest_frame_with_interleaved_completions(attribute_logs):
    result, _ = attribute_logs(
        [
            '0:   File "/app/train.py", line 10, in previous',
            '1:   File "/app/train.py", line 20, in train',
            "1: RuntimeError: training aborted",
            "0: ValueError: previous input",
        ]
    )
    assert result.outcome_attr.one_source().datum == "1: RuntimeError: training aborted"


def test_later_observation_with_incomplete_traceback_keeps_fallback(batch_logs):
    first = ['0:   File "/app/train.py", line 10, in previous', "0: ValueError: handled input"]
    last = ['0:   File "/app/train.py", line 20, in train']
    backend = MemoryCheckpointBackend()
    batch_logs(first, backend)
    cached, _ = batch_logs(first, backend, additional_logs=[last])
    cold, _ = batch_logs(first, MemoryCheckpointBackend(), additional_logs=[last])
    assert cached.datum == cold.datum == ""


@pytest.mark.parametrize("unlabelled_first", [False, True])
def test_unlabelled_and_ranked_frames_do_not_share_summaries(attribute_logs, unlabelled_first):
    prefix, other_prefix = ("", "0: ") if unlabelled_first else ("0: ", "")
    result, _ = attribute_logs(
        [
            prefix + '  File "/app/train.py", line 10, in previous',
            other_prefix + '  File "/app/train.py", line 20, in train',
            prefix + "ValueError: previous input",
        ]
    )
    assert result.outcome_attr.one_source().datum == ""


@pytest.mark.parametrize("escape_raise", [False, True])
@pytest.mark.parametrize("escape_summary", [False, True])
def test_custom_exception_retains_escaped_raise_and_summary(attribute_logs, escape_raise, escape_summary):
    message = r"expected a literal \n separator"
    raised = message if escape_raise else "invalid input"
    summary = "TrainingAbort: " + (message if escape_summary else "invalid input")
    result, _ = attribute_logs(
        [
            '0:   File "/app/train.py", line 20, in train',
            "0:     raise TrainingAbort(" + repr(raised) + ")",
            "0: " + summary,
        ]
    )
    assert result.outcome_attr.one_source().datum == "0: " + summary


def test_escaped_custom_candidate_does_not_trigger_unrelated_rules(attribute_logs):
    result, _ = attribute_logs(
        ['0:   File "/app/train.py", line 20, in train', r"0: Prompt: No such file or directory\nexample"]
    )
    assert result.outcome_attr.value().root_cause_symptom == "Python Exception"
    assert result.outcome_attr.one_source().datum == ""


def test_escaped_custom_summary_without_frame_cannot_start_extraction(attribute_logs):
    result, _ = attribute_logs([r"0: TrainingAbort: No such file or directory\nexample"])
    assert "Python Exception" not in result.symptoms
    assert "No such file or directory" not in result.symptoms


def test_escaped_custom_summary_still_respects_keyword_exclusions(attribute_logs):
    result, _ = attribute_logs(
        [
            '0:   File "/app/train.py", line 20, in train',
            "0:     raise TrainingAbort('invalid input')",
            r"0: TrainingAbort: NCCL INFO example\ntext",
        ]
    )
    assert result.outcome_attr.one_source().datum == ""


@pytest.mark.parametrize("newer_first", [False, True])
def test_timestamped_observations_choose_latest_traceback_in_either_order(batch_logs, newer_first):
    old = ['0:   File "/app/train.py", line 10, in previous']
    new = ['0:   File "/app/train.py", line 20, in train', "0: RuntimeError: training aborted"]
    times = [1_704_103_260_000_000_000, 1_704_103_320_000_000_000]
    logs = [old, new]
    if newer_first:
        logs.reverse()
        times.reverse()
    source, _ = batch_logs(logs[0], MemoryCheckpointBackend(), additional_logs=[logs[1]], observation_times=times)
    assert source.datum == "0: RuntimeError: training aborted"


@pytest.mark.parametrize("newer_first", [False, True])
def test_traceback_order_across_daylight_saving_rollback(event_manager, newer_first):
    timezone = ZoneInfo("America/New_York")
    start = datetime(2024, 11, 3, 5, tzinfo=UTC).astimezone(timezone)
    end = datetime(2024, 11, 3, 8, tzinfo=UTC).astimezone(timezone)
    job = (
        JobInfoBuilder(
            id="dst-traceback",
            type="batch",
            state="FAILED",
            cluster="test",
            framework="pytorch",
            source_name="test",
            timezone=timezone,
            job_start_time=start,
            node_to_ranks={"node01": [0]},
        )
        .interest_end_time(end)
        .build()
    )
    context = Context(TimeInterval(start, end), ObservationSource.APPLOG, Format.ENTRY_TIMESERIES, timezone)
    earlier = int(datetime(2024, 11, 3, 5, 55, tzinfo=UTC).timestamp()) * 1_000_000_000
    later = int(datetime(2024, 11, 3, 6, 5, tzinfo=UTC).timestamp()) * 1_000_000_000
    observations = [
        Observation(context, [{"body": '0:   File "/app/train.py", line 10, in previous', "ts": earlier}]),
        Observation(
            context,
            [
                {"body": '0:   File "/app/train.py", line 20, in train', "ts": later},
                {"body": "0: RuntimeError: training aborted", "ts": later},
            ],
        ),
    ]
    if newer_first:
        observations.reverse()
    attributor = Attributor.new(event_manager.create_stream(str(job.id)), job)
    backend = MemoryCheckpointBackend()
    attributor.ingest_batch(observations, backend)
    source = attributor.attribute(backend).outcome_attr.one_source()
    assert source.datum == "0: RuntimeError: training aborted"
    assert source.time.timestamp() == later / 1_000_000_000


@pytest.mark.parametrize(
    "keyword_time, summary_time, expected",
    [
        pytest.param(
            datetime(2024, 11, 3, 5, 55, tzinfo=UTC),
            datetime(2024, 11, 3, 6, 5, tzinfo=UTC),
            True,
            id="later-summary-during-repeated-hour",
        ),
        pytest.param(
            datetime(2024, 11, 3, 6, 5, tzinfo=UTC),
            datetime(2024, 11, 3, 5, 55, tzinfo=UTC),
            False,
            id="earlier-summary-before-repeated-hour",
        ),
    ],
)
def test_timestamped_keyword_comparison_orders_repeated_hour_by_instant(keyword_time, summary_time, expected):
    timezone = ZoneInfo("America/New_York")
    keyword = default_job_info().source('0: File "', "raw keywords")._replace(time=keyword_time.astimezone(timezone))
    summary = keyword._replace(datum="0: RuntimeError: training aborted", time=summary_time.astimezone(timezone))

    assert summary_matches_keyword(summary, keyword) is expected


@pytest.mark.parametrize("has_frame", [False, True])
def test_ingestion_counts_escaped_continuations_only_when_consumed(attribution_test_builder, has_frame):
    lines = ['0:   File "/app/train.py", line 20, in train'] if has_frame else []
    lines.extend([r"0:     raise TrainingAbort('first\nsecond')", r"0: TrainingAbort: first\nsecond"])
    summary = IngestSummary()
    attribution_test_builder(
        job_info=default_job_info(),
        data=line_entries(lines),
        source=ObservationSource.APPLOG,
        insert_tflops_line=False,
        check_fn=partial(process_observation_source, pre_filtered=False, summary=summary),
    )
    assert summary.accepted == (3 if has_frame else 0)
    assert summary.dropped[DropReason.PRE_FILTERED] == (0 if has_frame else 2)


@pytest.mark.parametrize("changed_observation", ["first", "last"])
def test_cached_sibling_logs_preserve_all_exception_evidence(batch_logs, changed_observation):
    first = ['0:   File "/app/train.py", line 20, in train', "0: ValueError: invalid batch"]
    last = ["1: routine output"]
    backend = MemoryCheckpointBackend()
    batch_logs(first, backend, additional_logs=[last])
    if changed_observation == "first":
        first = [*first, "0: cleanup finished"]
    else:
        last = [*last, "1: cleanup finished"]
    cached, summaries = batch_logs(first, backend, additional_logs=[last])
    cold, cold_summaries = batch_logs(first, MemoryCheckpointBackend(), additional_logs=[last])
    assert cached.datum == cold.datum == "0: ValueError: invalid batch"
    assert summaries == cold_summaries
    assert len(summaries) == 1


def test_cached_changes_to_earlier_sibling_are_not_hidden_by_unchanged_last_log(batch_logs):
    first = ['0:   File "/app/train.py", line 20, in train', "0: ValueError: old input"]
    last = ["1: routine output"]
    backend = MemoryCheckpointBackend()
    batch_logs(first, backend, additional_logs=[last])
    updated = [first[0], "0: ValueError: new input"]
    cached, _ = batch_logs(updated, backend, additional_logs=[last])
    assert cached.datum == "0: ValueError: new input"


def test_removing_a_sibling_log_does_not_reuse_its_cached_summary(batch_logs):
    backend = MemoryCheckpointBackend()
    batch_logs(
        ['0:   File "/app/train.py", line 20, in train', "0: ValueError: old input"],
        backend,
        additional_logs=[["1: routine output"]],
    )
    _, summaries = batch_logs(["1: routine output"], backend)
    assert summaries == []


@pytest.mark.parametrize("mismatch", ["node", "rank", "replica", "older"])
@pytest.mark.parametrize("has_matching", [False, True])
def test_refiner_prefers_summary_matching_keyword_provenance(event_manager, mismatch, has_matching):
    job = default_job_info(nodes=["node01", "node02"], ranks_per_node=2, exit_code_signal=None)
    keyword = job.source('0: File "', "raw keywords")._replace(
        source_context=replace(job.context(), source=ObservationSource.APPLOG, format=Format.ENTRY_TIMESERIES),
        line_num=10,
        declared_node="node01",
        resources=ResourceSet([Node(hostname="node01"), Replica(name="trainer-a")]),
    )
    matching = keyword._replace(datum="0: ValueError: matching input", line_num=12)
    other = matching._replace(datum="0: ValueError: unrelated input", line_num=20)
    if mismatch == "node":
        other = other._replace(
            declared_node="node02", resources=ResourceSet([Node(hostname="node02"), Replica(name="trainer-a")])
        )
    elif mismatch == "rank":
        other = other._replace(datum="1: ValueError: unrelated input")
    elif mismatch == "replica":
        other = other._replace(resources=ResourceSet([Node(hostname="node01"), Replica(name="trainer-b")]))
    else:
        other = other._replace(line_num=5)
    stream = event_manager.create_stream(str(job.id))
    stream.register_observation_context(keyword.source_context)
    if has_matching:
        stream.add_event(PYTHON_EXCEPTION_EVENT, {}, matching)
    stream.add_event(PYTHON_EXCEPTION_EVENT, {}, other)
    keywords = SymptomSet()
    keywords.add(SourceSet.new_one('File "', keyword))
    symptoms = SymptomSet()
    context = RefinerContext(job_info=job, event_stream=stream, raw_keywords=keywords, symptoms=symptoms)
    attribution_lib.get_rules_engine().rules["PythonExceptionFromFile"].process(context)
    expected = "0: ValueError: matching input" if has_matching else '0: File "'
    assert symptoms["Python Exception"].one_source().datum == expected
