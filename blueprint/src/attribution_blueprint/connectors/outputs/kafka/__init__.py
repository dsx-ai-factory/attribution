# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Register the optional Kafka result sink with the output framework."""

import math
from collections.abc import Callable
from uuid import uuid4

from attribution_blueprint import mca_registry as _registry
from attribution_blueprint.connectors.kafka_client import SECURITY_SCHEMA_KEYS, security_config
from attribution_blueprint.connectors.outputs.kafka.connector import (
    DEFAULT_MAX_MESSAGE_BYTES,
    EVENT_SOURCE,
    EVENT_TYPE,
    KafkaOutput,
    KafkaOutputError,
    _validate_options,
)
from attribution_blueprint.connectors.outputs.kafka.readback import KafkaConsumer, KafkaReadBack
from attribution_blueprint.exceptions import MCAError
from attribution_blueprint.mca_registry import _PARAM


def _output_options(spec: dict) -> dict:
    """Coerce and validate sink options before creating a native client."""
    from attribution_blueprint.mca import _coerce_float, _coerce_int

    missing = [key for key in ("bootstrap_servers", "topic") if not spec.get(key)]
    if missing:
        raise MCAError(f"output.kafka missing required keys: {missing}")
    if isinstance(spec.get("delivery_timeout_seconds"), bool):
        raise MCAError("output.kafka.delivery_timeout_seconds must be finite and positive")
    options = {
        "topic": spec["topic"],
        "event_type": spec.get("event_type", EVENT_TYPE),
        "source": spec.get("source", EVENT_SOURCE),
        "cluster": spec.get("cluster"),
        "max_message_bytes": _coerce_int(
            spec.get("max_message_bytes", DEFAULT_MAX_MESSAGE_BYTES), "output.kafka.max_message_bytes"
        ),
        "delivery_timeout_seconds": _coerce_float(
            spec.get("delivery_timeout_seconds", 30.0), "output.kafka.delivery_timeout_seconds"
        ),
    }
    try:
        _validate_options(
            options["topic"],
            options["event_type"],
            options["source"],
            options["max_message_bytes"],
            options["delivery_timeout_seconds"],
        )
    except ValueError as exc:
        raise MCAError(str(exc)) from exc
    return options


def _read_back_consumers(
    consumer: Callable[[dict], KafkaConsumer], spec: dict, security: dict
) -> Callable[[], KafkaConsumer]:
    """Open read-only consumers on the output's brokers with its credentials, each in a group of its own.

    A lookup assigns partitions at explicit offsets and never commits, so the group is never joined or stored.
    """
    config = {
        "bootstrap.servers": str(spec["bootstrap_servers"]),
        "enable.auto.commit": False,
        "enable.auto.offset.store": False,
        "enable.partition.eof": True,
        **security,
    }
    return lambda: consumer({**config, "group.id": f"attribution-read-back-{uuid4().hex}"})


def _build(spec: dict, ctx: dict) -> KafkaOutput:
    """Construct an idempotent native producer and a read-back reader, importing the optional extra on use."""
    options = _output_options(spec)
    security = security_config(spec, "output.kafka")
    config = {
        "bootstrap.servers": str(spec["bootstrap_servers"]),
        "acks": "all",
        "enable.idempotence": True,
        "message.timeout.ms": math.ceil(options["delivery_timeout_seconds"] * 1000),
        # Blueprint checks the event cap before enqueueing. Keep the native
        # 1 MB default unless the configured event limit requires more.
        "message.max.bytes": max(1_000_000, options["max_message_bytes"]),
        **security,
    }
    try:
        from confluent_kafka import Consumer, KafkaException, Producer, TopicPartition
    except ImportError as exc:
        raise MCAError("output.kafka requires the kafka extra: install nvidia-attribution-blueprint[kafka]") from exc
    try:
        reader = KafkaReadBack(
            consumer_factory=_read_back_consumers(Consumer, spec, security),
            topic_partition=TopicPartition,
            topic=options["topic"],
            event_type=options["event_type"],
            delivery_timeout_seconds=options["delivery_timeout_seconds"],
        )
        return KafkaOutput(producer=Producer(config), reader=reader, **options)
    except KafkaException as exc:
        raise MCAError(f"output.kafka invalid producer configuration: {exc}") from exc


_registry.register_component(
    framework="output",
    name="kafka",
    schema=dict.fromkeys(
        (
            "bootstrap_servers",
            "topic",
            "event_type",
            "source",
            "cluster",
            "max_message_bytes",
            "delivery_timeout_seconds",
            *SECURITY_SCHEMA_KEYS,
        ),
        _PARAM,
    ),
    build=_build,
)

__all__ = ["KafkaOutput", "KafkaOutputError", "KafkaReadBack"]
