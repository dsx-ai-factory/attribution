# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import json
from datetime import datetime, timezone

import pytest

from attribution_blueprint.topology import DomainEvidence, log_domain_evidence, resolve_domains
from attribution_blueprint.types import Source

DOMAIN = "11111111-2222-3333-4444-555555555555"
OTHER = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
START = datetime(2026, 5, 1, tzinfo=timezone.utc)
END = datetime(2026, 5, 1, 1, tzinfo=timezone.utc)


def _observation(line, *, timestamp=None, node="alpha", source=Source.APPLOG):
    return {
        "context": {"source": source, "time_interval": {"start": START, "end": END}},
        "body": json.dumps([{
            "ts": int(START.timestamp() * 10**9) if timestamp is None else timestamp,
            "resources": [{"kind": "node", "hostname": node}],
            "body": line,
        }]),
    }


def test_domains_are_scoped_to_allocated_nodes_and_require_device_coverage():
    evidence = [
        DomainEvidence("ALPHA.example.test", DOMAIN, "gpu-0"),
        DomainEvidence("alpha", DOMAIN.replace("-", ""), "gpu-1"),
        DomainEvidence("omega", DOMAIN, "gpu-0"),
        DomainEvidence("outside", DOMAIN, "gpu-0"),
    ]
    assert resolve_domains(["alpha", "omega"], evidence, devices_per_node=2) == {"alpha": DOMAIN}


@pytest.mark.parametrize("bad", [OTHER, "0", "00", "00000000-0000-0000-0000-000000000000", ""])
def test_conflicting_or_unknown_membership_keeps_a_node_unknown(bad):
    assert resolve_domains(["alpha"], [DomainEvidence("alpha", DOMAIN), DomainEvidence("alpha", bad)]) == {}


def test_hostname_matching_preserves_ips_and_rejects_ambiguous_aliases():
    evidence = [DomainEvidence("alpha", DOMAIN), DomainEvidence("192.0.2.1", DOMAIN)]
    assert resolve_domains(["alpha.one.test", "alpha.two.test", "192"], evidence) == {}
    assert resolve_domains(["alpha.one.test", "192.0.2.1"], evidence) == {
        "alpha.one.test": DOMAIN, "192.0.2.1": DOMAIN,
    }


def test_device_coverage_cannot_double_count_one_gpu_with_different_source_ids():
    evidence = [
        DomainEvidence("alpha", DOMAIN, "GPU-a", source="metrics"),
        DomainEvidence("alpha", DOMAIN, "0x1000", source="logs"),
    ]
    assert resolve_domains(["alpha"], evidence, devices_per_node=2) == {}


def test_gpu_coverage_cannot_be_assembled_from_disjoint_metric_times():
    evidence = [
        DomainEvidence("alpha", DOMAIN, "GPU-a", sample_times=frozenset({1.0})),
        DomainEvidence("alpha", DOMAIN, "GPU-b", sample_times=frozenset({2.0})),
    ]
    assert resolve_domains(["alpha"], evidence, devices_per_node=2) == {}


def test_log_hints_extract_membership_without_a_site_topology_file():
    obs = _observation(f"physical_fabric={DOMAIN}")
    evidence = log_domain_evidence(
        [obs], start=START, end=END, pattern=r"physical_fabric=(?P<domain>\S+)",
    )
    assert resolve_domains(["alpha"], evidence) == {"alpha": DOMAIN}


def test_log_hints_ignore_evidence_outside_the_job_window():
    obs = _observation(f"physical_fabric={DOMAIN}", timestamp=int(START.timestamp() * 10**9) - 1)
    assert log_domain_evidence([obs], start=START, end=END, pattern=r"physical_fabric=(?P<domain>\S+)") == []


def test_log_hint_cannot_override_a_conflicting_fully_qualified_emitter():
    obs = _observation(f"node=alpha.allocated.test fabric={DOMAIN}", node="alpha.foreign.test")
    evidence = log_domain_evidence(
        [obs], start=START, end=END, pattern=r"node=(?P<node>\S+) fabric=(?P<domain>\S+)",
    )
    assert evidence == []


def test_nccl_evidence_requires_explicit_trust_and_decodes_native_uuid_words():
    obs = _observation(
        "alpha:123:456 [0] NCCL INFO MNNVL busId 0x1000 "
        "fabric UUID 3333222211111111.5555555555554444 cliqueId 0x1 state 3 healthMask 0x0"
    )
    assert log_domain_evidence([obs], start=START, end=END) == []
    evidence = log_domain_evidence([obs], start=START, end=END, trust_nccl=True)
    assert evidence == [DomainEvidence("alpha", DOMAIN, "0x1000", source="nccl")]


@pytest.mark.parametrize("node", [None, 42])
def test_bad_log_resource_bindings_do_not_break_topology_resolution(node):
    obs = _observation(f"physical_fabric={DOMAIN}", node=node)
    assert log_domain_evidence([obs], start=START, end=END, pattern=r"physical_fabric=(?P<domain>\S+)") == []


def test_invalid_log_observations_do_not_prevent_other_evidence_from_being_used():
    invalid = {"context": {"source": Source.APPLOG}, "body": None}
    valid = _observation(f"fabric={DOMAIN}")
    evidence = log_domain_evidence(
        [invalid, valid], start=START, end=END, trust_nccl=True, pattern=r"fabric=(?P<domain>\S+)",
    )
    assert resolve_domains(["alpha"], evidence) == {"alpha": DOMAIN}


def test_nccl_uuid_override_prevents_using_application_assigned_domain_ids():
    obs = _observation(
        "alpha:123:456 [0] NCCL INFO MNNVL busId 0x1000 "
        "fabric UUID 3333222211111111.5555555555554444 cliqueId 0x1 state 3 healthMask 0x0"
    )
    override = _observation("NCCL_MNNVL_UUID set by environment to 42")
    assert log_domain_evidence([obs, override], start=START, end=END, trust_nccl=True) == []
