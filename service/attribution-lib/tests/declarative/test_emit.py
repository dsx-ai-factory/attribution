# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import pytest

from attribution_lib.declarative.emit import LoadError, compile_element, compile_leaf
from attribution_lib.resources.resource_set import AllJobResources
from attribution_lib.rule_types.definitions import RuleContext
from attribution_lib.sources import Source
from attribution_lib.utils import hostname_mapping


def _ctx(node="node01"):
    return RuleContext(job_info=None, hostname=node)


def _src(dummy_ctx):
    return Source(
        source_context=dummy_ctx,
        line_num=1,
        datum="whatever",
        time=None,
        resources=AllJobResources,
        rule=None,
    )


def test_compile_bad_node_literal_symptom(dummy_ctx):
    proc = compile_leaf({"type": "bad_node", "symptom": "GspRmAlloc failed"}, rule_name="r")
    events = proc({}, "node01", _src(dummy_ctx), _ctx())
    assert len(events) == 1
    assert events[0].type == "Attribution.node.bad"
    assert events[0].payload["symptom"] == "GspRmAlloc failed"
    assert events[0].payload["node"] == "node01"


def test_compile_interesting_node_literal_symptom(dummy_ctx):
    proc = compile_leaf({"type": "interesting_node", "symptom": "slow link"}, rule_name="r")
    events = proc({}, "node02", _src(dummy_ctx), _ctx())
    assert len(events) == 1
    assert events[0].type == "Attribution.node.interesting"
    assert events[0].payload["symptom"] == "slow link"
    assert events[0].payload["node"] == "node02"


def test_compile_generic_event_literal_payload(dummy_ctx):
    proc = compile_leaf(
        {"type": "generic_event", "event_type": "Some.event", "payload": {"k": "v"}},
        rule_name="r",
    )
    events = proc({}, "node01", _src(dummy_ctx), _ctx())
    assert len(events) == 1
    assert events[0].type == "Some.event"
    assert events[0].payload == {"k": "v"}


def test_compile_non_leaf_type_raises():
    with pytest.raises(LoadError):
        compile_leaf({"type": "all_of", "emits": []}, rule_name="r")


def test_compile_bad_node_templated_symptom(dummy_ctx):
    proc = compile_leaf({"type": "bad_node", "symptom": "SXID-{sxid}"}, rule_name="r")
    events = proc({"sxid": "79"}, "node01", _src(dummy_ctx), _ctx())
    assert events[0].payload["symptom"] == "SXID-79"


def test_compile_generic_event_templated_payload(dummy_ctx):
    proc = compile_leaf(
        {"type": "generic_event", "event_type": "Some.event", "payload": {"{k}": "v-{sxid}"}},
        rule_name="r",
    )
    events = proc({"k": "key", "sxid": "79"}, "node01", _src(dummy_ctx), _ctx())
    assert events[0].payload == {"key": "v-79"}


def test_derived_rule_credits_explicit_slug(dummy_ctx):
    proc = compile_leaf(
        {"type": "bad_node", "symptom": "boom", "derived_rule": "some-slug"},
        rule_name="r",
    )
    events = proc({}, "node01", _src(dummy_ctx), _ctx())
    assert events[0].source.rule == "some-slug"


def test_no_derived_rule_leaves_source_rule_unset(dummy_ctx):
    # Without derived_rule the closure leaves source.rule unset so
    # ExtractorRule.process later fills in the stanza name.
    proc = compile_leaf({"type": "bad_node", "symptom": "boom"}, rule_name="r")
    events = proc({}, "node01", _src(dummy_ctx), _ctx())
    assert not events[0].source.rule


def test_derived_rule_credits_generic_event(dummy_ctx):
    proc = compile_leaf(
        {"type": "generic_event", "event_type": "Some.event", "payload": {"k": "v"}, "derived_rule": "some-slug"},
        rule_name="r",
    )
    events = proc({}, "node01", _src(dummy_ctx), _ctx())
    assert events[0].source.rule == "some-slug"


def test_when_gates_emit(dummy_ctx):
    proc = compile_leaf(
        {"type": "interesting_node", "symptom": "hot", "when": "float(value) > 50.0"},
        rule_name="r",
    )
    src = _src(dummy_ctx)
    assert proc({"value": "60"}, "n", src, _ctx()) != []
    assert proc({"value": "10"}, "n", src, _ctx()) == []


@pytest.mark.parametrize("arm", ["branches", "events", "default"])
def test_leaf_rejects_combinator_arms(arm):
    with pytest.raises(LoadError, match="no arms"):
        compile_element({"type": "bad_node", "symptom": "x", arm: []}, rule_name="r")


