# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Exercise SkyPilot placement across queue reads, recovery and teardown."""

from dataclasses import replace
from datetime import UTC, datetime
from unittest.mock import Mock, patch

import pytest

from attribution_blueprint.connectors.execution_contexts.skypilot import SkyPilotClient
from attribution_blueprint.connectors.execution_contexts.skypilot.client import LivePlacement, SkyPilotError
from attribution_blueprint.connectors.metrics.promql.client import PrometheusClient, PromQLStatusError
from attribution_blueprint.polling.skypilot import (
    DiscoveredAttempt,
    PodObservation,
    SkyPilotPlacementResolver,
    SkyPilotSourceAdapter,
)
from attribution_blueprint.polling.skypilot.attempts import Attempt

START = datetime.fromtimestamp(100, UTC)
END = datetime.fromtimestamp(110, UTC)
RUN = DiscoveredAttempt("example", 42, "research", "west", Attempt(0, START, END, "FAILED", None), "train")
TASK = dict(job_id=42, task_id=0, cloud="Kubernetes", region="west", workspace="a", status="RUNNING")
SERVICES = {"head": "head.work.svc.cluster.local"}
LIVE = LivePlacement(START, START, "launch", tuple(SERVICES.items()))
OBS = PodObservation("example", "research", "west", 42, 0, LIVE)
LABELS_ONLY = replace(OBS, placement=replace(LIVE, services=()))
POD = {"cluster": "test", "namespace": "work", "uid": "a", "pod": "head"}
HEAD = dict(POD, label_skypilot_cluster_name="launch")
WORKER = dict(POD, uid="b", pod="worker", node="gpu-2")
NODE = dict(POD, node="gpu-1")
ANNOTATED = dict(POD, annotation_skypilot_managed_job_id="42", annotation_skypilot_managed_job_name="train")
WORKSPACES = {"a": {"name": "research"}}


def resolver(client: PrometheusClient) -> SkyPilotPlacementResolver:
    return SkyPilotPlacementResolver(client=client, region="west", cluster="test", namespace="work")


def metrics(*responses) -> Mock:
    client = Mock(spec=PrometheusClient)
    client.query.side_effect = [[{"metric": labels} for labels in group] for group in responses]
    return client


def gpu(count: object, *, container: str = "main", **labels) -> dict:
    return {"metric": {**NODE, "container": container, **labels}, "value": [110, count]}


def source(request: Mock) -> SkyPilotSourceAdapter:
    sky = SkyPilotClient(workspace="research", region="west", request=request)
    return SkyPilotSourceAdapter(source="example", client=sky)


def test_recovery_uses_distinct_pod_uids_in_separate_attempt_windows() -> None:
    """Retain two live observations, then replay after both service maps disappear."""
    task = dict(TASK, internal_services=SERVICES)
    events = [
        dict(task_id=0, timestamp=130, new_status="SUCCEEDED"),
        dict(task_id=0, timestamp=120, new_status="RUNNING"),
        dict(task_id=0, timestamp=110, new_status="RECOVERING"),
        dict(task_id=0, timestamp=100, new_status="RUNNING"),
    ]
    done = dict(TASK, status="SUCCEEDED", end_at=130, internal_services=None)
    request = Mock(
        side_effect=[
            WORKSPACES,
            ([task], 1),
            events[3:],
            WORKSPACES,
            ([task], 1),
            events[1:],
            WORKSPACES,
            ([done], 1),
            events,
        ]
    )
    adapter = source(request)
    with patch("attribution_blueprint.connectors.execution_contexts.skypilot.client.datetime", wraps=datetime) as clock:
        clock.now.side_effect = [datetime.fromtimestamp(t, UTC) for t in (101, 102, 121, 122)]
        assert adapter.discover_by_ids(["42"]) == []
        saved = adapter.pod_observations
        (first,) = adapter.discover_by_ids(["42"])
        second_poll = adapter.pod_observations
        assert resolver(metrics()).resolve(first, observations=second_poll) is None
    replayed, second = adapter.discover_by_time_range(START, datetime.fromtimestamp(131, UTC))
    assert replayed == first
    assert not adapter.pod_observations
    assert {"internal_services", "status"} <= set(request.call_args_list[1].args[1]["fields"])
    client = Mock(spec=PrometheusClient)
    client.query.side_effect = [
        [{"metric": NODE}],
        [gpu("8")],
        [{"metric": dict(NODE, uid="c", node="gpu-2")}],
        [gpu("4", uid="c", node="gpu-2")],
    ]
    lookup = resolver(client)
    observations = saved + second_poll
    before = lookup.resolve(first, observations=observations)
    after = lookup.resolve(second, observations=observations)
    assert before.execution_id == first.execution_id
    assert after.execution_id == second.execution_id
    assert (before.cluster, before.namespace) == ("test", "work")
    assert before.pods == (dict(pod_uid="a", pod_name="head", node_name="gpu-1", source="prometheus", gpus=8),)
    assert after.pods == (dict(pod_uid="c", pod_name="head", node_name="gpu-2", source="prometheus", gpus=4),)
    queries = [call.kwargs["query"] for call in client.query.call_args_list]
    assert 'pod=~"head"' in queries[0]
    assert 'uid=~"a"' in queries[1]
    assert 'uid=~"c"' in queries[3]
    assert all("[10000ms] @ 109.999" in query for query in queries[:2])
    assert all("[10000ms] @ 129.999" in query for query in queries[2:])


