# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import ast
import json
from collections import Counter
from datetime import datetime, timedelta
from unittest.mock import patch

import pytest
import attribution_lib
from attribution_lib.attributor import Attributor
from attribution_lib.bundled_rules.tests._shared import default_job_info
from attribution_lib.rule_types.definitions import CollectorContext
from attribution_lib.core import process_check
from attribution_lib.events import DemotionTypes
from attribution_lib.ingest_summary import DropReason, IngestSummary
from attribution_lib.job_info import JobInfoBuilder
from attribution_lib.observation.inbound import (
    Context as ObservationContext,
    Format as ObservationFormat,
    Observation as InboundObservation,
    Source as ObservationSource,
    TimeInterval,
)
from attribution_lib.utils import hostname_mapping
from loguru import logger
from test_support.helpers import line_entries, make_applog_entry, make_node_to_ranks


@pytest.fixture
def app_tst_bldr(attribution_test_builder):
    def _build(
        job_info,
        lines=(),
        *,
        entries=None,
        stream_id=None,
        insert_tflops_line=False,
    ):
        return attribution_test_builder(
            job_info=job_info,
            data=entries if entries is not None else line_entries(lines),
            source=ObservationSource.APPLOG,
            check_fn=process_check,
            stream_id=stream_id,
            insert_tflops_line=insert_tflops_line,
            # Fixture lines are dated independently of the job, so the window stays open.
            time_interval=TimeInterval(None, None),
        )

    return _build


@pytest.fixture(scope="class")
def big_jobinfo_builder(timezone):
    def _build_jobinfo(tflops_start):
        start = datetime.fromtimestamp(1741860016, tz=timezone)
        end = datetime.fromtimestamp(1741862869, tz=timezone)
        tflops_time = start if tflops_start else end
        return (
            JobInfoBuilder(
                id="12345678",
                cluster="cluster_b722552b",
                state="CANCELLED",
                type="training",
                framework="megatron",
                node_to_ranks=make_node_to_ranks(
                    [
                        "host-9ad02e1b",
                        "host-a222193a",
                        "host-9162d81d",
                        "host-a29ce5ce",
                        "host-dc7744c0",
                        "host-317c4378",
                        "host-2a0e0225",
                        "host-0fa931d7",
                    ],
                    8,
                ),
                job_start_time=start,
                source_name="artifical slurm",
                timezone=timezone,
            )
            .job_end_time(end)
            .srun_cmd("srun test.py")
            .time_limit(600)
            .last_tflops_time(tflops_time)
            .build()
        )

    return _build_jobinfo


@pytest.fixture(scope="class")
def big_jobinfo(timezone, big_jobinfo_builder):
    return big_jobinfo_builder(True)


