# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import json
from datetime import datetime, timedelta, timezone

import pytest
from loguru import logger

from attribution_blueprint.connectors.auth import MTLSAuth, TokenAuth
from attribution_blueprint.connectors.metrics.promql import PromQLMetricsConnector
from attribution_blueprint.connectors.metrics.promql.client import PromQLStatusError
from attribution_blueprint.connectors.metrics.promql.raw_samples import ProcessedSample, RawSampleTemplate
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


def test_raw_sample_template_uses_its_processor_for_an_arbitrary_metric(mocker):
    ctx = _ctx(nodes=("node001",))
    start, end = ctx["start_time"].timestamp(), ctx["end_time"].timestamp()
    labels = {"net_host_name": "node001"}
    raw = [{"metric": labels, "values": [[start + 15, "7"], [start + 45, "9"]]}]
    post = _mock_response(mocker, raw)
    processor = mocker.Mock(return_value=[ProcessedSample(labels, start + 45, 2)])
    conn = PromQLMetricsConnector(
        endpoint="https://prom.example",
        cluster="example-cluster",
        templates={Source.NODE_METRICS: {"example_counter": RawSampleTemplate("{name}[4m]", processor)}},
    )

    (observation,) = conn.collect(ctx)

    assert post.call_args.args == ("https://prom.example/api/v1/query",)
    assert post.call_args.kwargs["data"] == {"query": "example_counter[4m]", "time": int(end)}
    processor.assert_called_once_with(
        raw, start_s=start, end_s=end, node_label="net_host_name", cluster_label="s_cluster"
    )
    (entry,) = json.loads(observation["body"])
    assert entry["ts"] == int(start + 45) * 10**9
    assert "metric_name: example_counter, metric_value: 2," in entry["body"]


def test_raw_sample_template_error_raises_or_reports_partial(mocker):
    bad = mocker.Mock(raise_for_status=mocker.Mock())
    bad.json.return_value = {"status": "error", "error": "query timeout"}
    mocker.patch("requests.Session.post", return_value=bad)
    processor = mocker.Mock(return_value=[])
    raw_tmpl = RawSampleTemplate("{name}[4m]", processor)

    alone = PromQLMetricsConnector(
        endpoint="https://prom.example",
        cluster="example-cluster",
        templates={Source.NODE_METRICS: {"raw_metric": raw_tmpl}},
    )
    with pytest.raises(PromQLStatusError, match="returned status='error'"):
        alone.collect(_ctx(nodes=("node001",)))

    good = mocker.Mock(raise_for_status=mocker.Mock())
    good.json.return_value = {
        "status": "success",
        "data": {"resultType": "matrix", "result": [{"metric": {"net_host_name": "node001"}, "values": [[1, "2"]]}]},
    }
    mocker.patch("requests.Session.post", side_effect=[good, bad])
    mixed = PromQLMetricsConnector(
        endpoint="https://prom.example",
        cluster="example-cluster",
        templates={Source.NODE_METRICS: {"range_metric": "{name}", "raw_metric": raw_tmpl}},
    )
    with pytest.raises(PartialCollectionError, match="query 'raw_metric': returned status='error'") as err:
        mixed.collect(_ctx(nodes=("node001",)))
    assert len(err.value.observations) == 1


def test_raw_sample_template_skips_empty_and_nodeless_points(mocker):
    ctx = _ctx(nodes=("node001",))
    start = ctx["start_time"].timestamp()
    _mock_response(mocker, [])
    processor = mocker.Mock(return_value=[ProcessedSample({"device": "eth0"}, start + 30, 1)])
    conn = PromQLMetricsConnector(
        endpoint="https://prom.example",
        cluster="example-cluster",
        templates={Source.NODE_METRICS: {"raw_metric": RawSampleTemplate("{name}[4m]", processor)}},
    )
    assert conn.collect(ctx) == []


@pytest.mark.parametrize("bad_regex", ["[unclosed", 123])
def test_invalid_exclude_devices_raises_mca_error(bad_regex):
    with pytest.raises(MCAError, match="promql.exclude_devices="):
        PromQLMetricsConnector(
            endpoint="https://prom.example",
            cluster="example-cluster",
            exclude_devices=bad_regex,
        )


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
    assert conn._client._session.cert == ("/c", "/k")
    assert conn._client._session.verify == "/ca"


