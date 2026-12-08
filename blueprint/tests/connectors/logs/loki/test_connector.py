# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import contextlib
import json
from datetime import datetime, timezone

import pytest
import requests
from pytest_mock import MockerFixture

from attribution_blueprint.connectors.auth import MTLSAuth, TokenAuth
from attribution_blueprint.connectors.logs import HEALTH_CHECK_GRACE
from attribution_blueprint.connectors.logs.loki import LokiConnector
from attribution_blueprint.exceptions import MCAError, PartialCollectionError
from attribution_blueprint.types import Source


def _ctx():
    return {
        "id": "sluid-123",
        "nodes": ["node001"],
        "start_time": datetime(2026, 5, 1, 12, 0, 0, tzinfo=timezone.utc),
        "end_time": datetime(2026, 5, 1, 12, 30, 0, tzinfo=timezone.utc),
    }


def _mock_response(mocker, streams):
    fake = mocker.Mock()
    fake.json.return_value = {"data": {"result": streams}}
    fake.raise_for_status = mocker.Mock()
    return mocker.patch("requests.Session.post", return_value=fake)


def test_renders_query_and_passes_time_window_in_ns(mocker):
    post = _mock_response(mocker, [])
    conn = LokiConnector(
        endpoint="https://loki.example/",
        auth=TokenAuth("tok"),
        source=Source.SYSLOG,
        query_kwargs={"service_name": "cluster-x"},
        templates={Source.SYSLOG: ['{{service_name="{service_name}"}}']},
    )
    ctx = _ctx()
    ctx["nodes"] = []  # cluster-wide query, no host_name filter injected
    conn.collect(ctx)
    args, kwargs = post.call_args
    assert args[0] == "https://loki.example/loki/api/v1/query_range"
    assert kwargs["data"]["query"] == '{service_name="cluster-x"}'
    assert kwargs["data"]["start"] == int(ctx["start_time"].timestamp() * 1e9)
    assert kwargs["data"]["end"] == int(ctx["end_time"].timestamp() * 1e9) + 1  # end is exclusive in Loki
    assert kwargs["data"]["limit"] == 5000


def test_health_check_query_reaches_past_the_job_end(mocker):
    """Health checks report after the job ends; the query range must include that grace."""
    post = _mock_response(mocker, [])
    conn = LokiConnector(
        endpoint="https://loki.example/",
        auth=TokenAuth("tok"),
        source=Source.HEALTH_CHECK,
        query_kwargs={"service_name": "cluster-x"},
        templates={Source.HEALTH_CHECK: ['{{service_name="{service_name}"}}']},
    )
    ctx = _ctx()
    ctx["nodes"] = []
    conn.collect(ctx)
    _, kwargs = post.call_args
    assert kwargs["data"]["start"] == int(ctx["start_time"].timestamp() * 1e9)
    assert kwargs["data"]["end"] == int((ctx["end_time"] + HEALTH_CHECK_GRACE).timestamp() * 1e9) + 1


def test_processing_id_preserves_provider_job_query(mocker: MockerFixture) -> None:
    """Different processing items query the original provider run."""
    post = _mock_response(mocker, [])
    conn = LokiConnector(
        endpoint="https://loki.example",
        source=Source.APPLOG,
        auth=TokenAuth("tok"),
        query_kwargs={},
        templates={Source.APPLOG: ['{{job="{job_id}"}}']},
    )
    contexts = [{**_ctx(), "id": f"processing-{i}", "run_id": "provider-run"} for i in range(2)]

    assert [conn.collect(context) for context in contexts] == [[], []]
    assert post.call_count == 2
    assert all('job="provider-run"' in call.kwargs["data"]["query"] for call in post.call_args_list)


def test_returns_empty_when_no_streams(mocker):
    _mock_response(mocker, [])
    conn = LokiConnector(
        endpoint="https://loki.example",
        auth=TokenAuth("tok"),
        source=Source.SYSLOG,
        query_kwargs={"service_name": "x"},
        templates={Source.SYSLOG: ["{{}}"]},
    )
    assert conn.collect(_ctx()) == []


