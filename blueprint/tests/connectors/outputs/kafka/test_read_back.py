# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Read-back of acknowledged results from the Kafka output's topic, using native consumer semantics."""

import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import pytest

from attribution_blueprint.connectors.outputs.kafka import KafkaOutput, KafkaOutputError, KafkaReadBack, _build
from attribution_blueprint.connectors.outputs.kafka.connector import EVENT_TYPE
from attribution_blueprint.connectors.outputs.kafka.readback import KafkaReadBackError
from attribution_blueprint.readback import ReadBack
from attribution_blueprint.reporting import RecordLog, ReportingSettings

WRITTEN_AT = datetime(2026, 11, 1, 12, tzinfo=UTC)
# The acknowledgement less the 30 s delivery timeout and a minute for clock differences.
SINCE_MS = int(datetime(2026, 11, 1, 11, 58, 30, tzinfo=UTC).timestamp() * 1000)


@dataclass
class FakeTopicPartition:
    topic: str
    partition: int
    offset: int
    error: object = None


class FakeError:
    def __init__(self, name):
        self._name = name

    def name(self):
        return self._name

    def __str__(self):
        return self._name


class FakeMessage:
    def __init__(self, partition, value=None, error=None):
        self._partition, self._value, self._error = partition, value, error

    def partition(self):
        return self._partition

    def value(self):
        return self._value

    def error(self):
        return self._error


class FakeConsumer:
    """Serve each partition from its offset for the lookup time, then its end; record every call."""

    def __init__(self, partitions, *, starts=None, eof=True, topic_error=None):
        self.partitions = partitions
        self.starts = starts or dict.fromkeys(partitions, 0)
        self.eof = eof
        self.topic_error = topic_error
        self.asked = []
        self.assigned = None
        self.queue = []
        self.closed = False

    def list_topics(self, topic, timeout):
        metadata = type("Topic", (), {"error": self.topic_error, "partitions": dict.fromkeys(self.partitions)})
        return type("Metadata", (), {"topics": {topic: metadata}})

    def offsets_for_times(self, partitions, timeout):
        self.asked = partitions
        return [FakeTopicPartition(tp.topic, tp.partition, self.starts[tp.partition]) for tp in partitions]

    def assign(self, partitions):
        self.assigned = [(tp.partition, tp.offset) for tp in partitions]
        for tp in partitions:
            self.queue += [FakeMessage(tp.partition, value) for value in self.partitions[tp.partition][tp.offset :]]
            if self.eof:
                self.queue.append(FakeMessage(tp.partition, error=FakeError("_PARTITION_EOF")))

    def poll(self, timeout):
        return self.queue.pop(0) if self.queue else None

    def close(self):
        self.closed = True


def _result(job_id="101", *, attempt_id="2", scheduler="slurm", produced=WRITTEN_AT, event_type=EVENT_TYPE) -> bytes:
    data = {"job_id": job_id, "attempt_id": attempt_id, "scheduler": scheduler, "result": {}}
    time = produced.isoformat().replace("+00:00", "Z")
    return json.dumps({"type": event_type, "time": time, "data": data}).encode()


def _reader(consumer, **limits) -> KafkaReadBack:
    return KafkaReadBack(
        consumer_factory=lambda: consumer,
        topic_partition=FakeTopicPartition,
        topic="results",
        event_type=EVENT_TYPE,
        delivery_timeout_seconds=30.0,
        **limits,
    )


def _read_back(consumer, job_id="101", attempt_id="2", scheduler="slurm", **limits) -> str:
    return _reader(consumer, **limits).read_back(job_id, attempt_id, scheduler, WRITTEN_AT)


def test_a_result_produced_for_the_attempt_is_verified():
    consumer = FakeConsumer({0: [_result("other")], 1: [_result()]})
    assert _read_back(consumer) == "verified"
    assert consumer.closed


def test_each_partition_is_read_from_the_lookup_window_and_empty_ones_are_skipped():
    consumer = FakeConsumer({0: [b"old", _result()], 1: [b"old"]}, starts={0: 1, 1: -1})
    assert _read_back(consumer) == "verified"
    assert [(tp.partition, tp.offset) for tp in consumer.asked] == [(0, SINCE_MS), (1, SINCE_MS)]
    assert consumer.assigned == [(0, 1)]


def test_a_topic_without_the_attempt_reports_not_found():
    consumer = FakeConsumer({0: [_result("other"), _result(attempt_id="3"), _result(scheduler="kueue")]})
    assert _read_back(consumer) == "not_found"
    assert consumer.closed


def test_a_topic_with_nothing_written_since_the_window_reports_not_found_without_reading():
    consumer = FakeConsumer({0: [_result()]}, starts={0: -1})
    assert _read_back(consumer) == "not_found"
    assert consumer.assigned is None


def test_only_an_older_result_for_the_attempt_reports_mismatch():
    older = WRITTEN_AT - timedelta(minutes=2)
    consumer = FakeConsumer({0: [_result(produced=older)]})
    assert _read_back(consumer) == "mismatch"


@pytest.mark.parametrize(
    "event_attempt,event_scheduler,attempt_id,scheduler",
    [("0", None, "", ""), ("0", "slurm", "0", "slurm"), ("", "slurm", "", "slurm")],
    ids=["missing-attempt-and-scheduler", "attempt-zero", "empty-attempt"],
)
def test_a_missing_attempt_or_scheduler_matches_as_the_output_writes_it(
    event_attempt, event_scheduler, attempt_id, scheduler
):
    consumer = FakeConsumer({0: [_result(attempt_id=event_attempt, scheduler=event_scheduler)]})
    assert _read_back(consumer, attempt_id=attempt_id, scheduler=scheduler) == "verified"