class TestIBPairRules:
    """Rule-owned tests for IB Error-12 bad_pairs detection.

    These stay as co-located imperative tests instead of TOML cases because
    they validate emitted event types, payload structure, parser fallbacks,
    and mocked hostname-resolution behavior rather than just final
    attribution.
    """

    def _get_events_by_type(self, event_stream, event_types):
        if isinstance(event_types, str):
            event_types = [event_types]

        placeholders = ",".join(["?"] * len(event_types))
        rows = event_stream.query_raw(
            f"""
            SELECT e.id, et.name, e.payload
            FROM events e
            JOIN event_types et ON e.event_type = et.id
            WHERE et.name IN ({placeholders})
            """,
            event_types,
        )
        return [{"id": row[0], "type": row[1], "payload": json.loads(row[2]) if row[2] else {}} for row in rows]

    @pytest.mark.parametrize(
        "prefix,mapping,expected",
        [
            ("[2026-01-01 00:00:00] outside-node:1:2 [0] ", {}, "outside-node"),
            ("", {"192.0.2.20": "outside-node.example"}, "outside-node"),
            ("outside-node:1:2 [0] ", {"192.0.2.20": "other-node"}, "outside-node"),
        ],
    )
    def test_pair_identity_is_independent_of_allocation(self, app_tst_bldr, big_jobinfo, prefix, mapping, expected):
        line = prefix + (
            "NET/IB: Got completion from peer 192.0.2.10<10904> with status=12 opcode=129 "
            "len=374784 vendor err 129 (Recv) localGid ::ffff:192.0.2.20 "
            "remoteGids::ffff:198.51.100.20 hca mlx5_0"
        )
        with hostname_mapping(mapping):
            result = app_tst_bldr(big_jobinfo, [line])
        pair = self._get_events_by_type(result.event_stream, "Application.bad_pair.complete")[0]
        assert pair["payload"]["local_node"] == expected
        partial = self._get_events_by_type(result.event_stream, "Application.bad_pair.partial")[0]
        assert partial["payload"]["local_node"] == expected
        # Identification must not grant membership or attribute local fault.
        peer_event = self._get_events_by_type(result.event_stream, "Attribution.node.bad_peers")[0]
        assert peer_event["payload"]["node"] is None
        assert "outside-node" not in big_jobinfo.nodes

    @pytest.mark.parametrize("prefix", ["", "[2026-01-01 00:00:00] ", "0: ", "[rank1]: "])
    def test_completion_without_gids_preserves_outside_hostname(self, app_tst_bldr, big_jobinfo, prefix):
        line = prefix + (
            "OUTSIDE.example:12:34 [0] NCCL WARN NET/IB: Got completion from peer 192.0.2.2<10> "
            "with status=12 opcode=129 vendor err 129 (Recv)"
        )
        with hostname_mapping({"192.0.2.2": "peer.example"}):
            result = app_tst_bldr(big_jobinfo, [line])
        pair = self._get_events_by_type(result.event_stream, "Application.bad_pair.partial")[0]
        assert pair["payload"]["local_node"] == "outside"
        assert pair["payload"]["remote_node"] == "peer"
        assert pair["payload"]["local_gid_node"] is None
        assert "outside" not in big_jobinfo.nodes
        peers = self._get_events_by_type(result.event_stream, "Attribution.node.bad_peers")
        assert all(event["payload"]["node"] != "outside" for event in peers)

    @pytest.mark.parametrize("gids", ["", " localGid ::ffff:192.0.2.11 remoteGids::ffff:192.0.2.12 hca mlx5_0"])
    @pytest.mark.parametrize("prefix,rank", [("0: ", 0), ("[rank1]: ", 1)])
    def test_completion_without_hostname_preserves_explicit_rank(self, app_tst_bldr, big_jobinfo, prefix, rank, gids):
        line = (
            prefix
            + ("NET/IB: Got completion from peer 192.0.2.2<10> with status=12 opcode=129 vendor err 129 (Recv)")
            + gids
        )
        with hostname_mapping({}):
            result = app_tst_bldr(big_jobinfo, [line])
        pairs = self._get_events_by_type(
            result.event_stream, ["Application.bad_pair.partial", "Application.bad_pair.complete"]
        )
        assert len(pairs) == (2 if gids else 1)
        assert all(pair["payload"]["local_node"] == big_jobinfo.get_name_from_rank(rank) for pair in pairs)

    @pytest.mark.parametrize("gids", ["", " localGid ::ffff:192.0.2.11 remoteGids::ffff:192.0.2.12 hca mlx5_0"])
    @pytest.mark.parametrize("prefix", ["", "[2026-01-01 00:00:00] "])
    @pytest.mark.parametrize("node_index", [0, 1])
    def test_completion_without_hostname_preserves_observation_node(
        self, app_tst_bldr, big_jobinfo, gids, prefix, node_index
    ):
        node = big_jobinfo.nodes[node_index]
        entry = make_applog_entry(
            body=prefix
            + "NET/IB: Got completion from peer 192.0.2.2<10> with status=12 opcode=129 vendor err 129 (Recv)"
            + gids,
            hostname=node,
            timestamp_ns=big_jobinfo.job_start_time.timestamp() * 1e9,
        )
        with hostname_mapping({}):
            result = app_tst_bldr(big_jobinfo, entries=[entry])
        pairs = self._get_events_by_type(
            result.event_stream, ["Application.bad_pair.partial", "Application.bad_pair.complete"]
        )
        assert len(pairs) == (2 if gids else 1)
        assert all(pair["payload"]["local_node"] == node for pair in pairs)

    @pytest.mark.parametrize("gids", ["", " localGid ::ffff:192.0.2.11 remoteGids::ffff:192.0.2.12 hca mlx5_0"])
    @pytest.mark.parametrize("prefix", ["", "[2026-01-01 00:00:00] "])
    def test_completion_does_not_invent_source_from_implicit_rank(self, app_tst_bldr, big_jobinfo, gids, prefix):
        line = (
            prefix
            + "NET/IB: Got completion from peer 192.0.2.2<10> with status=12 opcode=129 vendor err 129 (Recv)"
            + gids
        )
        with hostname_mapping({}):
            result = app_tst_bldr(big_jobinfo, [line])
        pairs = self._get_events_by_type(
            result.event_stream, ["Application.bad_pair.partial", "Application.bad_pair.complete"]
        )
        assert len(pairs) == (2 if gids else 1)
        assert all(pair["payload"]["local_node"] is None for pair in pairs)
        context = CollectorContext(event_stream=result.event_stream, job_info=big_jobinfo)
        attribution_lib.get_rules_engine().execute(context)
        reported = [ast.literal_eval(value) for value in context.result["bad_pairs"].split("; ")]
        assert all(pair["src_node"] is None for pair in reported)
        if gids:
            assert any(pair.get("src_ip") == "192.0.2.11" for pair in reported)

    @pytest.mark.parametrize("reverse", [False, True])
    def test_pair_report_preserves_conflicting_gid_names_in_both_directions(self, app_tst_bldr, big_jobinfo, reverse):
        lines = [
            "node-a:1:2 [0] NET/IB: Got completion from peer 192.0.2.2<10> with status=12 opcode=129 "
            "len=4 vendor err 129 (Recv) localGid ::ffff:192.0.2.11 remoteGids::ffff:192.0.2.12 hca mlx5_0",
            "node-b:1:2 [0] NET/IB: Got completion from peer 192.0.2.1<10> with status=12 opcode=129 "
            "len=4 vendor err 129 (Recv) localGid ::ffff:192.0.2.12 remoteGids::ffff:192.0.2.11 hca mlx5_1",
        ]
        mapping = {
            "192.0.2.1": "node-a",
            "192.0.2.2": "node-b",
            "192.0.2.11": "gid-host-a",
            "192.0.2.12": "gid-host-b",
        }
        if reverse is True:
            lines.reverse()
        with hostname_mapping(mapping):
            result = app_tst_bldr(big_jobinfo, lines)
        context = CollectorContext(event_stream=result.event_stream, job_info=big_jobinfo)
        attribution_lib.get_rules_engine().execute(context)
        pairs = [ast.literal_eval(value) for value in context.result["bad_pairs"].split("; ")]
        assert len(pairs) == 1
        pair = pairs[0]
        gid_hosts = {"node-a": "gid-host-a", "node-b": "gid-host-b"}
        assert pair["src_gid_node"] == gid_hosts[pair["src_node"]]
        assert pair["dst_gid_node"] == gid_hosts[pair["dst_node"]]
        peers = self._get_events_by_type(result.event_stream, "Attribution.node.bad_peers")
        assert all(event["payload"]["node"] is None for event in peers)

    def test_pair_merge_keeps_different_gid_mappings_separate(self, app_tst_bldr, big_jobinfo):
        result = app_tst_bldr(big_jobinfo, [])
        source = big_jobinfo.source("synthetic completion", "test")._replace(
            source_context=result.observation_source.context
        )
        for gid_node in ("gid-host-a", "gid-host-b"):
            result.event_stream.add_event(
                "Application.bad_pair.complete",
                dict(local_node="node-a", remote_node="node-b", local_dev_ip="192.0.2.1", local_gid_node=gid_node),
                source,
            )
        context = CollectorContext(event_stream=result.event_stream, job_info=big_jobinfo)
        attribution_lib.get_rules_engine().execute(context)
        pairs = [ast.literal_eval(value) for value in context.result["bad_pairs"].split("; ")]
        assert len(pairs) == 2
        assert {pair["src_gid_node"] for pair in pairs} == {"gid-host-a", "gid-host-b"}

    def test_multiple_interfaces_between_same_hosts_do_not_mix_devices(self, app_tst_bldr, big_jobinfo):
        lines = []
        mapping = {}
        # Interleave the reverse direction from a DIFFERENT interface first.
        endpoints = [
            ("node-a", "192.0.2.12", "node-b", "192.0.2.22", "mlx5_2"),
            ("node-b", "192.0.2.26", "node-a", "192.0.2.16", "mlx5_6"),
            ("node-a", "192.0.2.16", "node-b", "192.0.2.26", "mlx5_6"),
            ("node-b", "192.0.2.22", "node-a", "192.0.2.12", "mlx5_2"),
        ]
        for local, local_ip, remote, remote_ip, device in endpoints:
            mapping.update({local_ip: local, remote_ip: remote})
            lines.append(
                f"{local}:1:2 [0] NET/IB: Got completion from peer {remote_ip}<10> "
                f"with status=12 opcode=129 len=4 vendor err 129 (Recv) "
                f"localGid ::ffff:{local_ip} remoteGids::ffff:{remote_ip} hca {device}"
            )
        with hostname_mapping(mapping):
            result = app_tst_bldr(big_jobinfo, lines)
        context = CollectorContext(event_stream=result.event_stream, job_info=big_jobinfo)
        attribution_lib.get_rules_engine().execute(context)
        pairs = [ast.literal_eval(value) for value in context.result["bad_pairs"].split("; ")]
        assert len(pairs) == 2
        for pair in pairs:
            expected_device = "mlx5_2" if pair["src_ip"].endswith((".12", ".22")) else "mlx5_6"
            assert pair["src_device"] == pair["dst_device"] == expected_device
            assert "src_gid_node" not in pair
            assert "dst_gid_node" not in pair

    def test_got_completion_from_peer_new_creates_bad_pair_and_bad_peers(self, app_tst_bldr, big_jobinfo):
        data = [
            "transport/net_ib.cc:2359 NCCL WARN NET/IB: Got completion from peer 192.0.2.10<10904> with status=12 opcode=129 len=374784 vendor err 129 (Recv) localGid ::ffff:192.0.2.20 remoteGids::ffff:198.51.100.20 hca rocep206s0"
        ]
        result = app_tst_bldr(big_jobinfo, data)
        events = self._get_events_by_type(
            result.event_stream, ["Attribution.node.bad_peers", "Application.bad_pair.complete"]
        )
        bad_peers_events = [e for e in events if e["type"] == "Attribution.node.bad_peers"]
        bad_pair_events = [e for e in events if e["type"] == "Application.bad_pair.complete"]

        assert len(bad_peers_events) >= 1
        assert len(bad_pair_events) == 1
        assert bad_peers_events[0]["payload"]["symptom"] == "IB Error-12 Vendor-129 (IBV_WC_RETRY_EXC_ERR)"
        assert "192.0.2.10" in bad_peers_events[0]["payload"]["peer"]
        assert bad_pair_events[0]["payload"]["local_dev_ip"] == "192.0.2.20"
        assert bad_pair_events[0]["payload"]["remote_dev_ip"] == "198.51.100.20"
        assert bad_pair_events[0]["payload"]["local_device"] == "rocep206s0"

    def test_got_completion_from_peer_new_partial_fallback(self, app_tst_bldr, big_jobinfo):
        data = [
            "transport/net_ib.cc:2359 NCCL WARN NET/IB: Got completion from peer 192.0.2.10<10904> with status=12 opcode=129 len=374784 vendor err 129 (Recv) localGid 192.0.2.40 remoteGids::ffff:198.51.100.20 hca rocep206s0"
        ]
        result = app_tst_bldr(big_jobinfo, data)
        events = self._get_events_by_type(result.event_stream, "Application.bad_pair.partial")
        assert len(events) >= 1
        bad_pair = events[0]
        assert "local_dev_ip" not in bad_pair["payload"] or bad_pair["payload"].get("local_dev_ip") is None
        assert "local_node" in bad_pair["payload"]
        assert "remote_node" in bad_pair["payload"]

    def test_got_completion_from_peer_old_creates_partial_bad_pair(self, app_tst_bldr, big_jobinfo):
        data = [
            "transport/net_ib.cc:2359 NCCL WARN NET/IB: Got completion from peer 192.0.2.10<10904> with status=12 opcode=129 vendor err 129 (Recv)"
        ]
        result = app_tst_bldr(big_jobinfo, data)
        events = self._get_events_by_type(
            result.event_stream, ["Attribution.node.bad_peers", "Application.bad_pair.partial"]
        )
        assert len(events) == 2
        bad_pair = [e for e in events if e["type"] == "Application.bad_pair.partial"][0]
        assert "local_node" in bad_pair["payload"]
        assert "remote_node" in bad_pair["payload"]
        assert "local_dev_ip" not in bad_pair["payload"] or bad_pair["payload"].get("local_dev_ip") is None

    def test_ibv_modify_qp_failed_creates_bad_pair_and_bad_peers(self, app_tst_bldr, big_jobinfo):
        data = [
            "local-node:123:456 [0] Call to ibv_modify_qp failed with 110 Connection timed out, on dev mlx5_4:1, curr state INIT, next state RTR, local GID index 3, local GID ::ffff:192.0.2.30, remote GID ::ffff:198.51.100.30"
        ]
        with hostname_mapping({"198.51.100.30": "peer-node"}):
            result = app_tst_bldr(big_jobinfo, data)
        events = self._get_events_by_type(
            result.event_stream, ["Attribution.node.bad_peers", "Application.bad_pair.complete"]
        )
        bad_peers_events = [e for e in events if e["type"] == "Attribution.node.bad_peers"]
        bad_pair_events = [e for e in events if e["type"] == "Application.bad_pair.complete"]

        assert len(bad_peers_events) >= 1
        assert len(bad_pair_events) == 1
        assert "Call to ibv_modify_qp failed" in bad_peers_events[0]["payload"]["symptom"]
        assert "timeout" in bad_peers_events[0]["payload"]["symptom"]
        assert bad_pair_events[0]["payload"]["local_dev_ip"] == "192.0.2.30"
        assert bad_pair_events[0]["payload"]["remote_dev_ip"] == "198.51.100.30"
        assert "mlx5_4" in bad_pair_events[0]["payload"]["local_device"]

    @pytest.mark.parametrize("gid_index", [3, -1])
    @pytest.mark.parametrize("prefix", ["", "host-9ad02e1b:123:456 [0] "])
    def test_ibv_modify_qp_failed_remote_gid_excludes_ansi_color_code(
        self, app_tst_bldr, big_jobinfo, gid_index, prefix
    ):
        """Ray colors relayed output, so a color code can follow the remote GID directly."""
        data = [
            f"{prefix}Call to ibv_modify_qp failed with 101 Network is unreachable, on dev mlx5_1:1, curr state INIT, next state RTR, local GID index {gid_index}, local GID 2001:db8:1::10, remote GID 2001:db8:2::20\x1b[32m"
        ]
        with hostname_mapping({"2001:db8:2::20": "host-a222193a"}):
            result = app_tst_bldr(big_jobinfo, data)
        event_type = "Attribution.node.bad_peers" if prefix else "Attribution.node.interesting_peers"
        events = self._get_events_by_type(result.event_stream, event_type)
        assert [e["payload"]["peer"] for e in events] == ["host-a222193a"]
        if not prefix:
            assert not self._get_events_by_type(result.event_stream, "Attribution.node.bad_peers")

    def test_ibv_modify_qp_failed_partial_fallback(self, app_tst_bldr, big_jobinfo):
        data = [
            "Call to ibv_modify_qp failed with 22 Invalid argument, on dev mlx5_0:1, curr state INIT, next state RTR, local GID index 3, local GID 192.0.2.40, remote GID ::ffff:198.51.100.30"
        ]
        result = app_tst_bldr(big_jobinfo, data)
        events = self._get_events_by_type(result.event_stream, "Application.bad_pair.partial")
        assert len(events) >= 1
        bad_pair = events[0]
        assert "local_node" in bad_pair["payload"]
        assert "remote_node" in bad_pair["payload"]

    def test_ib_error_symptom_format(self, app_tst_bldr, big_jobinfo):
        data = [
            "transport/net_ib.cc:2359 NCCL WARN NET/IB: Got completion from peer 192.0.2.10<10904> with status=12 opcode=129 len=374784 vendor err 129 (Recv) localGid ::ffff:192.0.2.20 remoteGids::ffff:198.51.100.20 hca rocep206s0"
        ]
        result = app_tst_bldr(big_jobinfo, data)
        events = self._get_events_by_type(result.event_stream, "Attribution.node.bad_peers")
        assert len(events) >= 1
        symptom = events[0]["payload"]["symptom"]
        assert "IB Error-12" in symptom
        assert "Vendor-129" in symptom
        assert "IBV_WC_RETRY_EXC_ERR" in symptom

    def test_got_completion_from_peer_nccl_2_30_ib_plugin_format(self, app_tst_bldr, big_jobinfo):
        """NCCL 2.30 ib_plugin.c format: status=IBV_WC_RETRY_EXC_ERR(12), vendor_err=129.

        Distinct from the legacy transport/net_ib.cc format which used
        "status=12 ... vendor err 129" (no symbolic name, space-separated).
        Based on representative NCCL 2.30.4+cuda13.2 application logs.
        """
        data = [
            "[2026-05-11 16:52:49] node-01:3298233:3301236 [0] ib_plugin.c:2033 NCCL WARN NET/IB: Got completion from peer 192.0.2.10<31197> with status=IBV_WC_RETRY_EXC_ERR(12) opcode=IBV_WC_SEND(0) reqSize=262144 vendor_err=129 req_type=Send localGid ::ffff:192.0.2.20 remoteGids::ffff:198.51.100.20 hca mlx5_0"
        ]
        result = app_tst_bldr(big_jobinfo, data)
        events = self._get_events_by_type(
            result.event_stream, ["Attribution.node.bad_peers", "Application.bad_pair.complete"]
        )
        bad_peers_events = [e for e in events if e["type"] == "Attribution.node.bad_peers"]
        bad_pair_events = [e for e in events if e["type"] == "Application.bad_pair.complete"]

        assert len(bad_peers_events) >= 1
        assert len(bad_pair_events) == 1
        assert bad_peers_events[0]["payload"]["symptom"] == "IB Error-12 Vendor-129 (IBV_WC_RETRY_EXC_ERR)"
        assert bad_pair_events[0]["payload"]["local_dev_ip"] == "192.0.2.20"
        assert bad_pair_events[0]["payload"]["remote_dev_ip"] == "198.51.100.20"
        assert bad_pair_events[0]["payload"]["local_device"] == "mlx5_0"

    def test_got_completion_from_peer_nccl_2_30_ib_plugin_no_separator(self, app_tst_bldr, big_jobinfo):
        """NCCL 2.30 ib_plugin.c with reqSize=0vendor_err=129 (no separator before vendor_err).

        Some RECV_RDMA_WITH_IMM completion lines omit whitespace between
        reqSize and vendor_err. The regex must not depend on a separator
        there, and the "new" extractor must still emit a complete bad_pair
        event.
        """
        data = [
            "[2026-05-11 16:52:53] node-02:487245:494388 [0] ib_plugin.c:2033 NCCL WARN NET/IB: Got completion from peer 192.0.2.10<48078> with status=IBV_WC_RETRY_EXC_ERR(12) opcode=IBV_WC_RECV_RDMA_WITH_IMM(129) reqSize=0vendor_err=129 req_type=Recv localGid ::ffff:192.0.2.20 remoteGids::ffff:198.51.100.20 hca mlx5_0"
        ]
        result = app_tst_bldr(big_jobinfo, data)
        events = self._get_events_by_type(
            result.event_stream, ["Attribution.node.bad_peers", "Application.bad_pair.complete"]
        )
        bad_peers_events = [e for e in events if e["type"] == "Attribution.node.bad_peers"]
        bad_pair_events = [e for e in events if e["type"] == "Application.bad_pair.complete"]

        assert len(bad_peers_events) >= 1
        assert len(bad_pair_events) == 1
        assert bad_peers_events[0]["payload"]["symptom"] == "IB Error-12 Vendor-129 (IBV_WC_RETRY_EXC_ERR)"
        assert bad_pair_events[0]["payload"]["local_dev_ip"] == "192.0.2.20"
        assert bad_pair_events[0]["payload"]["remote_dev_ip"] == "198.51.100.20"
        assert bad_pair_events[0]["payload"]["local_device"] == "mlx5_0"

    def test_irrecoverable_net_ib_communicator_error_creates_partial_bad_pair(self, app_tst_bldr, big_jobinfo):
        """Irrecoverable communicator errors emit a bad-peer and partial bad-pair event."""
        data = [
            "[2025-01-01 00:00:00] test-node-delta:1234:5678 [2] p2p.cc:886 NCCL WARN NET/IB : Irrecoverable receive communicator error on device 0. Reason: No active devices left. Peer: 198.51.100.40<12345>, wr_id=42, req=0x000000001234, status=IBV_WC_RETRY_EXC_ERR(12), opcode=IBV_WC_RDMA_WRITE(1), vendor_err=0, reqSize=129 (Recv) localGid:2001:db8::1 remoteGid:2001:db8::2, qpn=42, hca=mlx5_0"
        ]
        result = app_tst_bldr(big_jobinfo, data)
        events = self._get_events_by_type(
            result.event_stream, ["Attribution.node.bad_peers", "Application.bad_pair.partial"]
        )
        bad_peers_events = [e for e in events if e["type"] == "Attribution.node.bad_peers"]
        bad_pair_events = [e for e in events if e["type"] == "Application.bad_pair.partial"]

        assert len(bad_peers_events) >= 1
        assert len(bad_pair_events) == 1
        assert bad_peers_events[0]["payload"]["symptom"] == "IB Error-12 (IBV_WC_RETRY_EXC_ERR)"
        assert "198.51.100.40" in bad_peers_events[0]["payload"]["peer"]
        assert bad_pair_events[0]["payload"]["local_node"] == "test-node-delta"
        assert "remote_node" in bad_pair_events[0]["payload"]

    def test_irrecoverable_net_ib_communicator_error_creates_complete_bad_pair(self, app_tst_bldr, big_jobinfo):
        """IPv4-mapped irrecoverable communicator errors emit a complete bad-pair event."""
        data = [
            "[2025-01-01 00:00:00] test-node-delta:1234:5678 [2] p2p.cc:886 NCCL WARN NET/IB : Irrecoverable send communicator error on device 0. Reason: No active devices left. Peer: 127.0.0.1<12345>, wr_id=42, req=0x000000001234, status=IBV_WC_RETRY_EXC_ERR(12), opcode=IBV_WC_RDMA_WRITE(1), vendor_err=0, reqSize=129 (Send) localGid:::ffff:192.0.2.20 remoteGid:::ffff:198.51.100.20, qpn=42, hca=mlx5_0"
        ]
        result = app_tst_bldr(big_jobinfo, data)
        events = self._get_events_by_type(
            result.event_stream,
            ["Attribution.node.bad_peers", "Application.bad_pair.complete", "Application.bad_pair.partial"],
        )
        bad_peers_events = [e for e in events if e["type"] == "Attribution.node.bad_peers"]
        complete_pair_events = [e for e in events if e["type"] == "Application.bad_pair.complete"]
        partial_pair_events = [e for e in events if e["type"] == "Application.bad_pair.partial"]

        assert len(bad_peers_events) >= 1
        assert len(complete_pair_events) == 1
        assert len(partial_pair_events) == 0
        assert bad_peers_events[0]["payload"]["symptom"] == "IB Error-12 (IBV_WC_RETRY_EXC_ERR)"
        assert complete_pair_events[0]["payload"]["local_node"] == "test-node-delta"
        assert complete_pair_events[0]["payload"]["remote_node"] == "localhost"
        assert complete_pair_events[0]["payload"]["local_dev_ip"] == "192.0.2.20"
        assert complete_pair_events[0]["payload"]["remote_dev_ip"] == "198.51.100.20"
        assert complete_pair_events[0]["payload"]["local_device"] == "mlx5_0"

    def test_legacy_got_completion_with_error_creates_node_ib_symptom(self, app_tst_bldr, big_jobinfo):
        """Legacy no-peer NCCL completion warnings emit a node-level IB symptom."""
        data = [
            "host-98f6741a:1234567:1234568 [2] ib_plugin.c:1007 NCCL WARN NET/IB : Got completion with error 12, opcode 1, len 0, vendor err 129"
        ]
        result = app_tst_bldr(big_jobinfo, data)
        events = self._get_events_by_type(result.event_stream, "Attribution.node.bad")

        assert len(events) >= 1
        assert events[0]["payload"]["symptom"] == "IB Error-12 Vendor-129 (IBV_WC_RETRY_EXC_ERR)"

    def test_unmapped_peer_uses_ip(self, app_tst_bldr, big_jobinfo):
        data = [
            "transport/net_ib.cc:2359 NCCL WARN NET/IB: Got completion from peer 192.0.2.1<10904> with status=12 opcode=129 len=374784 vendor err 0 (Recv) localGid ::ffff:192.0.2.20 remoteGids::ffff:192.0.2.1 hca rocep206s0"
        ]
        result = app_tst_bldr(big_jobinfo, data)

        events = self._get_events_by_type(result.event_stream, "Attribution.node.bad_peers")
        assert len(events) >= 1
        assert events[0]["payload"]["peer"] == "192.0.2.1"