def test_syslog_body_is_entry_timeseries_with_stream_node(mocker):
    streams_q1 = [{"stream": {"host_name": "n1"}, "values": [["1", "kernel: oops"]]}]
    streams_q2 = [{"stream": {"host_name": "n2"}, "values": [["2", "imex stop"]]}]
    fake1 = mocker.Mock()
    fake1.json.return_value = {"data": {"result": streams_q1}}
    fake1.raise_for_status = mocker.Mock()
    fake2 = mocker.Mock()
    fake2.json.return_value = {"data": {"result": streams_q2}}
    fake2.raise_for_status = mocker.Mock()
    mocker.patch("requests.Session.post", side_effect=[fake1, fake2])

    conn = LokiConnector(
        endpoint="https://loki.example",
        auth=TokenAuth("tok"),
        source=Source.SYSLOG,
        query_kwargs={"service_name": "x"},
        templates={Source.SYSLOG: ['{{a="{service_name}"}}', '{{b="{service_name}"}}']},
    )
    ctx = _ctx()
    obs = conn.collect(ctx)
    assert len(obs) == 1
    o = obs[0]
    assert o["context"]["time_interval"] == {"start": ctx["start_time"], "end": ctx["end_time"]}
    assert json.loads(o["body"]) == [
        {"body": "kernel: oops", "ts": 1, "resources": [{"kind": "node", "hostname": "n1"}]},
        {"body": "imex stop", "ts": 2, "resources": [{"kind": "node", "hostname": "n2"}]},
    ]


def _applog_connector(**kwargs) -> LokiConnector:
    return LokiConnector(
        endpoint="https://loki.example",
        auth=TokenAuth("tok"),
        source=Source.APPLOG,
        query_kwargs={"app": "myapp", "service_name": "x"},
        templates={Source.APPLOG: ["{{}}"]},
        **kwargs,
    )


def test_applog_body_is_unbounded_entry_timeseries_with_labelled_resources(mocker):
    streams = [
        {"stream": {"host_name": "n1", "pod": "trainer-0"}, "values": [["1", "[rank 0] step 1"]]},
        {"stream": {"app": "x"}, "values": [["2", "[rank 1] no labels"], ["not-a-timestamp", "dropped"]]},
    ]
    _mock_response(mocker, streams)

    obs = _applog_connector().collect(_ctx())

    assert obs[0]["context"]["time_interval"] == {"start": None, "end": None}
    assert json.loads(obs[0]["body"]) == [
        {
            "body": "[rank 0] step 1",
            "ts": 1,
            "resources": [{"kind": "node", "hostname": "n1"}, {"kind": "replica", "name": "trainer-0"}],
        },
        {"body": "[rank 1] no labels", "ts": 2},
    ]


def test_applog_json_payloads_unwrap_line_and_hostname(mocker):
    streams = [
        {
            "stream": {"app": "x"},
            "values": [
                ["1", json.dumps({"body": "[rank 1] oops", "attributes": {"hostname": "n2"}})],
                ["2", json.dumps({"data": {"message": "terminate called", "hostname": "n3"}})],
                ["3", json.dumps({"unrelated": True})],
            ],
        },
        {
            "stream": {"host_name": "n1"},
            "values": [["4", json.dumps({"body": "kept", "attributes": {"hostname": "n9"}})]],
        },
    ]
    _mock_response(mocker, streams)

    obs = _applog_connector().collect(_ctx())

    assert json.loads(obs[0]["body"]) == [
        {"body": "[rank 1] oops", "ts": 1, "resources": [{"kind": "node", "hostname": "n2"}]},
        {"body": "terminate called", "ts": 2, "resources": [{"kind": "node", "hostname": "n3"}]},
        {"body": '{"unrelated": true}', "ts": 3},
        {"body": "kept", "ts": 4, "resources": [{"kind": "node", "hostname": "n1"}]},
    ]