def test_token_auth_sets_authorization_header():
    conn = PromQLMetricsConnector(
        endpoint="https://prom.example",
        auth=TokenAuth("tok", org_id="tenant-42"),
        cluster="c",
        source=Source.NODE_METRICS,
        templates={Source.NODE_METRICS: {"m": "{name}"}},
    )
    assert conn._client._session.headers["Authorization"] == "Bearer tok"
    assert conn._client._session.headers["X-Scope-OrgID"] == "tenant-42"


def test_auth_is_optional():
    conn = PromQLMetricsConnector(
        endpoint="https://prom.example",
        cluster="c",
        source=Source.NODE_METRICS,
        templates={Source.NODE_METRICS: {"m": "{name}"}},
    )
    assert "Authorization" not in conn._client._session.headers
    assert "X-Scope-OrgID" not in conn._client._session.headers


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


# --- batch collection -------------------------------------------------------


def _node_and_value(entry: dict) -> tuple[str, str]:
    return entry["resources"][0]["hostname"], entry["body"].split("metric_value: ", 1)[1].split(",", 1)[0]


def _batch_ctx(ctx_id: str, nodes: list[str], *, start: datetime, end: datetime) -> dict:
    return {"id": ctx_id, "nodes": nodes, "start_time": start, "end_time": end}


def _batch_conn(mocker, result, **kwargs):
    post = _mock_response(mocker, result)
    defaults = dict(
        endpoint="https://prom.example",
        auth=TokenAuth("tok"),
        cluster="c",
        source=Source.NODE_METRICS,
        templates={Source.NODE_METRICS: {"m": '{name}{{s_cluster="{cluster}", net_host_name=~"{nodes}"}}'}},
        lookahead_seconds=300,
    )
    defaults.update(kwargs)
    return PromQLMetricsConnector(**defaults), post


def test_collect_batch_queries_union_of_nodes_once_and_slices_per_context(mocker):
    t0 = datetime(2026, 5, 1, 12, 0, tzinfo=timezone.utc)
    ts = lambda minutes: int((t0 + timedelta(minutes=minutes)).timestamp())  # noqa: E731
    result = [
        {"metric": {"net_host_name": "n1", "s_cluster": "c"}, "values": [[ts(5), "1"], [ts(40), "2"]]},
        {"metric": {"net_host_name": "n2", "s_cluster": "c"}, "values": [[ts(63), "3"]]},
        {"metric": {"net_host_name": "n3", "s_cluster": "c"}, "values": [[ts(10), "4"]]},
    ]
    conn, post = _batch_conn(mocker, result)
    contexts = [
        _batch_ctx("a", ["n1"], start=t0, end=t0 + timedelta(minutes=30)),
        _batch_ctx("b", ["n2", "n1"], start=t0 + timedelta(minutes=30), end=t0 + timedelta(hours=1)),
    ]

    observations = conn.collect_batch(contexts)

    assert post.call_count == 1
    data = post.call_args.kwargs["data"]
    assert data["query"] == 'm{s_cluster="c", net_host_name=~"n1|n2"}'
    assert data["start"] == int(t0.timestamp())
    assert data["end"] == int((t0 + timedelta(hours=1, minutes=5)).timestamp())
    body_a = json.loads(observations["a"][0]["body"])
    assert [_node_and_value(entry) for entry in body_a] == [("n1", "1")]
    assert observations["a"][0]["context"]["time_interval"] == {"start": t0, "end": t0 + timedelta(minutes=30)}
    body_b = json.loads(observations["b"][0]["body"])
    # n1's second sample falls inside b's window; n2's sample sits in the lookahead.
    assert sorted(_node_and_value(entry) for entry in body_b) == [("n1", "2"), ("n2", "3")]