def test_compile_element_rejects_unknown_type():
    with pytest.raises(LoadError, match="not supported"):
        compile_element({"type": "unknown"}, rule_name="r")


def test_generic_event_when_can_gate(dummy_ctx):
    proc = compile_leaf({"type": "generic_event", "event_type": "x", "when": "enabled"}, rule_name="r")
    assert proc({"enabled": False}, "node", _src(dummy_ctx), _ctx()) == []


@pytest.mark.parametrize(
    ("mapping", "expected"),
    [
        pytest.param({"192.0.2.24": "gpu-n02"}, "gpu-n02", id="mapped-job-node"),
        pytest.param({"192.0.2.24": "gpu-n09"}, None, id="node-outside-job"),
        pytest.param({}, None, id="unmapped"),
    ],
)
def test_node_from_ip_names_the_job_node_at_the_captured_address(dummy_ctx, simple_job_factory, mapping, expected):
    proc = compile_leaf({"type": "bad_node", "symptom": "s", "node_from_ip": "ip"}, rule_name="r")
    ctx = RuleContext(job_info=simple_job_factory(nodes=["gpu-n01", "gpu-n02"]), hostname="gpu-n01")
    with hostname_mapping(mapping):
        (event,) = proc({"ip": "192.0.2.24"}, "gpu-n01", _src(dummy_ctx), ctx)
    assert event.payload["node"] == expected


def test_node_from_ip_resolves_through_the_jobs_address_map(dummy_ctx, simple_job_factory):
    proc = compile_leaf({"type": "bad_node", "symptom": "s", "node_from_ip": "ip"}, rule_name="r")
    job_info = simple_job_factory(nodes=["gpu-n01", "gpu-n02"])._replace(address_nodes={"192.0.2.24": "gpu-n02"})
    ctx = RuleContext(job_info=job_info, hostname="gpu-n01")
    (event,) = proc({"ip": "192.0.2.24"}, "gpu-n01", _src(dummy_ctx), ctx)
    assert event.payload["node"] == "gpu-n02"


def test_node_from_ip_matches_a_job_node_named_by_the_address(dummy_ctx, simple_job_factory):
    proc = compile_leaf({"type": "bad_node", "symptom": "s", "node_from_ip": "ip"}, rule_name="r")
    ctx = RuleContext(job_info=simple_job_factory(nodes=["198.51.100.7", "198.51.100.8"]), hostname="198.51.100.7")
    (event,) = proc({"ip": "198.51.100.8"}, "198.51.100.7", _src(dummy_ctx), ctx)
    assert event.payload["node"] == "198.51.100.8"


def test_node_from_ip_leaves_guards_and_templates_on_the_logging_node(dummy_ctx, simple_job_factory):
    proc = compile_leaf(
        {"type": "bad_node", "symptom": "on {node}", "when": "node == 'gpu-n01'", "node_from_ip": "ip"},
        rule_name="r",
    )
    ctx = RuleContext(job_info=simple_job_factory(nodes=["gpu-n01", "gpu-n02"]), hostname="gpu-n01")
    with hostname_mapping({"192.0.2.24": "gpu-n02"}):
        (event,) = proc({"ip": "192.0.2.24"}, "gpu-n01", _src(dummy_ctx), ctx)
    assert event.payload == {"node": "gpu-n02", "symptom": "on gpu-n01"}


def test_node_from_ip_in_a_job_without_a_node_list_is_job_level(dummy_ctx, simple_job_factory):
    proc = compile_leaf({"type": "bad_node", "symptom": "s", "node_from_ip": "ip"}, rule_name="r")
    ctx = RuleContext(job_info=simple_job_factory(nodes=[]), hostname="gpu-n01")
    with hostname_mapping({"192.0.2.24": "gpu-n02"}):
        (event,) = proc({"ip": "192.0.2.24"}, "gpu-n01", _src(dummy_ctx), ctx)
    assert event.payload["node"] is None


def test_node_from_ip_without_an_address_is_job_level(dummy_ctx, simple_job_factory):
    proc = compile_leaf({"type": "bad_node", "symptom": "s", "node_from_ip": "ip"}, rule_name="r")
    ctx = RuleContext(job_info=simple_job_factory(nodes=["gpu-n01", "gpu-n02"]), hostname="gpu-n01")
    (event,) = proc({"ip": None}, "gpu-n01", _src(dummy_ctx), ctx)
    assert event.payload["node"] is None
