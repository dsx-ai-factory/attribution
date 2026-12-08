# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import contextlib
import json
from datetime import datetime, timezone

import pytest
import requests

from attribution_blueprint.connectors.auth import MTLSAuth, TokenAuth
from attribution_blueprint.connectors.metrics.promql import PromQLMetricsConnector
from attribution_blueprint.connectors.metrics.promql.client import PromQLStatusError
from attribution_blueprint.exceptions import MCAError, PartialCollectionError
from attribution_blueprint.types import Source


def _ctx(nodes=("node001", "node002")):
    return {
        "id": "sluid-123",
        "nodes": list(nodes),
        "start_time": datetime(2026, 5, 1, 12, 0, 0, tzinfo=timezone.utc),
        "end_time": datetime(2026, 5, 1, 12, 30, 0, tzinfo=timezone.utc),
    }


def _mock_response(mocker, result, status: str = "success", error: str | None = None):
    fake = mocker.Mock()
    payload: dict = {"status": status, "data": {"result": result}}
    if error is not None:
        payload["error"] = error
    fake.json.return_value = payload
    fake.raise_for_status = mocker.Mock()
    return mocker.patch("requests.Session.post", return_value=fake)


def test_status_error_of_every_query_fails_the_collection(mocker):
    """Prometheus error JSON (HTTP 200 with status:"error") must not look like zero results:
    that masks misconfigured queries and Mimir resource limits. When every query fails, collection fails."""
    _mock_response(mocker, [], status="error", error="query timeout")
    conn = PromQLMetricsConnector(
        endpoint="https://prom.example",
        auth=TokenAuth("tok"),
        cluster="c",
        source=Source.NODE_METRICS,
        templates={Source.NODE_METRICS: {"m": "{name}", "skipped": "{missing}"}},
    )
    with pytest.raises(PromQLStatusError):
        conn.collect(_ctx())


def test_one_failed_query_makes_the_collection_partial_and_keeps_the_rest(mocker):
    good = mocker.Mock(raise_for_status=mocker.Mock())
    good.json.return_value = {
        "status": "success",
        "data": {"resultType": "matrix", "result": [{"metric": {"net_host_name": "n1"}, "values": [[1, "2"]]}]},
    }
    bad = mocker.Mock(raise_for_status=mocker.Mock())
    bad.json.return_value = {"status": "error", "error": "query timeout"}
    mocker.patch("requests.Session.post", side_effect=[good, bad])
    conn = PromQLMetricsConnector(
        endpoint="https://prom.example",
        auth=TokenAuth("tok"),
        cluster="c",
        source=Source.NODE_METRICS,
        templates={Source.NODE_METRICS: {"a": "{name}", "b": "{name}"}},
    )
    with pytest.raises(PartialCollectionError, match="query 'b': returned status='error'") as error:
        conn.collect(_ctx(nodes=("n1",)))
    assert len(error.value.observations) == 1


def test_substitutes_name_cluster_and_nodes(mocker):
    post = _mock_response(mocker, [])
    conn = PromQLMetricsConnector(
        endpoint="https://prom.example/",
        auth=TokenAuth("tok"),
        cluster="example-cluster",
        source=Source.NODE_METRICS,
        templates={Source.NODE_METRICS: {"my_metric": '{name}{{s_cluster="{cluster}", net_host_name=~"{nodes}"}}'}},
    )
    conn.collect(_ctx(nodes=("n1", "n2")))
    args, kwargs = post.call_args
    assert args[0] == "https://prom.example/api/v1/query_range"
    assert kwargs["data"]["query"] == 'my_metric{s_cluster="example-cluster", net_host_name=~"n1|n2"}'


def test_node_regex_does_not_backslash_escape_hyphens(mocker):
    post = _mock_response(mocker, [])
    conn = PromQLMetricsConnector(
        endpoint="https://prom.example/",
        auth=TokenAuth("tok"),
        cluster="example-cluster",
        source=Source.NODE_METRICS,
        templates={Source.NODE_METRICS: {"my_metric": "{name}{{net_host_name=~`{nodes}`}}"}},
    )

    conn.collect(_ctx(nodes=("example-node-014", "host.example.com")))

    query = post.call_args.kwargs["data"]["query"]
    assert "\\-" not in query
    assert "example-node-014" in query
    assert r"host\.example\.com" in query