def test_collect_batch_queries_each_context_cluster_separately(mocker):
    t0 = datetime(2026, 5, 1, 12, 0, tzinfo=timezone.utc)
    result = [{"metric": {"net_host_name": "n1", "s_cluster": "c"}, "values": [[int(t0.timestamp()), "1"]]}]
    conn, post = _batch_conn(mocker, result, cluster_from_context=True)
    end = t0 + timedelta(minutes=5)
    contexts = [
        {**_batch_ctx("a", ["n1"], start=t0, end=end), "cluster": "c0"},
        {**_batch_ctx("b", ["n2"], start=t0, end=end), "cluster": "c1"},
        {**_batch_ctx("c", ["n3"], start=t0, end=end), "cluster": "c0"},
        _batch_ctx("d", ["n4"], start=t0, end=end),
    ]

    observations = conn.collect_batch(contexts)

    assert sorted(call.kwargs["data"]["query"] for call in post.call_args_list) == [
        'm{s_cluster="c", net_host_name=~"n4"}',
        'm{s_cluster="c0", net_host_name=~"n1|n3"}',
        'm{s_cluster="c1", net_host_name=~"n2"}',
    ]
    assert sorted(observations) == ["a", "b", "c", "d"]


def test_collect_batch_chunks_nodes_and_keeps_successful_chunks(mocker):
    t0 = datetime(2026, 5, 1, 12, 0, tzinfo=timezone.utc)

    def respond(*_args, **kwargs):
        fake = mocker.Mock()
        fake.raise_for_status = mocker.Mock()
        if "n3" in kwargs["data"]["query"]:
            fake.raise_for_status.side_effect = RuntimeError("chunk failed")
            return fake
        fake.json.return_value = {
            "status": "success",
            "data": {"result": [{"metric": {"net_host_name": "n1"}, "values": [[int(t0.timestamp()), "1"]]}]},
        }
        return fake

    post = mocker.patch("requests.Session.post", side_effect=respond)
    conn = PromQLMetricsConnector(
        endpoint="https://prom.example",
        auth=TokenAuth("tok"),
        cluster="c",
        source=Source.NODE_METRICS,
        templates={Source.NODE_METRICS: {"m": '{name}{{net_host_name=~"{nodes}"}}'}},
        node_chunk_size=2,
    )

    observations = conn.collect_batch([_batch_ctx("a", ["n1", "n2", "n3"], start=t0, end=t0 + timedelta(minutes=5))])

    assert post.call_count == 2
    assert [json.loads(obs["body"])[0]["resources"][0]["hostname"] for obs in observations["a"]] == ["n1"]


def test_collect_batch_raises_when_every_query_fails(mocker):
    t0 = datetime(2026, 5, 1, 12, 0, tzinfo=timezone.utc)
    conn, _post = _batch_conn(mocker, [])
    fake = mocker.Mock()
    fake.raise_for_status.side_effect = RuntimeError("down")
    mocker.patch("requests.Session.post", return_value=fake)

    with pytest.raises(RuntimeError, match="^down$"):
        conn.collect_batch([_batch_ctx("a", ["n1"], start=t0, end=t0 + timedelta(minutes=5))])


def test_collect_batch_raises_when_every_cluster_fails(mocker):
    t0 = datetime(2026, 5, 1, 12, 0, tzinfo=timezone.utc)
    conn, _post = _batch_conn(mocker, [], cluster_from_context=True)
    fake = mocker.Mock()
    fake.raise_for_status.side_effect = RuntimeError("down")
    mocker.patch("requests.Session.post", return_value=fake)
    end = t0 + timedelta(minutes=5)
    contexts = [
        {**_batch_ctx("a", ["n1"], start=t0, end=end), "cluster": "c0"},
        {**_batch_ctx("b", ["n2"], start=t0, end=end), "cluster": "c1"},
        {**_batch_ctx("c", [], start=t0, end=end), "cluster": "c2"},
    ]

    with pytest.raises(RuntimeError, match="^down$"):
        conn.collect_batch(contexts)