def test_mtls_auth_sets_session_cert(mocker):
    _mock_response(mocker, [])
    conn = LokiConnector(
        endpoint="https://loki.example",
        auth=MTLSAuth(cert_path="/c", key_path="/k", ca_cert_path="/ca"),
        source=Source.SYSLOG,
        query_kwargs={"service_name": "x"},
        templates={Source.SYSLOG: ["{{}}"]},
    )
    assert conn._session.cert == ("/c", "/k")
    assert conn._session.verify == "/ca"


def test_unknown_source_raises():
    with pytest.raises(ValueError, match="no templates registered"):
        LokiConnector(
            endpoint="https://loki.example",
            auth=TokenAuth("tok"),
            source=Source.APPLOG,
            query_kwargs={},
            templates={},  # empty -> no templates for any source
        )


def test_node_filter_does_not_backslash_escape_hyphens_in_hostnames(mocker):
    """Loki uses RE2, which rejects `\\-` as 'invalid char escape'. Python's
    re.escape() backslashes hyphens, which produces 400 on every SYSLOG call
    against real Loki. The connector must escape only RE2 metacharacters."""
    post = _mock_response(mocker, [])
    conn = LokiConnector(
        endpoint="https://loki.example",
        auth=TokenAuth("tok"),
        source=Source.SYSLOG,
        query_kwargs={"service_name": "x"},
        templates={Source.SYSLOG: ['{{service_name="{service_name}"}}']},
    )
    ctx = _ctx()
    ctx["nodes"] = ["example-node-014", "example-node-015"]
    conn.collect(ctx)
    sent = post.call_args.kwargs["data"]["query"]
    assert "\\-" not in sent, f"hyphens should not be backslash-escaped: {sent}"
    # Dots still must be escaped: they're an RE2 meta meaning "any char".
    ctx["nodes"] = ["host.example.com"]
    post.reset_mock()
    conn.collect(ctx)
    sent2 = post.call_args.kwargs["data"]["query"]
    assert "host\\.example\\.com" in sent2


def test_injects_node_filter_into_first_selector(mocker):
    post = _mock_response(mocker, [])
    conn = LokiConnector(
        endpoint="https://loki.example",
        auth=TokenAuth("tok"),
        source=Source.SYSLOG,
        query_kwargs={"service_name": "x"},
        templates={Source.SYSLOG: ['{{service_name="{service_name}", appName=`kernel`}} |~ `Xid`']},
    )
    ctx = _ctx()
    ctx["nodes"] = ["node001", "node002", "node003"]
    conn.collect(ctx)
    rendered = post.call_args.kwargs["data"]["query"]
    assert 'host_name=~"node001|node002|node003"' in rendered
    # Original selector body and pipeline preserved
    assert 'service_name="x"' in rendered
    assert "appName=`kernel`" in rendered
    assert "|~ `Xid`" in rendered


def test_skips_node_filter_when_nodes_empty(mocker):
    post = _mock_response(mocker, [])
    conn = LokiConnector(
        endpoint="https://loki.example",
        auth=TokenAuth("tok"),
        source=Source.SYSLOG,
        query_kwargs={"service_name": "x"},
        templates={Source.SYSLOG: ['{{service_name="{service_name}"}}']},
    )
    ctx = _ctx()
    ctx["nodes"] = []
    conn.collect(ctx)
    assert "host_name=~" not in post.call_args.kwargs["data"]["query"]


def test_node_label_can_be_disabled(mocker):
    post = _mock_response(mocker, [])
    conn = LokiConnector(
        endpoint="https://loki.example",
        auth=TokenAuth("tok"),
        source=Source.SYSLOG,
        query_kwargs={"service_name": "x"},
        templates={Source.SYSLOG: ['{{service_name="{service_name}"}}']},
        node_label=None,
    )
    conn.collect(_ctx())
    assert "host_name=~" not in post.call_args.kwargs["data"]["query"]