def test_uses_seconds_for_time_window(mocker):
    post = _mock_response(mocker, [])
    conn = PromQLMetricsConnector(
        endpoint="https://prom.example",
        auth=TokenAuth("tok"),
        cluster="c",
        source=Source.NODE_METRICS,
        templates={Source.NODE_METRICS: {"m": "{name}"}},
    )
    ctx = _ctx()
    conn.collect(ctx)
    _, kwargs = post.call_args
    assert kwargs["data"]["start"] == int(ctx["start_time"].timestamp())
    assert kwargs["data"]["end"] == int(ctx["end_time"].timestamp())
    assert kwargs["data"]["step"] == 60


def test_step_seconds_is_configurable(mocker):
    post = _mock_response(mocker, [])
    conn = PromQLMetricsConnector(
        endpoint="https://prom.example",
        auth=TokenAuth("tok"),
        cluster="c",
        source=Source.NODE_METRICS,
        templates={Source.NODE_METRICS: {"m": "{name}"}},
        step_seconds=15,
    )
    conn.collect(_ctx())
    _, kwargs = post.call_args
    assert kwargs["data"]["step"] == 15


def test_returns_empty_when_no_nodes_in_context(mocker):
    post = _mock_response(mocker, [])
    conn = PromQLMetricsConnector(
        endpoint="https://prom.example",
        auth=TokenAuth("tok"),
        cluster="c",
        source=Source.NODE_METRICS,
        templates={Source.NODE_METRICS: {"m": "{name}"}},
    )
    ctx = _ctx()
    ctx["nodes"] = []
    assert conn.collect(ctx) == []
    assert post.call_count == 0


def test_returns_empty_when_backend_has_no_data(mocker):
    _mock_response(mocker, [])
    conn = PromQLMetricsConnector(
        endpoint="https://prom.example",
        auth=TokenAuth("tok"),
        cluster="c",
        source=Source.NODE_METRICS,
        templates={Source.NODE_METRICS: {"m": "{name}"}},
    )
    assert conn.collect(_ctx()) == []


def test_body_is_one_timeseries_entry_per_sample(mocker):
    series_a = [
        {
            "metric": {"net_host_name": "node001", "s_cluster": "c", "device": "mlx5_0"},
            "values": [["1744734450", "1"], ["1744734510", "6253.417646976346"]],
        }
    ]
    series_b = [
        {
            "metric": {"net_host_name": "node002", "s_cluster": "c"},
            "values": [["1744734450", "0"]],
        }
    ]
    fake1 = mocker.Mock()
    fake1.json.return_value = {"status": "success", "data": {"result": series_a}}
    fake1.raise_for_status = mocker.Mock()
    fake2 = mocker.Mock()
    fake2.json.return_value = {"status": "success", "data": {"result": series_b}}
    fake2.raise_for_status = mocker.Mock()
    mocker.patch("requests.Session.post", side_effect=[fake1, fake2])

    conn = PromQLMetricsConnector(
        endpoint="https://prom.example",
        auth=TokenAuth("tok"),
        cluster="c",
        source=Source.NODE_METRICS,
        templates={Source.NODE_METRICS: {"link_down": "{name}", "up": "{name}"}},
    )
    ctx = _ctx()
    obs = conn.collect(ctx)
    assert len(obs) == 1
    o = obs[0]
    assert o["context"] == {
        "time_interval": {"start": ctx["start_time"], "end": ctx["end_time"]},
        "source": Source.NODE_METRICS,
    }
    decoded = json.loads(o["body"])
    assert decoded == [
        {
            "ts": 1744734450_000_000_000,
            "resources": [{"kind": "node", "hostname": "node001"}],
            "body": (
                "time: 1744734450, metric_name: link_down, metric_value: 1, threshold: None, "
                "cluster: c, node: node001, component: mlx5_0"
            ),
        },
        {
            "ts": 1744734510_000_000_000,
            "resources": [{"kind": "node", "hostname": "node001"}],
            "body": (
                "time: 1744734510, metric_name: link_down, metric_value: 6253.417646976346, threshold: None, "
                "cluster: c, node: node001, component: mlx5_0"
            ),
        },
        {
            "ts": 1744734450_000_000_000,
            "resources": [{"kind": "node", "hostname": "node002"}],
            "body": "time: 1744734450, metric_name: up, metric_value: 0, threshold: None, cluster: c, node: node002, component: None",
        },
    ]


