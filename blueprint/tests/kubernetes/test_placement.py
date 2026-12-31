# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Exercise Kubernetes pod lookups without scheduler-specific inputs."""

from datetime import UTC, datetime
from unittest.mock import Mock

import pytest

from attribution_blueprint.connectors.metrics.promql.client import PrometheusClient, PromQLStatusError
from attribution_blueprint.kubernetes.placement import PlacementError, PodPlacementLookup

START = datetime.fromtimestamp(100, UTC)
END = datetime.fromtimestamp(110, UTC)
POD = {"cluster": "test", "namespace": "work", "uid": "a", "pod": "head"}
WORKER = dict(POD, uid="b", pod="worker", node="gpu-2")
NODE = dict(POD, node="gpu-1")


def lookup(client: PrometheusClient, start: datetime = START, end: datetime = END) -> PodPlacementLookup:
    return PodPlacementLookup(client=client, cluster="test", namespace="work", start=start, end=end)


def metrics(*responses) -> Mock:
    client = Mock(spec=PrometheusClient)
    client.query.side_effect = [[{"metric": labels} for labels in group] for group in responses]
    return client


def gpu(count: object, *, container: str = "main", **labels) -> dict:
    return {"metric": {**NODE, "container": container, **labels}, "value": [110, count]}


def test_uid_lookup_requires_exact_names_and_returns_all_pods_in_uid_order() -> None:
    client = metrics([WORKER, NODE, NODE, dict(NODE, uid="replacement")], [])
    pods = lookup(client).by_uid({"b": "worker", "a": "head"})
    assert [(p["pod_uid"], p["node_name"], p["gpus"]) for p in pods] == [("a", "gpu-1", None), ("b", "gpu-2", None)]
    assert 'uid=~"a|b"' in client.query.call_args_list[0].kwargs["query"]
    assert not lookup(metrics([dict(NODE, uid="b"), dict(WORKER, uid="a")])).by_uid({"a": "head", "b": "worker"})


def test_empty_or_ambiguous_membership_never_queries_prometheus() -> None:
    client = metrics()
    query = lookup(client)
    assert not query.by_name(set())
    assert not query.by_name({" "})
    assert not query.by_uid({})
    assert not query.by_uid({"": "head"})
    assert not query.by_uid({"a": "head", "b": "head"})
    client.query.assert_not_called()


def test_require_a_scoped_time_window() -> None:
    with pytest.raises(PlacementError, match="cluster"):
        PodPlacementLookup(client=metrics(), cluster="", namespace="work", start=START, end=END)
    with pytest.raises(ValueError, match="tz-aware"):
        lookup(metrics(), start=START.replace(tzinfo=None))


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
    assert lookup(metrics(nodes)).by_name({"head"}) == ()


def test_millisecond_samples_inside_fractional_boundaries_only() -> None:
    client = metrics([NODE], [])
    assert lookup(client, START.replace(microsecond=1), END.replace(microsecond=1)).by_name({"head"})
    assert "[9999ms] @ 110.000" in client.query.call_args.kwargs["query"]
    assert "== 100.001" in client.query.call_args.kwargs["query"]


def test_no_representable_sample_does_not_expand_the_window() -> None:
    client = metrics()
    query = lookup(client, START.replace(microsecond=1), START.replace(microsecond=999))
    assert not query.by_name({"head"})
    client.query.assert_not_called()
    with pytest.raises(PlacementError, match="millisecond"):
        query.samples("kube_pod_info")


def test_single_millisecond_requires_an_exact_sample_without_lookback() -> None:
    client = metrics([NODE], [])
    assert lookup(client, START, START.replace(microsecond=1)).by_name({"head"})
    for call in client.query.call_args_list:
        query = call.kwargs["query"]
        assert "timestamp(" in query and "== 100.000" in query and "@ 100.000" in query
        assert "_over_time" not in query


def test_creation_boundary_must_not_follow_the_attempt_start() -> None:
    with pytest.raises(PlacementError, match="boundary"):
        PodPlacementLookup(client=metrics(), cluster="test", namespace="work", start=START, end=END, created_since=END)