@pytest.mark.parametrize(
    "peer,emits",
    [
        ("gpu-01.rack-a.example", False),
        ("gpu-01", False),
        ("gpu-01.rack-b.example", True),
    ],
)
def test_socket_progress_opt_self_peer_requires_same_qualified_name(app_tst_bldr, timezone, peer, emits):
    start = datetime.fromtimestamp(1741860016, tz=timezone)
    job_info = (
        JobInfoBuilder(
            id="12345678",
            cluster="cluster_b722552b",
            state="CANCELLED",
            type="training",
            framework="megatron",
            node_to_ranks=make_node_to_ranks(["gpu-01.rack-a.example", "gpu-02.rack-a.example"], 8),
            job_start_time=start,
            source_name="artifical slurm",
            timezone=timezone,
        )
        .job_end_time(datetime.fromtimestamp(1741862869, tz=timezone))
        .build()
    )
    line = "0: NCCL WARN socketProgressOpt: Call to recv from 192.0.2.2<28601> failed : Connection reset by peer"
    with hostname_mapping({"192.0.2.2": peer}):
        result = app_tst_bldr(job_info, [line])
    rows = result.event_stream.query_raw(
        """
        SELECT e.payload FROM events e JOIN event_types et ON e.event_type = et.id
        WHERE et.name = 'Attribution.node.bad'
        """,
        [],
    )
    bad_nodes = [json.loads(row[0])["node"] for row in rows]
    assert (peer in bad_nodes) == emits