@pytest.mark.parametrize(
    "changes",
    [
        {"status": "RECOVERING"},
        {"end_at": 110},
        {"internal_services": None},
        {"internal_services": []},
        {"internal_services": {**SERVICES, "worker": None}},
    ],
)
def test_ignore_inactive_or_incomplete_services(changes) -> None:
    row = {**TASK, "internal_services": SERVICES, **changes}
    adapter = source(Mock(side_effect=[WORKSPACES, ([row], 1), []]))
    adapter.discover_by_ids(["42"])
    assert adapter.pod_observations == ()


@pytest.mark.parametrize(
    "changes",
    [
        {"source": "other"},
        {"region": "east"},
        {"workspace": "other"},
        {"job_id": 1},
        {"task_id": 1},
        {"placement": replace(LIVE, finished=END)},
        {"placement": replace(LIVE, started=datetime.fromtimestamp(99, UTC))},
    ],
)
def test_ignore_unrelated_or_boundary_crossing_reads(changes) -> None:
    client = metrics()
    run = replace(RUN, task_name=None)
    assert resolver(client).resolve(run, observations=[replace(OBS, **changes)]) is None
    client.query.assert_not_called()


def test_ignore_ambiguous_or_wrong_namespace_services() -> None:
    other = replace(OBS, placement=replace(LIVE, services=(("head", "head.other.svc.cluster.local"),)))
    client = metrics()
    assert resolver(client).resolve(RUN, observations=[other]) is None
    assert resolver(client).resolve(RUN, observations=[other, OBS]) is None
    client.query.assert_not_called()


def test_cluster_label_when_services_missing() -> None:
    client = metrics([HEAD, dict(HEAD, namespace="other", uid="other")], [NODE], [])
    result = resolver(client).resolve(RUN, observations=[LABELS_ONLY])
    assert result.pods[0]["gpus"] is None
    assert 'label_skypilot_cluster_name="launch"' in client.query.call_args_list[0].kwargs["query"]


def test_task_annotations_identify_deleted_cluster_and_exclude_other_tasks() -> None:
    task = dict(TASK, task_name="train", status="FAILED")
    events = [dict(task_id=0, timestamp=110, new_status="FAILED"), dict(task_id=0, timestamp=100, new_status="RUNNING")]
    request = Mock(side_effect=[WORKSPACES, ([task], 1), events])
    (run,) = source(request).discover_by_ids(["42"])
    assert "task_name" in request.call_args_list[1].args[1]["fields"]
    client = metrics([ANNOTATED, dict(ANNOTATED, uid="b", annotation_skypilot_managed_job_name="other")], [NODE], [])
    result = resolver(client).resolve(run)
    assert [p["pod_uid"] for p in result.pods] == ["a"]
    query = client.query.call_args_list[0].kwargs["query"]
    assert 'annotation_skypilot_managed_job_id="42"' in query
    assert 'annotation_skypilot_managed_job_name="train"' in query


def test_conflicting_task_metadata_stops_discovery() -> None:
    rows = [dict(TASK, task_name="train"), dict(TASK, task_name="other")]
    adapter = source(Mock(side_effect=[WORKSPACES, (rows, 1)]))
    with pytest.raises(SkyPilotError, match="Conflicting"):
        adapter.discover_by_ids(["42"])
    assert adapter.discovery_incomplete


def test_failed_scan_clears_previous_observations() -> None:
    task = dict(TASK, cluster_name_on_cloud="launch")
    adapter = source(Mock(side_effect=[WORKSPACES, ([task], 1), [], WORKSPACES, RuntimeError("unavailable")]))
    adapter.discover_by_time_range(START, END)
    assert adapter.pod_observations[0].placement.cluster_name == "launch"
    with pytest.raises(RuntimeError, match="unavailable"):
        adapter.discover_by_time_range(START, END)
    assert not adapter.pod_observations
    assert adapter.discovery_incomplete


@pytest.mark.parametrize("bad", [dict(ANNOTATED, uid=""), dict(ANNOTATED, pod="other"), dict(ANNOTATED, uid="b")])
def test_reject_incomplete_or_ambiguous_annotation_membership(bad) -> None:
    assert resolver(metrics([ANNOTATED, bad])).resolve(RUN) is None