def test_paginates_when_response_at_limit(mocker):
    # Page 1: limit entries returned (saturated) -> connector must re-query.
    # Page 2: fewer than limit -> connector stops.
    n = 3  # use a small limit so the test is readable
    end_ns = int(_ctx()["end_time"].timestamp() * 1e9)
    # Timestamps must fall inside the query window for the pagination loop to advance.
    ts = [end_ns - 100, end_ns - 200, end_ns - 300]  # newest -> oldest
    page1 = [{"stream": {"host_name": "n1"}, "values": [[str(ts[i]), f"e{i}"] for i in range(n)]}]
    page2 = [{"stream": {"host_name": "n1"}, "values": [[str(end_ns - 500), "last"]]}]
    fake1 = mocker.Mock()
    fake1.json.return_value = {"data": {"result": page1}}
    fake1.raise_for_status = mocker.Mock()
    fake2 = mocker.Mock()
    fake2.json.return_value = {"data": {"result": page2}}
    fake2.raise_for_status = mocker.Mock()
    post = mocker.patch("requests.Session.post", side_effect=[fake1, fake2])

    conn = LokiConnector(
        endpoint="https://loki.example",
        auth=TokenAuth("tok"),
        source=Source.SYSLOG,
        query_kwargs={"service_name": "x"},
        templates={Source.SYSLOG: ['{{service_name="{service_name}"}}']},
        limit=n,
    )
    obs = conn.collect(_ctx())
    assert post.call_count == 2
    # Loki's end is exclusive: the second call ends at the oldest returned timestamp plus 1 ns, reading it again.
    assert post.call_args_list[1].kwargs["data"]["end"] == ts[-1] + 1
    decoded = json.loads(obs[0]["body"])
    assert [e["body"] for e in decoded] == ["e0", "e1", "e2", "last"]


def test_a_full_page_that_reaches_the_window_start_reads_that_timestamp_again(mocker):
    """Entries a full page cut at the window start are read by the next page, so the collection is complete."""
    start_ns = int(_ctx()["start_time"].timestamp() * 1e9)
    first = _page(mocker, [[str(start_ns + 2), "a"], [str(start_ns + 1), "b"], [str(start_ns), "c1"]])
    last = _page(mocker, [[str(start_ns), "c1"], [str(start_ns), "c2"]])
    conn = _loki(mocker, [first, last], ['{{job="a"}}'])
    conn._limit = 3
    observations = conn.collect(_ctx())
    assert requests.Session.post.call_args_list[1].kwargs["data"]["end"] == start_ns + 1
    assert sorted(entry["body"] for entry in json.loads(observations[0]["body"])) == ["a", "b", "c1", "c2"]


def test_a_full_page_that_shares_the_window_start_is_a_tie_and_ends_the_query(mocker):
    """Nothing older than the window start is left, so a tie there stops the query instead of reading [start, start)."""
    start_ns = int(_ctx()["start_time"].timestamp() * 1e9)
    first = _page(mocker, [[str(start_ns + 1), "a"], [str(start_ns), "b"]])
    tie = _page(mocker, [[str(start_ns), "b"], [str(start_ns), "c"]])
    conn = _loki(mocker, [first, tie], ['{{job="a"}}'])
    conn._limit = 2
    with pytest.raises(PartialCollectionError, match="a full page shares one timestamp") as error:
        conn.collect(_ctx())
    assert requests.Session.post.call_count == 2
    assert sorted(entry["body"] for entry in json.loads(error.value.observations[0]["body"])) == ["a", "b", "c"]


def test_substitutes_job_id_into_template(mocker):
    post = _mock_response(mocker, [])
    conn = LokiConnector(
        endpoint="https://loki.example",
        auth=TokenAuth("tok"),
        source=Source.APPLOG,
        query_kwargs={"app": "ml-jobs", "service_name": "x"},
        templates={Source.APPLOG: ['{{app="{app}"}} | slurm_job_id = `{job_id}`']},
    )
    conn.collect(_ctx())
    rendered = post.call_args.kwargs["data"]["query"]
    assert 'app="ml-jobs"' in rendered
    assert "slurm_job_id = `sluid-123`" in rendered


