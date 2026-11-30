# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Evaluate the rendered Loki rules with a local Loki over pushed operational records.

Set LOKI to a Loki binary, or put one named ``loki`` on PATH, to run these tests; without one they are skipped.
Each test uses its own installation, so the tests share one Loki.
"""

import json
import os
import shutil
import socket
import subprocess
import time
import urllib.parse
import urllib.request
from collections.abc import Iterator, Mapping

import pytest

from attribution_blueprint.monitoring import Expectations, RuleRenderer
from attribution_blueprint.monitoring.dashboards import dashboards
from attribution_blueprint.monitoring.rules import DEFAULT_RECORDS_SELECTOR, unfinished_executions

LOKI = os.environ.get("LOKI") or shutil.which("loki")
pytestmark = pytest.mark.skipif(LOKI is None, reason="Loki is not available")
_STARTUP_SECONDS = 120


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class _Loki:
    """A running single-binary Loki that takes records and answers instant queries at one fixed time."""

    def __init__(self, base: str) -> None:
        self._base = base
        self.now = time.time()

    def push(self, records: list[tuple[int, Mapping[str, object]]]) -> None:
        """Push records, each ``seconds`` before ``now``, to the operational records stream."""
        values = [[str(int((self.now - ago) * 1e9)), json.dumps(record)] for ago, record in records]
        body = json.dumps({"streams": [{"stream": {"service_name": "attribution-records"}, "values": values}]})
        request = urllib.request.Request(
            f"{self._base}/loki/api/v1/push", body.encode(), {"Content-Type": "application/json"}
        )
        urllib.request.urlopen(request, timeout=10).close()

    def query(self, expr: str) -> list[tuple[dict[str, str], float]]:
        """Return each series of an instant query at ``now`` with its value."""
        params = urllib.parse.urlencode({"query": expr, "time": str(int(self.now * 1e9))})
        with urllib.request.urlopen(f"{self._base}/loki/api/v1/query?{params}", timeout=10) as response:
            result = json.load(response)["data"]["result"]
        return [(series["metric"], float(series["value"][1])) for series in result]


@pytest.fixture(scope="session")
def loki(tmp_path_factory) -> Iterator[_Loki]:
    data = tmp_path_factory.mktemp("loki")
    http, grpc = _free_port(), _free_port()
    config = data / "loki.yaml"
    config.write_text(
        f"""
auth_enabled: false
server: {{http_listen_address: 127.0.0.1, http_listen_port: {http}, grpc_listen_address: 127.0.0.1,
  grpc_listen_port: {grpc}, log_level: warn}}
common:
  instance_addr: 127.0.0.1
  path_prefix: {data}
  replication_factor: 1
  ring: {{kvstore: {{store: inmemory}}}}
  storage: {{filesystem: {{chunks_directory: {data}/chunks, rules_directory: {data}/rules}}}}
schema_config:
  configs:
    - {{from: "2020-01-01", store: tsdb, object_store: filesystem, schema: v13, index: {{prefix: index_, period: 24h}}}}