@pytest.mark.parametrize(
    "mapping,expected_peer",
    [
        pytest.param({"192.0.2.2": "node-a"}, "node-a", id="mapped-rank-zero-peer"),
        pytest.param({"192.0.2.2": "node-b.example"}, "node-b.example", id="mapped-qualified-peer"),
        pytest.param({}, "192.0.2.2", id="unmapped-peer"),
    ],
)
def test_socket_progress_opt_without_source_hostname_preserves_peer(
    app_tst_bldr, simple_job_factory, mapping, expected_peer
):
    """Keep peer evidence when the observation identifies no single source node.

    Args:
        app_tst_bldr: Fixture that processes application-log observations.
        simple_job_factory: Fixture that builds the synthetic job allocation.
        mapping: Explicit IP-to-hostname mapping for this case.
        expected_peer: Peer identity that must remain in the emitted event.

    Returns:
        None.
    """
    job_info = simple_job_factory(nodes=["node-a", "node-b.example"])
    line = "NCCL WARN socketProgressOpt: Call to recv from 192.0.2.2<28601> failed : Connection reset by peer"
    with hostname_mapping(mapping):
        result = app_tst_bldr(job_info, entries=[{"body": line, "resources": "AllJobResources"}])
    rows = result.event_stream.query_raw(
        """
        SELECT e.payload, e.resources, e.source_datum
        FROM events e JOIN event_types et ON e.event_type = et.id
        WHERE et.name = 'Attribution.node.bad'
        """,
        [],
    )
    assert len(rows) == 1
    payload, resources, source_datum = rows[0]
    assert json.loads(payload) == {
        "node": expected_peer,
        "symptom": "Connection reset by peer",
        DemotionTypes.AFTER_MFU_DEMOTION: "socketProgressOpt",
    }
    assert json.loads(resources) == "AllJobResources"
    assert source_datum == line