def test_resolver_requires_a_namespace() -> None:
    with pytest.raises(SkyPilotError, match="namespace"):
        SkyPilotPlacementResolver(client=metrics(), region="west", cluster="test", namespace=" ")


def test_no_membership_samples_leave_placement_unresolved() -> None:
    client = metrics([], [])
    assert resolver(client).resolve(RUN, observations=[LABELS_ONLY]) is None
    assert client.query.call_count == 2


@pytest.mark.parametrize(
    "nodes",
    [
        [],
        [NODE, dict(NODE, node="other")],
        [dict(NODE, pod="other")],
        [dict(NODE, node="")],
        [NODE, dict(NODE, uid="new")],
        [dict(NODE, uid="")],
        [dict(NODE, namespace="other")],
    ],
)
def test_unresolved_or_conflicting_nodes_never_return_partial_placement(nodes) -> None:
    assert resolver(metrics(nodes)).resolve(RUN, observations=[OBS]) is None


def test_worker_names_must_all_resolve_and_gpu_requests_are_per_uid() -> None:
    services = LIVE.services + (("worker", "worker.work.svc.cluster.local"),)
    obs = replace(OBS, placement=replace(LIVE, services=services))
    assert resolver(metrics([NODE])).resolve(RUN, observations=[obs]) is None
    client = Mock(spec=PrometheusClient)
    client.query.side_effect = [
        [{"metric": NODE}, {"metric": NODE}, {"metric": WORKER}],
        [gpu("2"), gpu("8", uid="b", node="gpu-2", pod="worker")],
    ]
    result = resolver(client).resolve(RUN, observations=[obs, obs])
    assert [p["gpus"] for p in result.pods] == [2, 8]


def test_scope_mismatch_is_rejected_before_querying() -> None:
    client = metrics()
    with pytest.raises(SkyPilotError, match="region"):
        resolver(client).resolve(replace(RUN, region="east"))
    client.query.assert_not_called()


def test_millisecond_samples_inside_fractional_boundaries_only() -> None:
    attempt = replace(RUN.attempt, start=START.replace(microsecond=1), end=END.replace(microsecond=1))
    client = metrics([ANNOTATED], [NODE], [])
    assert resolver(client).resolve(replace(RUN, attempt=attempt))
    assert "[10000ms] @ 110.000" in client.query.call_args.kwargs["query"]


def test_no_representable_sample_does_not_expand_the_window() -> None:
    attempt = replace(RUN.attempt, start=START.replace(microsecond=1), end=START.replace(microsecond=999))
    client = metrics()
    assert resolver(client).resolve(replace(RUN, attempt=attempt)) is None
    client.query.assert_not_called()


def test_backend_error_propagates_instead_of_appearing_unresolved() -> None:
    client = PrometheusClient(endpoint="https://example.invalid")
    response = Mock()
    response.json.return_value = {"status": "error", "errorType": "timeout"}
    client.session.post = Mock(return_value=response)
    with pytest.raises(PromQLStatusError):
        resolver(client).resolve(RUN)


def test_gpu_requests_sum_containers_once_and_exclude_unrelated_samples() -> None:
    client = Mock(spec=PrometheusClient)
    client.query.side_effect = [
        [{"metric": NODE}],
        [
            gpu("4"),
            gpu("4", bound="min"),
            gpu("4", instance="duplicate"),
            gpu("2", container="sidecar"),
            gpu("8", node="wrong"),
            gpu("8", cluster="other"),
            gpu("8", uid="other"),
            gpu("8", pod="worker"),
        ],
    ]
    result = resolver(client).resolve(RUN, observations=[OBS])
    assert result.pods[0]["gpus"] == 6
    query = client.query.call_args.kwargs["query"]
    assert "kube_pod_container_resource_requests{" in query
    assert 'resource="nvidia_com_gpu"' in query
    assert "max_over_time" in query and "min_over_time" in query


@pytest.mark.parametrize(
    "samples, expected",
    [
        ([], None),
        ([gpu("0")], 0),
        ([gpu("4"), gpu("8", bound="min"), gpu("1", container="other")], None),
        ([gpu("4"), gpu("8", container="")], None),
    ],
)
def test_missing_or_conflicting_requests_never_become_partial_totals(samples, expected) -> None:
    client = Mock(spec=PrometheusClient)
    client.query.side_effect = [[{"metric": NODE}], samples]
    result = resolver(client).resolve(RUN, observations=[OBS])
    assert result.pods[0]["gpus"] == expected


@pytest.mark.parametrize("count", ["NaN", "-1", "1.5", "invalid", True])
def test_invalid_gpu_counts_are_rejected(count: str | bool) -> None:
    client = Mock(spec=PrometheusClient)
    client.query.side_effect = [[{"metric": NODE}], [gpu(count)]]
    with pytest.raises(SkyPilotError, match="GPU"):
        resolver(client).resolve(RUN, observations=[OBS])