analytics: {{reporting_enabled: false}}
"""
    )
    with open(data / "loki.log", "w") as log:
        process = subprocess.Popen([LOKI, f"-config.file={config}"], stdout=log, stderr=subprocess.STDOUT)
    base = f"http://127.0.0.1:{http}"
    try:
        _wait_ready(base, process)
        yield _Loki(base)
    finally:
        process.terminate()
        process.wait(timeout=30)


def _wait_ready(base: str, process: subprocess.Popen) -> None:
    deadline = time.monotonic() + _STARTUP_SECONDS
    while time.monotonic() < deadline and process.poll() is None:
        try:
            with urllib.request.urlopen(f"{base}/ready", timeout=2) as response:
                if response.read().strip() == b"ready":
                    return
        except OSError:
            pass
        time.sleep(0.5)
    pytest.fail("Loki did not become ready")


def _loki_alerts(document: dict, name: str) -> list[dict]:
    rules = RuleRenderer(Expectations.parse(document), "https://runbooks.example", DEFAULT_RECORDS_SELECTOR).loki()
    return [rule for group in rules["groups"] for rule in group["rules"] if rule.get("alert") == name]


def _record(installation: str, kind: str, status: str, **fields: object) -> dict[str, object]:
    return {"installation_id": installation, "kind": kind, "status": status, **fields}


def _execution(name: str) -> dict[str, object]:
    return {"execution": {"context_id": name, "attempt_id": "1"}}


def test_an_execution_started_before_the_window_does_not_raise_coverage(loki):
    """Coverage counts only executions started in the window, so an earlier one cannot hide a failure."""
    inst = "coverage-earlier"
    (drop,) = _loki_alerts(
        {"installations": [{"installation": inst, "owner": "o", "min_completeness": 0.9}]},
        "AttributionCompletenessDrop",
    )
    started = _record(inst, "context_started", "running", config="c")
    loki.push(
        [
            (7200, {**started, **_execution("earlier")}),
            (600, {**_record(inst, "context_finished", "attributed", config="c"), **_execution("earlier")}),
            (1800, {**started, **_execution("attributed")}),
            (1700, {**_record(inst, "context_finished", "attributed", config="c"), **_execution("attributed")}),
            (1800, {**started, **_execution("failed")}),
            (1700, {**_record(inst, "context_finished", "failed", config="c"), **_execution("failed")}),
        ]
    )
    assert loki.query(drop["expr"]) == [({"installation_id": inst, "config": "c"}, 0.5)]


def test_required_names_with_a_dot_match_only_themselves(loki):
    """An optional output or source whose name differs only where a required name has a dot never pages."""
    inst = "dotted-names"
    document = {
        "installations": [
            {"installation": inst, "owner": "o", "required_outputs": ["db.v1"], "required_sources": ["sys.log"]}
        ]
    }
    (output,) = _loki_alerts(document, "AttributionRequiredOutputFailing")
    (evidence,) = _loki_alerts(document, "AttributionRequiredEvidenceFailing")
    delivery = {"config": "c", "source": "report"}
    loki.push(
        [
            (60, _record(inst, "delivery", "succeeded", destination="db.v1", **delivery)),
            (60, _record(inst, "delivery", "failed", destination="dbxv1", **delivery)),
            (60, _record(inst, "evidence", "collected", evidence_source="sys.log", config="c")),
            (60, _record(inst, "evidence", "collection_failed", evidence_source="sysxlog", config="c")),
        ]
    )
    assert (loki.query(output["expr"]), loki.query(evidence["expr"])) == ([], [])
    loki.push(
        [
            (30, _record(inst, "delivery", "failed", destination="db.v1", **delivery)),
            (30, _record(inst, "evidence", "unavailable", evidence_source="sys.log", config="c")),
        ]
    )
    assert loki.query(output["expr"]) == [({"installation_id": inst, "destination": "db.v1"}, 1)]
    assert loki.query(evidence["expr"]) == [({"installation_id": inst, "evidence_source": "sys.log"}, 1)]


@pytest.mark.parametrize(
    ("name", "failure"),
    [
        ("AttributionRequiredOutputFailing", {"kind": "delivery", "status": "failed", "destination": "db"}),
        ("AttributionRequiredEvidenceFailing", {"kind": "evidence", "status": "unavailable", "evidence_source": "s"}),
        ("AttributionCompletenessDrop", {"kind": "context_started", "status": "running", **_execution("e")}),
    ],
)
def test_a_ticket_check_raises_its_record_alerts_as_tickets_and_a_paging_check_still_pages(loki, name, failure):
    inst = f"routing-{name}"
    checks = [
        {"config": "quiet", "path": "test", "deadline": "1h", "alerts": "ticket"},
        {"config": "loud", "deadline": "1h"},
    ]
    document = {
        "installations": [
            {
                "installation": inst,
                "owner": "o",
                "checks": checks,
                "required_outputs": ["db"],
                "required_sources": ["s"],
                "min_completeness": 0.9,
            }
        ]
    }
    rules = _loki_alerts(document, name)
    failure = {"installation_id": inst, "source": "report", **failure}

    def routed_to(config: str, path: str | None, ago: int) -> list[str | None]:
        loki.push([(ago, {**failure, "config": config, **({} if path is None else {"path": path})})])
        return sorted((rule["labels"].get("alerts") or "page" for rule in rules if loki.query(rule["expr"])))

    assert routed_to("quiet", "test", 120) == ["ticket"]
    assert routed_to("loud", None, 60) == ["page", "ticket"]


def test_an_optional_output_that_fails_shows_on_the_delivery_dashboard_and_raises_no_alert(loki):
    """Only required outputs page; an optional one's failures are for the dashboards."""
    inst = "optional-output"
    rules = RuleRenderer(
        Expectations.parse(
            {
                "installations": [
                    {"installation": inst, "owner": "o", "required_outputs": ["db"], "min_completeness": 0.5}
                ]
            }
        ),
        "https://runbooks.example",
    ).loki()
    alerts = [rule for group in rules["groups"] for rule in group["rules"]]
    report = {"config": "c", "source": "report", "destination": "audit"}
    loki.push(
        [
            (120, {**_record(inst, "delivery", "failed", **report), **_execution("e")}),
            (120, _record(inst, "delivery", "failed", **report)),
            (120, _record(inst, "delivery", "uncertain", **report)),
        ]
    )
    assert {rule["alert"]: loki.query(rule["expr"]) for rule in alerts} == {rule["alert"]: [] for rule in alerts}
    (panel,) = (
        panel
        for panel in dashboards()["attribution-delivery.json"]["panels"]
        if panel["title"] == "Deliveries by destination and result"
    )
    expr = panel["targets"][0]["expr"].replace("$installation", inst).replace("$__interval", "5m")
    assert loki.query(expr) == [({"installation_id": inst, "destination": "audit", "status": "failed"}, 1)]