def test_multicast_skip_marker_logs_from_applog(app_tst_bldr, big_jobinfo):
    test_data = [
        make_applog_entry(
            body="Nov 15 10:30:00 host-9ad02e1b Gracefully skipping multicast initialization",
            hostname=big_jobinfo.nodes[0],
            timestamp_ns=1700005000000000000,
        )
    ]

    with patch.object(logger, "info") as mock_info:
        app_tst_bldr(big_jobinfo, entries=test_data)

    mock_info.assert_any_call("Applog marker detected: Gracefully skipping multicast initialization")


def _ingest_applog_line(request, event_manager, line):
    """Ingest one application log line through the prefilter. Return the attributor and the ingest summary."""
    job_info = default_job_info()
    attributor = Attributor.new(event_manager.create_stream(request.node.name), job_info)
    context = ObservationContext(
        time_interval=TimeInterval(None, None),
        source=ObservationSource.APPLOG,
        format=ObservationFormat.ENTRY_TIMESERIES,
        timezone=job_info.timezone,
    )
    timestamp_ns = (job_info.job_start_time + timedelta(minutes=10)).timestamp() * 1e9
    observation_id = attributor.ingest(
        InboundObservation(context, [make_applog_entry(line, timestamp_ns, job_info.nodes[0])])
    )
    return attributor, attributor.ingested_observations[observation_id].summary