def test_injects_node_filter_into_every_top_level_selector(mocker):
    """Multi-selector LogQL (e.g. ratio queries) must scope every stream selector."""
    post = _mock_response(mocker, [])
    conn = LokiConnector(
        endpoint="https://loki.example",
        auth=TokenAuth("tok"),
        source=Source.SYSLOG,
        query_kwargs={"service_name": "x"},
        templates={
            Source.SYSLOG: [
                'count_over_time({{service_name="{service_name}", appName="kernel"}}[1m]) '
                '/ count_over_time({{service_name="{service_name}"}}[1m])'
            ]
        },
    )
    ctx = _ctx()
    ctx["nodes"] = ["n1", "n2"]
    conn.collect(ctx)
    rendered = post.call_args.kwargs["data"]["query"]
    # Both selectors injected, not just the first.
    assert rendered.count('host_name=~"n1|n2"') == 2


def test_node_filter_respects_strings_in_selector():
    """A literal `}` inside a label value must not terminate the selector early.
    Tests `_inject_node_filter` directly because such literals can't survive str.format()."""
    conn = LokiConnector(
        endpoint="https://loki.example",
        auth=TokenAuth("tok"),
        source=Source.SYSLOG,
        query_kwargs={"service_name": "x"},
        templates={Source.SYSLOG: ['{{service_name="{service_name}"}}']},  # benign for ctor
    )
    # Pre-formatted query with a literal `}` inside a quoted value:
    pre_formatted = '{service_name="ab}cd", svc="ok"}'
    out = conn._inject_node_filter(pre_formatted, ["n1"])
    # Filter must appear AT the real closing brace, not at the `}` inside the quoted value.
    assert out.endswith('host_name=~"n1"}')
    # The inner `}` must still be inside the quoted value.
    assert 'service_name="ab}cd"' in out


def test_node_names_are_regex_escaped(mocker):
    """FQDN hostnames must not over-match: `.` and `[`/`]` are regex metacharacters."""
    post = _mock_response(mocker, [])
    conn = LokiConnector(
        endpoint="https://loki.example",
        auth=TokenAuth("tok"),
        source=Source.SYSLOG,
        query_kwargs={"service_name": "x"},
        templates={Source.SYSLOG: ['{{service_name="{service_name}"}}']},
    )
    ctx = _ctx()
    ctx["nodes"] = ["host.example.com", "node[01]"]
    conn.collect(ctx)
    rendered = post.call_args.kwargs["data"]["query"]
    assert r"host\.example\.com" in rendered
    assert r"node\[01\]" in rendered


def test_streams_merged_and_values_deduped(mocker):
    """Two pages with overlapping (stream, ts) pairs should not double-count."""
    start_ns = int(_ctx()["start_time"].timestamp() * 1e9)
    ts1, ts2, ts3 = (str(start_ns + offset) for offset in (1, 2, 3))
    page1 = [{"stream": {"host_name": "n1", "app": "x"}, "values": [[ts3, "c"], [ts2, "b"], [ts1, "a"]]}]
    page2 = [{"stream": {"host_name": "n1", "app": "x"}, "values": [[ts2, "b"], [ts1, "a"]]}]
    fake1 = mocker.Mock()
    fake1.json.return_value = {"data": {"result": page1}}
    fake1.raise_for_status = mocker.Mock()
    fake2 = mocker.Mock()
    fake2.json.return_value = {"data": {"result": page2}}
    fake2.raise_for_status = mocker.Mock()
    mocker.patch("requests.Session.post", side_effect=[fake1, fake2])

    conn = LokiConnector(
        endpoint="https://loki.example",
        auth=TokenAuth("tok"),
        source=Source.SYSLOG,
        query_kwargs={"service_name": "x"},
        templates={Source.SYSLOG: ['{{service_name="{service_name}"}}']},
        limit=3,  # saturated on page1, triggers pagination
    )
    obs = conn.collect(_ctx())
    body = json.loads(obs[0]["body"])
    # Only the three unique (timestamp, body) pairs survive.
    assert sorted((e["ts"], e["body"]) for e in body) == [(int(ts1), "a"), (int(ts2), "b"), (int(ts3), "c")]