def test_unfinished_executions_are_those_started_without_a_finished_record(loki):
    """Each attempt counts on its own, so a retry that has not finished stays listed after the earlier one finished."""
    inst = "unfinished-list"
    started = _record(inst, "context_started", "running", config="c")
    retry = {"execution": {"context_id": "retried", "attempt_id": "2"}}
    loki.push(
        [
            (1800, {**started, **_execution("done")}),
            (1700, {**_record(inst, "context_finished", "attributed", config="c"), **_execution("done")}),
            (1800, {**started, **_execution("retried")}),
            (1700, {**_record(inst, "context_finished", "failed", config="c"), **_execution("retried")}),
            (1600, {**started, **retry}),
            (1500, {**started, **_execution("hung")}),
        ]
    )
    records = f'{DEFAULT_RECORDS_SELECTOR} | json | installation_id="{inst}"'

    def listed(window: str) -> list[tuple[str, str, str]]:
        return sorted(
            (labels["config"], labels["execution_context_id"], labels["execution_attempt_id"])
            for labels, _value in loki.query(unfinished_executions(records, window))
        )

    assert listed("1d") == [("c", "hung", "1"), ("c", "retried", "2")]
    # An execution started before the window is no longer listed.
    assert listed("1550s") == [("c", "hung", "1")]


def test_the_service_probes_of_a_check_with_alerts_off_raise_no_ticket(loki):
    """A probe record names its configuration, so a check set to ``alerts: none`` leaves out its own probes."""
    inst = "probe-muted"
    document = {
        "installations": [
            {
                "installation": inst,
                "owner": "o",
                "checks": [
                    {"config": "muted", "path": "test", "deadline": "1h", "alerts": "none"},
                    {"config": "loud", "deadline": "1h"},
                ],
            }
        ]
    }
    (rule,) = _loki_alerts(document, "AttributionServiceProbeFailing")
    probe = {"component": "attribution_service", "source": "probe"}

    loki.push([(120, _record(inst, "probe", "unreachable", config="muted", path="test", **probe))])
    assert loki.query(rule["expr"]) == []
    loki.push([(60, _record(inst, "probe", "unreachable", config="loud", **probe))])
    assert [labels for labels, _ in loki.query(rule["expr"])] == [{"installation_id": inst}]