def test_pytorch_cpp_extension_cuda_warning_is_prefiltered(request, event_manager):
    """PyTorch's import-time warning on a host without a CUDA runtime is not a failure."""
    attributor, summary = _ingest_applog_line(
        request,
        event_manager,
        "/usr/local/lib/python3.12/site-packages/torch/utils/cpp_extension.py:118: UserWarning: "
        "No CUDA runtime is found, using CUDA_HOME='/usr/local/cuda'",
    )

    assert summary == IngestSummary(accepted=0, dropped=Counter({DropReason.PRE_FILTERED: 1}))
    assert "No CUDA runtime is found" not in attributor.attribute().symptoms


def test_bare_no_cuda_runtime_message_is_still_attributed(request, event_manager):
    attributor, _ = _ingest_applog_line(request, event_manager, "No CUDA runtime is found")

    assert "No CUDA runtime is found" in attributor.attribute().symptoms


@pytest.mark.parametrize(
    ("mapping", "expected_node"),
    [
        pytest.param({"192.0.2.24": "gpu-n02"}, "gpu-n02", id="worker_address_resolves"),
        # Nothing names the writer, so the line stays on the node whose log held it.
        pytest.param({}, "gpu-n01", id="unresolved_address_keeps_the_collector_node"),
    ],
)
def test_ray_forwarded_worker_error_blames_the_node_that_wrote_it(
    app_tst_bldr, simple_job_factory, mapping, expected_node
):
    job_info = simple_job_factory(nodes=["gpu-n01", "gpu-n02"])
    # The driver on gpu-n01 logs the worker's line, so the collector stores it under gpu-n01.
    line = "(TrainWorker pid=4321, ip=192.0.2.24) AttributeError: 'Transformer' object has no attribute 'layers'"
    entries = [{"body": line, "resources": [{"kind": "node", "hostname": "gpu-n01"}]}]
    with hostname_mapping(mapping):
        result = app_tst_bldr(job_info, entries=entries)
    rows = result.event_stream.query_raw(
        "SELECT e.payload FROM events e JOIN event_types et ON e.event_type = et.id "
        "JOIN rules r ON e.source_rule = r.id "
        "WHERE et.name = 'Attribution.node.bad' AND r.name = 'AttributeTypeError'",
        [],
    )
    assert [json.loads(payload)["node"] for (payload,) in rows] == [expected_node]