def test_string_template_accepted_for_pdf_compat():
    """PDF v1 spec types templates as dict[Source, str]; the connector must accept it."""
    conn = LokiConnector(
        endpoint="https://loki.example",
        auth=TokenAuth("tok"),
        source=Source.SYSLOG,
        query_kwargs={"service_name": "x"},
        templates={Source.SYSLOG: '{{service_name="{service_name}"}}'},  # str, not list
    )
    assert conn._templates == ['{{service_name="{service_name}"}}']


def test_custom_node_label_filters_and_decodes(mocker):
    """node_label=<X> routes both the injected filter and the per-entry node read."""
    _mock_response(
        mocker,
        [{"stream": {"hostname": "n1"}, "values": [["1", "msg"]]}],
    )
    conn = LokiConnector(
        endpoint="https://loki.example",
        auth=TokenAuth("tok"),
        source=Source.SYSLOG,
        query_kwargs={"service_name": "x"},
        templates={Source.SYSLOG: ['{{service_name="{service_name}"}}']},
        node_label="hostname",
    )
    obs = conn.collect(_ctx())
    body = json.loads(obs[0]["body"])
    assert body[0]["resources"] == [{"kind": "node", "hostname": "n1"}]


def _loki(mocker: MockerFixture, responses, templates) -> LokiConnector:
    mocker.patch("requests.Session.post", side_effect=responses)
    return LokiConnector(
        endpoint="https://loki.example/",
        auth=TokenAuth("tok"),
        source=Source.SYSLOG,
        query_kwargs={},
        templates={Source.SYSLOG: templates},
    )


def _response(mocker: MockerFixture, body):
    response = mocker.Mock(raise_for_status=mocker.Mock(), status_code=200)
    response.json.return_value = body
    return response


def _page(mocker: MockerFixture, values):
    return _response(mocker, {"data": {"result": [{"stream": {"host_name": "node001"}, "values": values}]}})


def test_one_failed_query_makes_the_collection_partial_and_keeps_the_rest(mocker):
    good = _page(mocker, [["1777636800000000000", "line"]])
    conn = _loki(mocker, [good, requests.ConnectionError("refused")], ['{{job="a"}}', '{{job="b"}}'])
    with pytest.raises(PartialCollectionError, match="query 1: request failed: ConnectionError") as error:
        conn.collect(_ctx())
    assert str(error.value) == "query 1: request failed: ConnectionError"
    assert len(error.value.observations) == 1


def test_every_query_failing_fails_the_collection(mocker):
    conn = _loki(mocker, [requests.Timeout("slow"), requests.Timeout("slow")], ['{{job="a"}}', "{x}", '{{job="b"}}'])
    with pytest.raises(requests.Timeout):
        conn.collect(_ctx())


def test_a_query_stopped_at_the_page_limit_is_truncated(mocker, monkeypatch):
    from attribution_blueprint.connectors.logs.loki import connector

    monkeypatch.setattr(connector, "MAX_PAGES", 1)
    full = _page(mocker, [["1777637000000000000", "a"], ["1777636900000000000", "b"]])
    conn = _loki(mocker, [full], ['{{job="a"}}'])
    conn._limit = 2
    with pytest.raises(PartialCollectionError) as error:
        conn.collect(_ctx())
    assert len(error.value.observations) == 1