def test_skips_series_without_node_label(mocker):
    _mock_response(
        mocker,
        [
            {"metric": {"s_cluster": "c"}, "values": [["1", "1"]]},
            {"metric": {"net_host_name": "n1"}, "values": [["2", "5"]]},
        ],
    )
    conn = PromQLMetricsConnector(
        endpoint="https://prom.example",
        auth=TokenAuth("tok"),
        cluster="c",
        source=Source.NODE_METRICS,
        templates={Source.NODE_METRICS: {"m": "{name}"}},
    )
    obs = conn.collect(_ctx())
    body = json.loads(obs[0]["body"])
    assert [e["resources"] for e in body] == [[{"kind": "node", "hostname": "n1"}]]


def test_mtls_auth_sets_session_cert():
    conn = PromQLMetricsConnector(
        endpoint="https://prom.example",
        auth=MTLSAuth(cert_path="/c", key_path="/k", ca_cert_path="/ca"),
        cluster="c",
        source=Source.NODE_METRICS,
        templates={Source.NODE_METRICS: {"m": "{name}"}},
    )
    assert conn._session.cert == ("/c", "/k")
    assert conn._session.verify == "/ca"


def test_token_auth_sets_authorization_header():
    conn = PromQLMetricsConnector(
        endpoint="https://prom.example",
        auth=TokenAuth("tok", org_id="tenant-42"),
        cluster="c",
        source=Source.NODE_METRICS,
        templates={Source.NODE_METRICS: {"m": "{name}"}},
    )
    assert conn._session.headers["Authorization"] == "Bearer tok"
    assert conn._session.headers["X-Scope-OrgID"] == "tenant-42"


def test_auth_is_optional():
    conn = PromQLMetricsConnector(
        endpoint="https://prom.example",
        cluster="c",
        source=Source.NODE_METRICS,
        templates={Source.NODE_METRICS: {"m": "{name}"}},
    )
    assert "Authorization" not in conn._session.headers
    assert "X-Scope-OrgID" not in conn._session.headers


def test_source_without_templates_raises():
    with pytest.raises(ValueError, match="no templates registered"):
        PromQLMetricsConnector(
            endpoint="https://prom.example",
            auth=TokenAuth("tok"),
            cluster="c",
            source=Source.NODE_METRICS,
            templates={},
        )


def test_bundled_templates_render_with_no_overrides(mocker):
    post = _mock_response(mocker, [])
    conn = PromQLMetricsConnector(
        endpoint="https://prom.example",
        auth=TokenAuth("tok"),
        cluster="example-cluster",
        source=Source.NODE_METRICS,
    )
    conn.collect(_ctx(nodes=("n1",)))
    # All four bundled queries should fire: link_downed, carrier_down,
    # ib_roce_adp_retrans, up. Carrier_down is the second link-down(east-west)
    # signal alongside infiniband_link_downed - attribution_lib registers
    # both with the same symptom type; missing it leaves a dead symptom path.
    assert post.call_count == 4
    queries = [call.kwargs["data"]["query"] for call in post.call_args_list]
    assert any("node_infiniband_link_downed_total" in q for q in queries)
    assert any("node_network_carrier_down_changes_total" in q for q in queries)
    assert any("ib_roce_adp_retrans" in q for q in queries)
    assert any('s_cluster="example-cluster"' in q for q in queries)
    assert any("net_host_name=~`n1`" in q for q in queries)