def after_recovery(client: PrometheusClient) -> PodPlacementLookup:
    return PodPlacementLookup(
        client=client,
        cluster="test",
        namespace="work",
        start=START,
        end=END,
        created_since=datetime.fromtimestamp(90.5, UTC),
    )


@pytest.mark.parametrize("missing", ["creation", "placement", "neither"])
def test_reused_name_requires_one_verified_current_uid(missing: str) -> None:
    client = Mock(spec=PrometheusClient)
    replacement = dict(NODE, uid="replacement", node="gpu-2")

    def query(*, name, **kwargs):
        if name == "kubernetes_pod_info":
            return [{"metric": NODE}] if missing == "placement" else [{"metric": NODE}, {"metric": replacement}]
        if name == "kubernetes_pod_created":
            rows = [{"metric": POD, "value": [105, "95"]}]
            if missing != "creation":
                rows.append({"metric": replacement, "value": [105, "99"]})
            return rows
        return [gpu("8")]

    client.query.side_effect = query
    assert after_recovery(client).by_name({"head"}) == ()
    assert [call.kwargs["name"] for call in client.query.call_args_list] == [
        "kubernetes_pod_info",
        "kubernetes_pod_created",
    ]


@pytest.mark.parametrize("value", [None, [105, "invalid"], [105, "NaN"], [105, "90"], [105, "111"], [105, "89"]])
def test_unverified_or_prior_pod_is_never_used_after_recovery(value) -> None:
    client = Mock(spec=PrometheusClient)
    client.query.side_effect = [[{"metric": NODE}], [{"metric": POD, "value": value}]]
    assert not after_recovery(client).by_name({"head"})
    assert client.query.call_count == 2


def test_missing_or_conflicting_creation_metadata_leaves_all_pods_unresolved() -> None:
    client = Mock(spec=PrometheusClient)
    head = {"metric": POD, "value": [105, "95"]}
    client.query.side_effect = [
        [head, dict(head, metric=dict(WORKER, namespace="other"))],
        [{"metric": NODE}, {"metric": WORKER}],
        [head],
        [head, dict(head, value=[105, "96"])],
        [{"metric": NODE}],
        [dict(head, metric=dict(POD, uid=""))],
    ]
    assert not after_recovery(client).by_uid({"a": "head", "b": "worker"})
    assert not after_recovery(client).by_name({"head", "worker"})
    assert not after_recovery(client).by_uid({"a": "head"})
    assert not after_recovery(client).by_name({"head"})


@pytest.mark.parametrize("by_name", [False, True], ids=["known-uids", "service-name"])
def test_only_the_new_uid_survives_name_reuse_across_recovery(by_name: bool) -> None:
    client = Mock(spec=PrometheusClient)
    old = {"metric": dict(POD, uid="old"), "value": [105, "89"]}
    new = {"metric": POD, "value": [105, "91"]}
    births = [old, new, new, dict(new, metric=WORKER)]
    if by_name:
        # A stale UID can have a creation record but no placement in this window.
        client.query.side_effect = [[{"metric": NODE}], births, [gpu("8")]]
        pods = after_recovery(client).by_name({"head"})
    else:
        client.query.side_effect = [births, [{"metric": NODE}], [gpu("8")]]
        pods = after_recovery(client).by_uid({"a": "head", "old": "head"})
    assert [(p["pod_uid"], p["gpus"]) for p in pods] == [("a", 8)]


def test_backend_error_propagates_instead_of_appearing_unresolved() -> None:
    client = PrometheusClient(endpoint="https://example.invalid")
    response = Mock()
    response.json.return_value = {"status": "error", "errorType": "timeout"}
    client.session.post = Mock(return_value=response)
    with pytest.raises(PromQLStatusError):
        lookup(client).by_name({"head"})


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
    result = lookup(client).by_name({"head"})
    assert result[0]["gpus"] == 6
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
    result = lookup(client).by_name({"head"})
    assert result[0]["gpus"] == expected


@pytest.mark.parametrize("count", ["NaN", "-1", "1.5", "invalid", True])
def test_invalid_gpu_counts_are_rejected(count: str | bool) -> None:
    client = Mock(spec=PrometheusClient)
    client.query.side_effect = [[{"metric": NODE}], [gpu(count)]]
    with pytest.raises(PlacementError, match="GPU"):
        lookup(client).by_name({"head"})