def test_a_page_limit_keeps_the_collection_truncated_when_another_query_fails(mocker, monkeypatch):
    from attribution_blueprint.connectors.logs.loki import connector

    monkeypatch.setattr(connector, "MAX_PAGES", 1)
    full = _page(mocker, [["1777637000000000000", "a"], ["1777636900000000000", "b"]])
    conn = _loki(mocker, [full, requests.ConnectionError("refused")], ['{{job="a"}}', '{{job="b"}}'])
    conn._limit = 2
    with pytest.raises(PartialCollectionError) as error:
        conn.collect(_ctx())
    assert str(error.value) == "a query reached MAX_PAGES=1; query 1: request failed: ConnectionError"
    assert len(error.value.observations) == 1


def test_a_later_page_that_fails_keeps_the_pages_already_read(mocker):
    full = _page(mocker, [["1777637000000000000", "a"], ["1777636900000000000", "b"]])
    conn = _loki(mocker, [full, requests.ConnectionError("refused")], ['{{job="a"}}'])
    conn._limit = 2
    with pytest.raises(PartialCollectionError) as error:
        conn.collect(_ctx())
    assert str(error.value) == "a later page request failed, so entries in its time range may be unread"
    assert len(error.value.observations) == 1


@pytest.mark.parametrize(
    "body",
    [{"data": {}}, {"data": {"result": {}}}, {"data": None}, []],
    ids=["no-result-list", "non-list-result", "null-data", "non-object-body"],
)
def test_a_window_start_reread_without_a_result_list_keeps_the_page_already_read(mocker, body):
    """A response without a result list is a failed page, not an empty one, so the query stays partial."""
    start_ns = int(_ctx()["start_time"].timestamp() * 1e9)
    full = _page(mocker, [[str(start_ns + 1), "a"], [str(start_ns), "b"]])
    conn = _loki(mocker, [full, _response(mocker, body)], ['{{job="a"}}'])
    conn._limit = 2
    with pytest.raises(PartialCollectionError) as error:
        conn.collect(_ctx())
    assert str(error.value) == "a later page request failed, so entries in its time range may be unread"
    assert sorted(entry["body"] for entry in json.loads(error.value.observations[0]["body"])) == ["a", "b"]


def test_a_first_page_without_a_result_list_fails_its_query(mocker):
    good = _page(mocker, [["1777636800000000000", "line"]])
    conn = _loki(mocker, [_response(mocker, {"data": {}}), good], ['{{job="a"}}', '{{job="b"}}'])
    with pytest.raises(PartialCollectionError) as error:
        conn.collect(_ctx())
    assert str(error.value) == "query 0: request failed: InvalidJSONError (HTTP 200)"
    assert len(error.value.observations) == 1


def test_a_template_missing_its_argument_makes_the_collection_partial(mocker):
    good = _page(mocker, [["1777636800000000000", "line"]])
    conn = _loki(mocker, [good], ['{{job="a"}}', '{{job="{missing}"}}'])
    with pytest.raises(PartialCollectionError, match="query 1 is missing 'missing'") as error:
        conn.collect(_ctx())
    assert len(error.value.observations) == 1


def test_only_a_query_set_whose_every_template_is_skipped_is_a_configuration_error(mocker):
    conn = _loki(mocker, [], ['{{job="{a}"}}', '{{job="{b}"}}'])
    with pytest.raises(
        MCAError, match="^no loki query template rendered: query 0 is missing 'a'; query 1 is missing 'b'$"
    ):
        conn.collect(_ctx())


def test_an_empty_query_set_runs_no_query_and_returns_no_observations(mocker):
    assert _loki(mocker, [], []).collect(_ctx()) == []


def test_an_unexpected_error_is_not_turned_into_partial_collection(mocker):
    good = _page(mocker, [["1777636800000000000", "line"]])
    conn = _loki(mocker, [good, RuntimeError("bug")], ['{{job="a"}}', '{{job="b"}}'])
    with pytest.raises(RuntimeError, match="bug"):
        conn.collect(_ctx())