def test_bundled_carrier_down_template_uses_changes_threshold_gt_zero(mocker):
    """attribution_lib's nm_carrier_down_changes treats value > 0 as a
    link-flap; the template must surface only points where the counter
    actually changed, mirroring the infiniband link-down query shape."""
    post = _mock_response(mocker, [])
    conn = PromQLMetricsConnector(
        endpoint="https://prom.example",
        auth=TokenAuth("tok"),
        cluster="c",
        source=Source.NODE_METRICS,
    )
    conn.collect(_ctx(nodes=("n1",)))
    queries = [call.kwargs["data"]["query"] for call in post.call_args_list]
    carrier = [q for q in queries if "node_network_carrier_down_changes_total" in q]
    assert carrier, "no node_network_carrier_down_changes_total query rendered"
    assert "changes(" in carrier[0]
    assert "> 0" in carrier[0]


@pytest.mark.parametrize("bundled", [True, False])
@pytest.mark.parametrize(
    ("nodes", "regex"),
    [
        (("host.example.com",), r"host\.example\.com"),
        (("host.example.com", "host[01].cluster"), r"host\.example\.com|host\[01\]\.cluster"),
    ],
)
def test_node_names_are_regex_escaped(mocker, bundled, nodes, regex):
    """FQDN hostnames must not over-match under `=~` - `.` is regex 'any char'."""
    post = _mock_response(mocker, [])
    conn = PromQLMetricsConnector(
        endpoint="https://prom.example",
        auth=TokenAuth("tok"),
        cluster="c",
        source=Source.NODE_METRICS,
        **({} if bundled else {"templates": {Source.NODE_METRICS: {"m": "{name}{{net_host_name=~`{nodes}`}}"}}}),
    )
    conn.collect(_ctx(nodes=nodes))
    # `.` and `[`, `]` must be escaped; the pipe between alternates stays.
    for call in post.call_args_list:
        query = call.kwargs["data"]["query"]
        assert f"net_host_name=~`{regex}`" in query
        assert "host.example.com" not in query


def test_cluster_falls_back_to_self_cluster_when_label_dropped(mocker):
    """`max by (net_host_name) (...)` drops s_cluster; entry["cluster"] should still be set."""
    _mock_response(
        mocker,
        [
            # Aggregated series - only net_host_name survives.
            {"metric": {"net_host_name": "n1"}, "values": [["1744734450", "1"]]},
        ],
    )
    conn = PromQLMetricsConnector(
        endpoint="https://prom.example",
        auth=TokenAuth("tok"),
        cluster="example-cluster",
        source=Source.NODE_METRICS,
        templates={Source.NODE_METRICS: {"up": "{name}"}},
    )
    obs = conn.collect(_ctx(nodes=("n1",)))
    body = json.loads(obs[0]["body"])
    assert len(body) == 1
    assert "cluster: example-cluster," in body[0]["body"]


def _cluster_connector(**kwargs):
    return PromQLMetricsConnector(
        endpoint="https://prom.example",
        cluster="cluster-a",
        source=Source.NODE_METRICS,
        templates={Source.NODE_METRICS: {"up": '{name}{{{cluster_label}="{cluster}"}}'}},
        **kwargs,
    )


def _cluster_ctx(cluster=None):
    ctx = _ctx(nodes=("n1",))
    if cluster is not None:
        ctx["cluster"] = cluster
    return ctx


def _queries(post):
    return [call.kwargs["data"]["query"] for call in post.call_args_list]


@pytest.mark.parametrize("context_cluster", [None, "", "cluster-b"])
def test_cluster_from_context_disabled_uses_configured_cluster(mocker, context_cluster):
    post = _mock_response(mocker, [])

    _cluster_connector().collect(_cluster_ctx(context_cluster))

    assert _queries(post) == ['up{s_cluster="cluster-a"}']


def test_cluster_from_context_uses_each_context_cluster(mocker):
    post = _mock_response(mocker, [])
    conn = _cluster_connector(cluster_from_context=True, cluster_label="cluster")

    conn.collect(_cluster_ctx("cluster-b"))
    conn.collect(_cluster_ctx("cluster-c"))
    conn.collect(_cluster_ctx())

    assert _queries(post) == ['up{cluster="cluster-b"}', 'up{cluster="cluster-c"}', 'up{cluster="cluster-a"}']


@pytest.mark.parametrize("context_cluster", [None, "", 7])
def test_cluster_from_context_falls_back_without_context_cluster(mocker, context_cluster):
    post = _mock_response(mocker, [])

    _cluster_connector(cluster_from_context=True).collect(_cluster_ctx(context_cluster))

    assert _queries(post) == ['up{s_cluster="cluster-a"}']