@pytest.mark.parametrize(
    "value",
    [None, b"not json", b"[]", _result(event_type="other.type"), b'{"type": "' + EVENT_TYPE.encode() + b'"}'],
    ids=["tombstone", "not-json", "not-an-object", "other-event-type", "no-time-or-data"],
)
def test_messages_that_are_not_results_of_this_output_are_skipped(value):
    consumer = FakeConsumer({0: [value, _result()]})
    assert _read_back(consumer) == "verified"


def test_a_scan_past_its_message_limit_fails_instead_of_reporting_not_found():
    consumer = FakeConsumer({0: [_result("other")] * 5})
    with pytest.raises(KafkaReadBackError, match="read 2 messages"):
        _read_back(consumer, max_messages=2)
    assert consumer.closed


def test_a_scan_that_reads_to_the_end_at_its_message_limit_completes():
    consumer = FakeConsumer({0: [_result("other")] * 2})
    assert _read_back(consumer, max_messages=2) == "not_found"


def test_a_scan_that_never_reaches_the_end_fails_after_its_time_limit():
    consumer = FakeConsumer({0: [_result("other")]}, eof=False)
    with pytest.raises(KafkaReadBackError, match="did not reach the end"):
        _read_back(consumer, timeout_seconds=0.05)
    assert consumer.closed


def test_an_unavailable_topic_fails_the_lookup_and_closes_the_consumer():
    consumer = FakeConsumer({0: []}, topic_error="UNKNOWN_TOPIC_OR_PART")
    with pytest.raises(KafkaReadBackError, match="cannot read topic results: UNKNOWN_TOPIC_OR_PART"):
        _read_back(consumer)
    assert consumer.closed


def test_a_consumer_error_fails_the_lookup_and_closes_the_consumer():
    consumer = FakeConsumer({0: [_result("other")]}, eof=False)
    consumer.queue = [FakeMessage(0, error=FakeError("_TRANSPORT"))]
    with pytest.raises(KafkaReadBackError, match="consumer error: _TRANSPORT"):
        _read_back(consumer)
    assert consumer.closed


def test_an_output_without_a_reader_cannot_read_back():
    output = KafkaOutput(producer=object(), topic="results")
    with pytest.raises(KafkaOutputError, match="no read-back consumer"):
        output.read_back("101", "2", "slurm", WRITTEN_AT)


def _records(tmp_path, consumer) -> tuple[dict, list]:
    delivery = {
        "kind": "delivery",
        "source": "report",
        "status": "acknowledged",
        "installation_id": "site-a",
        "destination": "events",
        "observed_at": "2026-11-01T12:00:00.000Z",
        "execution": {"context_id": "ctx-1", "job_id": "101", "attempt_id": "2", "scheduler": "slurm"},
    }
    log_path = tmp_path / "probes.jsonl"
    log = RecordLog(str(log_path))
    output = KafkaOutput(producer=object(), topic="results", reader=_reader(consumer))
    results = ReadBack(ReportingSettings("site-a"), {"events": output}, log).run([delivery])
    log.close()
    return results, [json.loads(line) for line in log_path.read_text().splitlines()] if log_path.exists() else []


def test_the_read_back_reports_a_verified_kafka_result_as_a_probe_record(tmp_path):
    results, (probe,) = _records(tmp_path, FakeConsumer({0: [_result()]}))
    assert results == {"verified": 1}
    assert (probe["source"], probe["status"], probe["destination"]) == ("probe", "verified", "events")


def test_a_kafka_lookup_that_fails_is_counted_as_an_error_without_a_record(tmp_path):
    results, probes = _records(tmp_path, FakeConsumer({0: [_result("other")]}, eof=False))
    assert results == {"error": 1} and probes == []


def test_the_builder_opens_a_read_only_consumer_in_a_new_group_for_each_lookup(mocker, monkeypatch):
    native = pytest.importorskip("confluent_kafka")
    mocker.patch.object(native, "Producer")
    consumers = [FakeConsumer({0: []}), FakeConsumer({0: []})]
    factory = mocker.patch.object(native, "Consumer", side_effect=consumers)
    monkeypatch.setenv("TEST_KAFKA_USER", "example-user")
    monkeypatch.setenv("TEST_KAFKA_PASSWORD", "example-password")
    output = _build(
        {
            "bootstrap_servers": "localhost:9092",
            "topic": "results",
            "security_protocol": "SASL_SSL",
            "sasl_mechanism": "SCRAM-SHA-512",
            "sasl_username_env": "TEST_KAFKA_USER",
            "sasl_password_env": "TEST_KAFKA_PASSWORD",
        },
        {},
    )
    factory.assert_not_called()
    assert [output.read_back("101", "2", "slurm", WRITTEN_AT) for _ in consumers] == ["not_found", "not_found"]
    first, second = (call.args[0] for call in factory.call_args_list)
    groups = {first.pop("group.id"), second.pop("group.id")}
    assert len(groups) == 2 and all(group.startswith("attribution-read-back-") for group in groups)
    assert (
        first
        == second
        == {
            "bootstrap.servers": "localhost:9092",
            "enable.auto.commit": False,
            "enable.auto.offset.store": False,
            "enable.partition.eof": True,
            "security.protocol": "SASL_SSL",
            "sasl.mechanism": "SCRAM-SHA-512",
            "sasl.username": "example-user",
            "sasl.password": "example-password",
        }
    )
    assert all(consumer.closed for consumer in consumers)