def test_a_full_page_that_ends_mid_timestamp_reads_that_timestamp_again(mocker):
    """Entries that share the oldest timestamp of a full page are not skipped, and the one read twice is merged."""
    t = int(_ctx()["end_time"].timestamp() * 1e9) - 1_000
    first = _page(mocker, [[str(t + 2), "a"], [str(t + 1), "b"], [str(t), "c1"]])
    second = _page(mocker, [[str(t), "c1"], [str(t), "c2"], [str(t - 5), "d"]])
    last = _page(mocker, [[str(t - 5), "d"]])  # Loki repeats the oldest entry, ending the walk below the limit
    conn = _loki(mocker, [first, second, last], ['{{job="a"}}'])
    conn._limit = 3
    observations = conn.collect(_ctx())
    post = requests.Session.post
    assert [call.kwargs["data"]["end"] for call in post.call_args_list[1:]] == [t + 1, t - 4]
    assert sorted(entry["body"] for entry in json.loads(observations[0]["body"])) == ["a", "b", "c1", "c2", "d"]


def test_a_full_page_that_shares_one_timestamp_is_reported_as_a_tie(mocker):
    t = int(_ctx()["end_time"].timestamp() * 1e9) - 1_000
    first = _page(mocker, [[str(t + 5), "a"], [str(t), "b"]])
    tie = _page(mocker, [[str(t), "b"], [str(t), "c"]])
    last = _page(mocker, [])
    conn = _loki(mocker, [first, tie, last], ['{{job="a"}}'])
    conn._limit = 2
    with pytest.raises(PartialCollectionError, match="a full page shares one timestamp") as error:
        conn.collect(_ctx())
    assert requests.Session.post.call_args_list[2].kwargs["data"]["end"] == t
    assert len(error.value.observations) == 1


def test_the_window_bounds_are_exact_nanoseconds_and_include_the_end(mocker):
    """A float timestamp would be off by tens of ns at .999999 s; the end is exclusive in Loki, so it gets 1 ns."""
    from datetime import datetime, timezone

    start = datetime(2026, 5, 1, 12, 0, 0, 999_999, tzinfo=timezone.utc)
    end = datetime(2026, 5, 1, 12, 30, 0, 999_999, tzinfo=timezone.utc)
    conn = _loki(mocker, [_page(mocker, [])], ['{{job="a"}}'])
    conn.collect({**_ctx(), "start_time": start, "end_time": end})
    data = requests.Session.post.call_args.kwargs["data"]
    assert (data["start"], data["end"]) == (1_777_636_800_999_999_000, 1_777_638_600_999_999_001)


# The error of a failed query.
FAILED_QUERY = requests.ConnectionError("refused")
# A full page at the page size of 2.
FULL_PAGE = [["1777637000000000000", "a"], ["1777636900000000000", "b"]]


@pytest.mark.parametrize(
    ("pages", "templates", "attributes"),
    [
        pytest.param(
            [FULL_PAGE, [["1777636850000000000", "c"], ["1777636820000000000", "d"]]],
            ['{{job="a"}}'],
            (True, None),
            id="page-limit",
        ),
        pytest.param([FULL_PAGE, FAILED_QUERY], ['{{job="a"}}'], (True, None), id="later-page-failed"),
        pytest.param(
            [FAILED_QUERY, [["1777636800000000000", "line"]]],
            ['{{job="a"}}', '{{job="b"}}'],
            (False, FAILED_QUERY),
            id="failed-query-beside-an-answered-one",
        ),
        pytest.param([FAILED_QUERY], ['{{job="a"}}'], (False, None), id="every-query-failed"),
    ],
)
def test_the_attributes_describe_the_last_collection(mocker, monkeypatch, pages, templates, attributes):
    from attribution_blueprint.connectors.logs.loki import connector

    monkeypatch.setattr(connector, "MAX_PAGES", 2)
    conn = _loki(mocker, [p if isinstance(p, Exception) else _page(mocker, p) for p in pages], templates)
    conn._limit = 2
    conn.truncated, conn.first_failure = not attributes[0], RuntimeError("an earlier collection")

    with contextlib.suppress(PartialCollectionError, requests.ConnectionError):
        conn.collect(_ctx())

    assert (conn.truncated, conn.first_failure) == attributes