@pytest.mark.parametrize(
    ("cluster_from_context", "expected"),
    [(False, "cluster-a"), (True, "cluster-b")],
)
def test_dropped_cluster_label_falls_back_to_queried_cluster(mocker, cluster_from_context, expected):
    _mock_response(mocker, [{"metric": {"net_host_name": "n1"}, "values": [["1744734450", "1"]]}])

    obs = _cluster_connector(cluster_from_context=cluster_from_context).collect(_cluster_ctx("cluster-b"))

    body = json.loads(obs[0]["body"])
    assert f"cluster: {expected}," in body[0]["body"]


@pytest.mark.parametrize("context_cluster", ['cluster-b", s_cluster=~".*', "cluster\\b", "cluster'b", "cluster\x7fb"])
def test_cluster_from_context_rejects_unsafe_context_cluster(mocker, context_cluster):
    post = _mock_response(mocker, [])

    with pytest.raises(ValueError, match="context cluster"):
        _cluster_connector(cluster_from_context=True).collect(_cluster_ctx(context_cluster))
    post.assert_not_called()


def test_a_template_missing_its_argument_makes_the_collection_partial(mocker):
    good = mocker.Mock(raise_for_status=mocker.Mock())
    good.json.return_value = {
        "status": "success",
        "data": {"resultType": "matrix", "result": [{"metric": {"net_host_name": "n1"}, "values": [[1, "2"]]}]},
    }
    mocker.patch("requests.Session.post", side_effect=[good])
    conn = PromQLMetricsConnector(
        endpoint="https://prom.example",
        auth=TokenAuth("tok"),
        cluster="c",
        source=Source.NODE_METRICS,
        templates={Source.NODE_METRICS: {"a": "{name}", "b": "{missing}"}},
    )
    with pytest.raises(PartialCollectionError, match="template 'b' is missing 'missing'") as error:
        conn.collect(_ctx(nodes=("n1",)))
    assert len(error.value.observations) == 1


def test_only_a_query_set_whose_every_template_is_skipped_is_a_configuration_error(mocker):
    mocker.patch("requests.Session.post", side_effect=[])
    conn = PromQLMetricsConnector(
        endpoint="https://prom.example", cluster="c", templates={Source.NODE_METRICS: {"a": "{x}", "b": "{y}"}}
    )
    with pytest.raises(
        MCAError, match="^no promql query template rendered: template 'a' is missing 'x'; template 'b' is missing 'y'$"
    ):
        conn.collect(_ctx())


def test_an_empty_query_set_runs_no_query_and_returns_no_observations(mocker):
    mocker.patch("requests.Session.post", side_effect=[])
    conn = PromQLMetricsConnector(endpoint="https://prom.example", cluster="c", templates={Source.NODE_METRICS: {}})
    assert conn.collect(_ctx()) == []


_NO_RESULT = "returned success without a result list"


@pytest.mark.parametrize(
    "body, reason",
    [
        ([1], "returned status=None"),
        ("not an envelope", "returned status=None"),
        ({"data": {"result": []}}, "returned status=None"),
        ({"status": "success", "data": [1]}, _NO_RESULT),
        ({"status": "success", "data": {"resultType": "matrix"}}, _NO_RESULT),
        ({"status": "success", "data": {"resultType": "matrix", "result": {"x": 1}}}, _NO_RESULT),
    ],
    ids=["array", "string", "no-status", "data-array", "no-result", "result-object"],
)
def test_a_malformed_response_fails_its_query_and_keeps_the_other_samples(mocker, body, reason):
    good = mocker.Mock(raise_for_status=mocker.Mock())
    good.json.return_value = {
        "status": "success",
        "data": {"resultType": "matrix", "result": [{"metric": {"net_host_name": "n1"}, "values": [[1, "2"]]}]},
    }
    odd = mocker.Mock(raise_for_status=mocker.Mock())
    odd.json.return_value = body
    mocker.patch("requests.Session.post", side_effect=[good, odd])
    conn = PromQLMetricsConnector(
        endpoint="https://prom.example",
        auth=TokenAuth("tok"),
        cluster="c",
        source=Source.NODE_METRICS,
        templates={Source.NODE_METRICS: {"a": "{name}", "b": "{name}"}},
    )
    with pytest.raises(PartialCollectionError) as error:
        conn.collect(_ctx(nodes=("n1",)))
    assert str(error.value) == f"query 'b': {reason}"
    assert len(error.value.observations) == 1