def test_collect_batch_isolates_a_failing_cluster_and_logs_per_cluster(mocker):
    t0 = datetime(2026, 5, 1, 12, 0, tzinfo=timezone.utc)

    def respond(*_args, **kwargs):
        fake = mocker.Mock()
        fake.raise_for_status = mocker.Mock()
        if 's_cluster="c1"' in kwargs["data"]["query"]:
            fake.raise_for_status.side_effect = RuntimeError("c1 down")
            return fake
        fake.json.return_value = {
            "status": "success",
            "data": {
                "result": [
                    {"metric": {"net_host_name": "n1", "s_cluster": "c0"}, "values": [[int(t0.timestamp()), "1"]]}
                ]
            },
        }
        return fake

    conn, _ = _batch_conn(mocker, [], cluster_from_context=True)
    mocker.patch("requests.Session.post", side_effect=respond)
    end = t0 + timedelta(minutes=5)
    contexts = [
        {**_batch_ctx("a", ["n1"], start=t0, end=end), "cluster": "c0"},
        {**_batch_ctx("b", ["n2"], start=t0, end=end), "cluster": "c1"},
        {**_batch_ctx("c", ["n3"], start=t0, end=end), "cluster": "c1"},
    ]
    lines: list[str] = []
    sink = logger.add(lambda message: lines.append(message.record["message"]), level="INFO")
    try:
        result = conn.collect_batch(contexts)
    finally:
        logger.remove(sink)

    assert json.loads(result["a"][0]["body"])
    assert isinstance(result["b"], RuntimeError) and isinstance(result["c"], RuntimeError)
    assert "cluster 'c1'" in str(result["b"])
    assert "promql batch cluster='c1' query 'm' failed: c1 down" in lines
    assert "promql batch cluster='c0': jobs=1 queries=1 failed=0 series=1" in lines
    assert "promql batch cluster='c1': jobs=2 queries=1 failed=1 series=0" in lines


def test_collect_batch_without_nodes_or_contexts(mocker):
    t0 = datetime(2026, 5, 1, 12, 0, tzinfo=timezone.utc)
    conn, post = _batch_conn(mocker, [])

    assert conn.collect_batch([]) == {}
    assert conn.collect_batch([_batch_ctx("a", [], start=t0, end=t0 + timedelta(minutes=5))]) == {"a": []}
    assert post.call_count == 0


@pytest.mark.parametrize(
    "kwargs",
    [{"step_seconds": 0}, {"node_chunk_size": 0}, {"lookahead_seconds": -1}],
)
def test_connector_rejects_invalid_batch_settings(kwargs):
    with pytest.raises(ValueError):
        PromQLMetricsConnector(
            endpoint="https://prom.example",
            cluster="c",
            source=Source.NODE_METRICS,
            templates={Source.NODE_METRICS: {"m": "{name}"}},
            **kwargs,
        )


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


@pytest.mark.parametrize("batch", [False, True])
def test_only_a_query_set_whose_every_template_is_skipped_is_a_configuration_error(mocker, batch):
    """A non-empty set of unrenderable templates fails before any request."""
    mocker.patch("requests.Session.post", side_effect=[])
    conn = PromQLMetricsConnector(
        endpoint="https://prom.example", cluster="c", templates={Source.NODE_METRICS: {"a": "{x}", "b": "{y}"}}
    )
    with pytest.raises(
        MCAError, match="^no promql query template rendered: template 'a' is missing 'x'; template 'b' is missing 'y'$"
    ):
        if batch is True:
            conn.collect_batch([_ctx()])
        else:
            conn.collect(_ctx())


def test_an_empty_query_set_runs_no_query_and_returns_no_observations(mocker):
    mocker.patch("requests.Session.post", side_effect=[])
    conn = PromQLMetricsConnector(endpoint="https://prom.example", cluster="c", templates={Source.NODE_METRICS: {}})
    assert conn.collect(_ctx()) == []
    assert conn.collect_batch([_ctx()]) == {str(_ctx()["id"]): []}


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


def test_a_status_error_keeps_its_type_in_the_reason_and_its_text_in_the_log(mocker, captured_logs):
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
    with captured_logs("WARNING") as logged:
        with pytest.raises(PartialCollectionError) as error:
            conn.collect(_ctx(nodes=("n1",)))
    assert str(error.value) == "query 'b': returned status='error' (errorType='execution')"
    assert sum("would load too many samples" in line for line in logged) == 1