@pytest.mark.parametrize(
    "lines,event_type",
    [
        (
            [
                "ray.exceptions.OutOfMemoryError: 1 worker(s) were killed due to the node running low on memory. "
                "Memory on the node (IP: {ip}, ID: 5e1d2c3b4a596875e1d2c3b4a596875e1d2c3b4a596875e1d2c3b4a5) "
                "was 29.12GB used / 30.00GB limit (0.970671)",
            ],
            "Attribution.node.bad",
        ),
        # Through Ray 2.54 the first line names no node, so the two lines are one kill.
        (
            [
                "ray.exceptions.OutOfMemoryError: Task was killed due to the node running low on memory.",
                "Memory on the node (IP: {ip}, ID: 5e1d2c3b4a596875e1d2c3b4a596875e1d2c3b4a596875e1d2c3b4a5) "
                "where the task (task ID: 0f1e2d3c4b5a6978ffffffffffffffffffffffff01000000, name=preprocess_shard, "
                "pid=4321, memory used=12.40GB) was running was 29.12GB / 30.00GB (0.970671), which exceeds the "
                "memory usage threshold of 0.95. Ray killed this worker "
                "(ID: b0c1d2e3f4051627b0c1d2e3f4051627b0c1d2e3f4051627b0c1d2e3) because it was the most recently "
                "scheduled task; to see more information about memory usage on this node, use "
                "`ray logs raylet.out -ip {ip}`. To see the logs of the worker, use "
                "`ray logs worker-b0c1d2e3f4051627b0c1d2e3f4051627b0c1d2e3f4051627b0c1d2e3*out -ip {ip}. "
                "Top 10 memory users:",
            ],
            "Attribution.node.bad",
        ),
        (
            [
                "1 Workers (tasks / actors) killed due to memory pressure (OOM), 0 Workers crashed due to other "
                "reasons at node (ID: 5e1d2c3b4a596875e1d2c3b4a596875e1d2c3b4a596875e1d2c3b4a5, IP: {ip}) over the "
                "last time period. To see more information about the Workers killed on this node, use "
                "`ray logs raylet.out -ip {ip}`",
            ],
            "Attribution.node.interesting",
        ),
    ],
    ids=["memory-monitor-kill", "two-line-kill", "raylet-summary"],
)
# The raylet summary is context only (see ray_oom_verdict_test.py), so it is placed the same way but is not bad.
@pytest.mark.parametrize(
    "nodes,ip,mapping,expected_node",
    [
        pytest.param(["gpu-n01", "gpu-n02"], "192.0.2.24", {"192.0.2.24": "gpu-n02"}, "gpu-n02", id="job-node"),
        pytest.param(
            ["gpu-n01", "gpu-n02"],
            "192.0.2.24",
            {"192.0.2.24": "gpu-n02.cluster.example"},
            "gpu-n02",
            id="qualified-job-node",
        ),
        pytest.param(["gpu-n01", "gpu-n02"], "192.0.2.24", {}, None, id="unmapped"),
        pytest.param(["gpu-n01", "gpu-n02"], "192.0.2.24", {"192.0.2.24": "gpu-n09"}, None, id="node-outside-job"),
        # Nodes named by IP: Ray reports a pod IP that maps to the node, or the node's own IP.
        pytest.param(
            ["198.51.100.7", "198.51.100.8"],
            "192.0.2.24",
            {"192.0.2.24": "198.51.100.8"},
            "198.51.100.8",
            id="ip-named-node-mapped",
        ),
        pytest.param(["198.51.100.7", "198.51.100.8"], "198.51.100.8", {}, "198.51.100.8", id="ip-named-node"),
        pytest.param(["198.51.100.7", "198.51.100.8"], "198.51.100.9", {}, None, id="ip-outside-ip-named-job"),
    ],
)
def test_ray_oom_kill_blames_the_reported_job_node_not_the_logging_node(
    app_tst_bldr, simple_job_factory, lines, event_type, nodes, ip, mapping, expected_node
):
    job_info = simple_job_factory(nodes=nodes)
    # Ray forwards the kill through the driver, so every line is stored under the head node.
    entries = [{"body": line.format(ip=ip), "resources": [{"kind": "node", "hostname": nodes[0]}]} for line in lines]
    with hostname_mapping(mapping):
        result = app_tst_bldr(job_info, entries=entries)
    rows = result.event_stream.query_raw(
        "SELECT et.name, e.payload FROM events e JOIN event_types et ON e.event_type = et.id "
        "JOIN rules r ON e.source_rule = r.id "
        "WHERE et.name IN ('Attribution.node.bad', 'Attribution.node.interesting') "
        "AND r.name IN ('RayMemoryMonitorOomKill', 'RayletOomKillSummary')",
        [],
    )
    assert [(name, json.loads(payload)) for name, payload in rows] == [
        (event_type, {"node": expected_node, "symptom": "OOM kill of user task"})
    ]