def test_a_success_with_an_empty_result_is_complete(mocker):
    empty = mocker.Mock(raise_for_status=mocker.Mock())
    empty.json.return_value = {"status": "success", "data": {"resultType": "matrix", "result": []}}
    mocker.patch("requests.Session.post", side_effect=[empty])
    conn = PromQLMetricsConnector(
        endpoint="https://prom.example",
        auth=TokenAuth("tok"),
        cluster="c",
        source=Source.NODE_METRICS,
        templates={Source.NODE_METRICS: {"a": "{name}"}},
    )
    assert conn.collect(_ctx(nodes=("n1",))) == []


def test_a_status_error_survives_pickling():
    import pickle

    error = pickle.loads(
        pickle.dumps(PromQLStatusError("b", reason="returned status='error'", detail="query timed out"))
    )
    assert (error.name, error.reason, error.detail, str(error)) == (
        "b",
        "returned status='error'",
        "query timed out",
        "promql query 'b' returned status='error'",
    )


def test_a_status_error_keeps_its_type_in_the_reason_and_its_text_in_the_log(mocker):
    from loguru import logger

    good = mocker.Mock(raise_for_status=mocker.Mock())
    good.json.return_value = {
        "status": "success",
        "data": {"resultType": "matrix", "result": [{"metric": {"net_host_name": "n1"}, "values": [[1, "2"]]}]},
    }
    bad = mocker.Mock(raise_for_status=mocker.Mock())
    bad.json.return_value = {
        "status": "error",
        "errorType": "execution",
        "error": "query processing would load too many samples",
    }
    mocker.patch("requests.Session.post", side_effect=[good, bad])
    conn = PromQLMetricsConnector(
        endpoint="https://prom.example",
        auth=TokenAuth("tok"),
        cluster="c",
        source=Source.NODE_METRICS,
        templates={Source.NODE_METRICS: {"a": "{name}", "b": "{name}"}},
    )
    logged: list[str] = []
    sink = logger.add(lambda message: logged.append(str(message)), level="WARNING")
    try:
        with pytest.raises(PartialCollectionError) as error:
            conn.collect(_ctx(nodes=("n1",)))
    finally:
        logger.remove(sink)
    assert str(error.value) == "query 'b': returned status='error' (errorType='execution')"
    assert sum("would load too many samples" in line for line in logged) == 1


# The error of a failed query.
FAILED_QUERY = requests.ConnectionError("refused")


@pytest.mark.parametrize(
    ("nodes", "answers", "attributes"),
    [
        pytest.param((), (), (True, None), id="no-nodes"),
        pytest.param(("n1",), (FAILED_QUERY, None), (False, FAILED_QUERY), id="failed-query-beside-an-answered-one"),
        pytest.param(("n1",), (FAILED_QUERY, FAILED_QUERY), (False, None), id="every-query-failed"),
    ],
)
def test_the_attributes_describe_the_last_collection(mocker, nodes, answers, attributes):
    good = mocker.Mock(raise_for_status=mocker.Mock())
    good.json.return_value = {"status": "success", "data": {"resultType": "matrix", "result": []}}
    mocker.patch("requests.Session.post", side_effect=[answer or good for answer in answers])
    conn = PromQLMetricsConnector(
        endpoint="https://prom.example",
        cluster="c",
        source=Source.NODE_METRICS,
        templates={Source.NODE_METRICS: {"a": "{name}", "b": "{name}"}},
    )
    conn.not_queried, conn.first_failure = not attributes[0], RuntimeError("an earlier collection")

    with contextlib.suppress(PartialCollectionError, requests.ConnectionError):
        conn.collect(_ctx(nodes=nodes))

    assert (conn.not_queried, conn.first_failure) == attributes
