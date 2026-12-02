# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from attribution_blueprint.config import load_config
from attribution_blueprint.connectors.attribution import AttributionConnector
from attribution_blueprint.connectors.execution_contexts.kueue import _build_prometheus_metrics
from attribution_blueprint.connectors.execution_contexts.slurm import SlurmExecutionContextAdapter
from attribution_blueprint.connectors.logs.victorialogs import VictoriaLogsConnector
from attribution_blueprint.connectors.outputs.sqlite import SQLiteOutput
from attribution_blueprint.connectors.outputs.stdout import StdoutOutput
from attribution_blueprint.exceptions import MCAError
from attribution_blueprint.kubernetes.daemon.config import build_kubernetes_daemon_client

FIXTURE = Path(__file__).parent / "fixtures" / "config.toml"


def test_loads_valid_config():
    cfg = load_config(FIXTURE)

    assert isinstance(cfg.attribution, AttributionConnector)
    assert len(cfg.execution_context_adapters) == 1
    assert isinstance(cfg.execution_context_adapters[0], SlurmExecutionContextAdapter)
    assert len(cfg.outputs) == 1
    assert isinstance(cfg.outputs[0], StdoutOutput)
    assert cfg.log_connectors == []
    assert cfg.metrics_connectors == []
    assert cfg.gpus_per_node is None


def test_workload_gpus_per_node_loaded(tmp_path):
    p = tmp_path / "c.toml"
    p.write_text(
        '[attribution]\nservice_url = "http://x"\n'
        '[eca]\ncomponent = "slurm"\n'
        '[output.console]\ncomponent = "stdout"\n'
        "[workload]\ngpus_per_node = 8\n"
    )
    cfg = load_config(p)
    assert cfg.gpus_per_node == 8


def test_execution_context_alias_works(tmp_path):
    """[execution_context] is an alias for [eca]."""
    p = tmp_path / "c.toml"
    p.write_text(
        '[attribution]\nservice_url = "http://x"\n'
        '[execution_context]\ncomponent = "slurm"\n'
        '[output.console]\ncomponent = "stdout"\n'
    )
    cfg = load_config(p)
    assert isinstance(cfg.execution_context_adapters[0], SlurmExecutionContextAdapter)


def test_static_eca_loaded_from_toml(tmp_path):
    from attribution_blueprint.connectors.execution_contexts.static import StaticExecutionContextAdapter

    p = tmp_path / "c.toml"
    p.write_text(
        '[attribution]\nservice_url = "http://x"\n'
        '[eca]\ncomponent = "static"\n'
        "[eca.static]\n"
        'id = "sample-static-job"\n'
        'start_time = "2026-05-08T12:14:30+00:00"\n'
        'end_time = "2026-05-08T18:01:01+00:00"\n'
        'timezone = "America/Los_Angeles"\n'
        'nodes = ["example-node-003", "example-node-005"]\n'
        'state = "FAILED"\n'
        "gpu_count = 6\n"
        '[output.console]\ncomponent = "stdout"\n'
    )
    cfg = load_config(p)
    assert len(cfg.execution_context_adapters) == 1
    eca = cfg.execution_context_adapters[0]
    assert isinstance(eca, StaticExecutionContextAdapter)
    assert eca._id == "sample-static-job"
    assert eca._attempt_id == "0"
    assert eca._nodes == ["example-node-003", "example-node-005"]
    assert eca._state == "FAILED"
    assert eca.discover()[0]["gpu_count"] == 6
    assert eca.discover()[0]["timezone"] == "America/Los_Angeles"


def test_static_eca_missing_fields_raises(tmp_path):
    p = tmp_path / "c.toml"
    p.write_text(
        '[attribution]\nservice_url = "http://x"\n'
        '[eca]\ncomponent = "static"\n'
        '[eca.static]\nid = "1"\n'
        '[output.console]\ncomponent = "stdout"\n'
    )
    with pytest.raises(MCAError, match="missing required keys"):
        load_config(p)


def test_static_eca_contexts_path_loaded_from_toml(tmp_path):
    contexts_path = tmp_path / "contexts.json"
    contexts_path.write_text(
        json.dumps(
            {
                "contexts": [
                    {
                        "id": "workload-context-0001",
                        "attempt_id": "1",
                        "start_time": "2026-05-23T00:00:00+00:00",
                        "end_time": "2026-05-23T00:01:00+00:00",
                        "timezone": "UTC",
                        "nodes": ["node-0001"],
                        "gpu_count": "3",
                        "state": "FAILED",
                        "failure_reason": "gpu_nvlink_unhealthy",
                    },
                    {
                        "id": "workload-context-0002",
                        "attempt_id": "2",
                        "start_time": "2026-05-23T00:02:00+00:00",
                        "end_time": "2026-05-23T00:03:00+00:00",
                        "nodes": ["node-0002"],
                        "state": "FAILED",
                        "failure_reason": "gpu_fall_off_bus",
                    },
                ]
            }
        ),
        encoding="utf-8",
    )
    p = tmp_path / "c.toml"
    p.write_text(
        '[attribution]\nservice_url = "http://x"\n'
        '[eca]\ncomponent = "static"\n'
        "[eca.static]\n"
        f'contexts_path = "{contexts_path}"\n'
        '[output.console]\ncomponent = "stdout"\n'
    )

    cfg = load_config(p)
    ctxs = cfg.execution_context_adapters[0].discover()

    assert [ctx["id"] for ctx in ctxs] == ["workload-context-0001", "workload-context-0002"]
    assert ctxs[0]["scheduler"] == "static"
    assert ctxs[0]["job_id"] == "workload-context-0001"
    assert ctxs[0]["gpu_count"] == 3
    assert ctxs[0]["timezone"] == "UTC"
    assert ctxs[0]["failure_reason"] == "gpu_nvlink_unhealthy"


def test_static_eca_contexts_path_rejects_invalid_timezone(tmp_path):
    contexts_path = tmp_path / "contexts.json"
    contexts_path.write_text(
        json.dumps(
            [
                {
                    "id": "workload-context-0001",
                    "start_time": "2026-05-23T00:00:00+00:00",
                    "end_time": "2026-05-23T00:01:00+00:00",
                    "timezone": "Not/A/Zone",
                    "nodes": ["node-0001"],
                }
            ]
        ),
        encoding="utf-8",
    )
    config_path = tmp_path / "c.toml"
    config_path.write_text(
        '[attribution]\nservice_url = "http://x"\n'
        '[eca]\ncomponent = "static"\n'
        "[eca.static]\n"
        f'contexts_path = "{contexts_path}"\n'
        '[output.console]\ncomponent = "stdout"\n'
    )

    with pytest.raises(MCAError, match="valid IANA timezone key"):
        load_config(config_path)


def test_static_eca_attempt_id_from_toml(tmp_path):
    p = tmp_path / "c.toml"
    p.write_text(
        '[attribution]\nservice_url = "http://x"\n'
        '[eca]\ncomponent = "static"\n'
        "[eca.static]\n"
        'id = "sample-job-001"\n'
        'attempt_id = "1"\n'
        'start_time = "2026-05-08T12:14:30+00:00"\n'
        'end_time = "2026-05-08T18:01:01+00:00"\n'
        'nodes = ["example-node-001"]\n'
        '[output.console]\ncomponent = "stdout"\n'
    )
    cfg = load_config(p)
    ctx = cfg.execution_context_adapters[0].discover()[0]
    assert ctx["attempt_id"] == "1"


def test_workload_gpus_per_node_invalid_raises(tmp_path):
    p = tmp_path / "c.toml"
    p.write_text(
        '[attribution]\nservice_url = "http://x"\n'
        '[eca]\ncomponent = "slurm"\n'
        '[output.console]\ncomponent = "stdout"\n'
        "[workload]\ngpus_per_node = 0\n"
    )
    with pytest.raises(MCAError, match="gpus_per_node"):
        load_config(p)


def test_unknown_output_component_raises(tmp_path):
    p = tmp_path / "c.toml"
    p.write_text(
        '[attribution]\nservice_url = "http://x"\n[eca]\ncomponent = "slurm"\n[output.console]\ncomponent = "carrier-pigeon"\n'
    )
    with pytest.raises(MCAError, match="invalid component"):
        load_config(p)


def test_unknown_eca_component_raises(tmp_path):
    p = tmp_path / "c.toml"
    p.write_text(
        '[attribution]\nservice_url = "http://x"\n[eca]\ncomponent = "k8s"\n[output.console]\ncomponent = "stdout"\n'
    )
    with pytest.raises(MCAError, match="invalid component"):
        load_config(p)


def test_loki_log_connector_built_per_source(monkeypatch, tmp_path):
    monkeypatch.setenv("ATTRIBUTION_TEST_TOKEN", "x")
    p = tmp_path / "c.toml"
    p.write_text(
        '[attribution]\nservice_url = "http://x"\n'
        '[eca]\ncomponent = "slurm"\n'
        '[output.console]\ncomponent = "stdout"\n'
        '[log.applog]\ncomponent = "loki"\n'
        '[log.applog.loki]\nendpoint = "https://loki.example"\n'
        'query_kwargs = { service_name = "c", app = "ml" }\n'
        '[log.applog.loki.auth]\ntype = "token"\ntoken_env = "ATTRIBUTION_TEST_TOKEN"\n'
        '[log.syslog]\ncomponent = "loki"\n'
        '[log.syslog.loki]\nendpoint = "https://loki.example"\n'
        'query_kwargs = { service_name = "c" }\n'
        '[log.syslog.loki.auth]\ntype = "token"\ntoken_env = "ATTRIBUTION_TEST_TOKEN"\n'
    )
    cfg = load_config(p)
    assert len(cfg.log_connectors) == 2
    sources = sorted(c.source.value for c in cfg.log_connectors)
    assert sources == ["applog", "syslog"]


def test_loki_health_check_connector_uses_configured_queries(monkeypatch, tmp_path):
    """Node health-check logs (e.g. a HealthCheckProgram's syslog tag) feed the
    service's HEALTH_CHECK source; there are no bundled templates, so the
    site supplies the selector."""
    monkeypatch.setenv("ATTRIBUTION_TEST_TOKEN", "x")
    p = tmp_path / "c.toml"
    p.write_text(
        '[attribution]\nservice_url = "http://x"\n'
        '[eca]\ncomponent = "slurm"\n'
        '[output.console]\ncomponent = "stdout"\n'
        '[log.health_check]\ncomponent = "loki"\n'
        '[log.health_check.loki]\nendpoint = "https://loki.example"\n'
        'query = \'{{service_name="c", syslog_identifier="site-health-check"}}\'\n'
        '[log.health_check.loki.auth]\ntype = "token"\ntoken_env = "ATTRIBUTION_TEST_TOKEN"\n'
    )
    cfg = load_config(p)
    assert [c.source.value for c in cfg.log_connectors] == ["health_check"]
    assert cfg.log_connectors[0]._templates == ['{{service_name="c", syslog_identifier="site-health-check"}}']


@pytest.mark.parametrize(
    "queries_line",
    ["", "queries = []\n", 'query = ""\n', 'queries = [""]\n', 'queries = ["  ", ""]\n'],
    ids=["omitted", "empty-list", "blank-query", "blank-in-list", "only-blanks-in-list"],
)
def test_loki_health_check_without_queries_is_a_config_error(monkeypatch, tmp_path, queries_line):
    """No bundled templates exist for HEALTH_CHECK, so omitting `query`/`queries`,
    or giving only an empty list or blank strings, must surface as MCAError
    (clean usage message) rather than the connector's ValueError or a connector
    that sends an empty LogQL query."""
    monkeypatch.setenv("ATTRIBUTION_TEST_TOKEN", "x")
    p = tmp_path / "c.toml"
    p.write_text(
        '[attribution]\nservice_url = "http://x"\n'
        '[eca]\ncomponent = "slurm"\n'
        '[output.console]\ncomponent = "stdout"\n'
        '[log.health_check]\ncomponent = "loki"\n'
        '[log.health_check.loki]\nendpoint = "https://loki.example"\n'
        f"{queries_line}"
        'query_kwargs = { service_name = "c" }\n'
        '[log.health_check.loki.auth]\ntype = "token"\ntoken_env = "ATTRIBUTION_TEST_TOKEN"\n'
    )
    with pytest.raises(MCAError, match="log.health_check.loki requires query or queries"):
        load_config(p)


def test_loki_empty_queries_still_override_bundled_templates(monkeypatch, tmp_path):
    """For a source with bundled templates, `queries = []` keeps meaning "run no query".

    Only HEALTH_CHECK, which has no bundled set, treats an empty list as an error.
    """
    monkeypatch.setenv("ATTRIBUTION_TEST_TOKEN", "x")
    p = tmp_path / "c.toml"
    p.write_text(
        '[attribution]\nservice_url = "http://x"\n'
        '[eca]\ncomponent = "slurm"\n'
        '[output.console]\ncomponent = "stdout"\n'
        '[log.syslog]\ncomponent = "loki"\n'
        '[log.syslog.loki]\nendpoint = "https://loki.example"\nqueries = []\n'
        '[log.syslog.loki.auth]\ntype = "token"\ntoken_env = "ATTRIBUTION_TEST_TOKEN"\n'
    )
    cfg = load_config(p)
    assert cfg.log_connectors[0]._templates == []


def test_loki_unset_token_env_raises_mca_error(monkeypatch, tmp_path):
    """Unset token_env surfaces as MCAError so the CLI's parser.error path
    produces a clean usage message and exit code 2, rather than a Python
    traceback from an uncaught KeyError."""
    monkeypatch.delenv("DOES_NOT_EXIST_XYZ", raising=False)
    p = tmp_path / "c.toml"
    p.write_text(
        '[attribution]\nservice_url = "http://x"\n'
        '[eca]\ncomponent = "slurm"\n'
        '[output.console]\ncomponent = "stdout"\n'
        '[log.syslog]\ncomponent = "loki"\n'
        '[log.syslog.loki]\nendpoint = "https://loki.example"\n'
        'query_kwargs = { service_name = "c" }\n'
        '[log.syslog.loki.auth]\ntype = "token"\ntoken_env = "DOES_NOT_EXIST_XYZ"\n'
    )
    with pytest.raises(MCAError, match="DOES_NOT_EXIST_XYZ"):
        load_config(p)


def test_loki_unknown_auth_type_raises(tmp_path):
    p = tmp_path / "c.toml"
    p.write_text(
        '[attribution]\nservice_url = "http://x"\n'
        '[eca]\ncomponent = "slurm"\n'
        '[output.console]\ncomponent = "stdout"\n'
        '[log.syslog]\ncomponent = "loki"\n'
        '[log.syslog.loki]\nendpoint = "https://loki.example"\n'
        '[log.syslog.loki.auth]\ntype = "smoke-signal"\n'
    )
    with pytest.raises(MCAError, match=r"unknown loki\.auth type: 'smoke-signal'"):
        load_config(p)


@pytest.mark.parametrize("config_path", ["eca.kueue.kubernetes_daemon", "eca.kueue.prometheus_metrics"])
@pytest.mark.parametrize(
    ("auth", "message"),
    [
        ({"type": "token"}, "{config_path}.auth type=token requires token_env"),
        ({"type": "mtls"}, "{config_path}.auth type=mtls requires cert_path and key_path"),
        ({"type": "smoke-signal"}, "unknown {config_path}.auth type: 'smoke-signal'"),
        ({}, "unknown {config_path}.auth type: None"),
    ],
)
def test_eca_auth_errors_include_config_path(config_path, auth, message):
    spec = {"endpoint": "http://example.invalid", "auth": auth}
    with pytest.raises(MCAError) as error:
        if config_path.endswith("kubernetes_daemon"):
            build_kubernetes_daemon_client(spec, config_path=config_path)
        else:
            _build_prometheus_metrics(spec)
    assert str(error.value) == message.format(config_path=config_path)


def test_sqlite_output(tmp_path):
    p = tmp_path / "c.toml"
    p.write_text(
        '[attribution]\nservice_url = "https://svc"\n'
        '[eca]\ncomponent = "slurm"\n'
        '[output.primary]\ncomponent = "sqlite"\n[output.primary.sqlite]\npath = "./out.db"\n'
    )
    cfg = load_config(p)
    assert len(cfg.outputs) == 1
    assert isinstance(cfg.outputs[0], SQLiteOutput)


def test_promql_metrics_connector_built(monkeypatch, tmp_path):
    from attribution_blueprint.connectors.metrics.promql import PromQLMetricsConnector
    from attribution_blueprint.types import Source

    monkeypatch.setenv("ATTRIBUTION_TEST_MIMIR_TOKEN", "x")
    p = tmp_path / "c.toml"
    p.write_text(
        '[attribution]\nservice_url = "http://x"\n'
        '[eca]\ncomponent = "slurm"\n'
        '[output.console]\ncomponent = "stdout"\n'
        '[metrics.node_metrics]\ncomponent = "promql"\n'
        "[metrics.node_metrics.promql]\n"
        'endpoint = "https://mimir.example/prometheus"\n'
        'cluster = "example-cluster"\n'
        "[metrics.node_metrics.promql.auth]\n"
        'type = "token"\ntoken_env = "ATTRIBUTION_TEST_MIMIR_TOKEN"\n'
    )
    cfg = load_config(p)
    assert len(cfg.metrics_connectors) == 1
    conn = cfg.metrics_connectors[0]
    assert isinstance(conn, PromQLMetricsConnector)
    assert conn.source == Source.NODE_METRICS


def test_promql_metrics_connector_built_without_auth(tmp_path):
    from attribution_blueprint.connectors.metrics.promql import PromQLMetricsConnector
    from attribution_blueprint.types import Source

    p = tmp_path / "c.toml"
    p.write_text(
        '[attribution]\nservice_url = "http://x"\n'
        '[eca]\ncomponent = "slurm"\n'
        '[output.console]\ncomponent = "stdout"\n'
        '[metrics.node_metrics]\ncomponent = "promql"\n'
        "[metrics.node_metrics.promql]\n"
        'endpoint = "https://prom.example"\n'
        'cluster = "example-cluster"\n'
    )
    cfg = load_config(p)
    assert len(cfg.metrics_connectors) == 1
    conn = cfg.metrics_connectors[0]
    assert isinstance(conn, PromQLMetricsConnector)
    assert conn.source == Source.NODE_METRICS


def test_promql_queries_extend_bundled_templates(monkeypatch, tmp_path):
    from attribution_blueprint.connectors.metrics.promql.templates import TEMPLATES
    from attribution_blueprint.types import Source

    monkeypatch.setenv("ATTRIBUTION_TEST_MIMIR_TOKEN", "x")
    p = tmp_path / "c.toml"
    p.write_text(
        '[attribution]\nservice_url = "http://x"\n'
        '[eca]\ncomponent = "slurm"\n'
        '[output.console]\ncomponent = "stdout"\n'
        '[metrics.node_metrics]\ncomponent = "promql"\n'
        "[metrics.node_metrics.promql]\n"
        'endpoint = "https://mimir.example"\n'
        'cluster = "c"\n'
        "[metrics.node_metrics.promql.queries]\n"
        "my_custom_drop = 'increase({name}{{net_host_name=~\"{nodes}\"}}[5m]) > 100'\n"
        "[metrics.node_metrics.promql.auth]\n"
        'type = "token"\ntoken_env = "ATTRIBUTION_TEST_MIMIR_TOKEN"\n'
    )
    cfg = load_config(p)
    conn = cfg.metrics_connectors[0]
    # The connector merges bundled defaults with the customer's queries.
    assert "my_custom_drop" in conn._templates
    for bundled_name in TEMPLATES[Source.NODE_METRICS]:
        assert bundled_name in conn._templates


def test_promql_requires_cluster(monkeypatch, tmp_path):
    monkeypatch.setenv("ATTRIBUTION_TEST_MIMIR_TOKEN", "x")
    p = tmp_path / "c.toml"
    p.write_text(
        '[attribution]\nservice_url = "http://x"\n'
        '[eca]\ncomponent = "slurm"\n'
        '[output.console]\ncomponent = "stdout"\n'
        '[metrics.node_metrics]\ncomponent = "promql"\n'
        "[metrics.node_metrics.promql]\n"
        'endpoint = "https://mimir.example"\n'
        "[metrics.node_metrics.promql.auth]\n"
        'type = "token"\ntoken_env = "ATTRIBUTION_TEST_MIMIR_TOKEN"\n'
    )
    with pytest.raises(MCAError, match="cluster"):
        load_config(p)


def test_promql_requires_endpoint(monkeypatch, tmp_path):
    monkeypatch.setenv("ATTRIBUTION_TEST_MIMIR_TOKEN", "x")
    p = tmp_path / "c.toml"
    p.write_text(
        '[attribution]\nservice_url = "http://x"\n'
        '[eca]\ncomponent = "slurm"\n'
        '[output.console]\ncomponent = "stdout"\n'
        '[metrics.node_metrics]\ncomponent = "promql"\n'
        '[metrics.node_metrics.promql]\ncluster = "c"\n'
        "[metrics.node_metrics.promql.auth]\n"
        'type = "token"\ntoken_env = "ATTRIBUTION_TEST_MIMIR_TOKEN"\n'
    )
    with pytest.raises(MCAError, match="endpoint"):
        load_config(p)


def test_loki_node_label_from_toml(monkeypatch, tmp_path):
    """`node_label` in TOML reaches the connector so non-default Loki schemas
    (hostname / net_host_name / etc.) can be wired without code edits."""
    monkeypatch.setenv("ATTRIBUTION_TEST_TOKEN", "x")
    p = tmp_path / "c.toml"
    p.write_text(
        '[attribution]\nservice_url = "http://x"\n'
        '[eca]\ncomponent = "slurm"\n'
        '[output.console]\ncomponent = "stdout"\n'
        '[log.syslog]\ncomponent = "loki"\n'
        '[log.syslog.loki]\nendpoint = "https://loki.example"\n'
        'node_label = "hostname"\n'
        'query_kwargs = { service_name = "c" }\n'
        '[log.syslog.loki.auth]\ntype = "token"\ntoken_env = "ATTRIBUTION_TEST_TOKEN"\n'
    )
    cfg = load_config(p)
    assert len(cfg.log_connectors) == 1
    assert cfg.log_connectors[0]._node_label == "hostname"


def _victorialogs_config(log_sections: str) -> str:
    return (
        '[attribution]\nservice_url = "http://x"\n'
        '[eca]\ncomponent = "static"\n'
        '[eca.static]\nid = "1000001"\n'
        'start_time = "2026-01-15T00:00:00Z"\n'
        'end_time = "2026-01-15T10:00:00Z"\n'
        'nodes = ["node-11"]\n'
        '[output.console]\ncomponent = "stdout"\n'
        f"{log_sections}"
    )


def test_victorialogs_syslog_and_applog_build_without_auth(tmp_path):
    p = tmp_path / "c.toml"
    p.write_text(
        _victorialogs_config(
            '[log.syslog]\ncomponent = "victorialogs"\n'
            '[log.syslog.victorialogs]\nendpoint = "http://127.0.0.1:9428"\n'
            'query_kwargs = { service_name = "example-cluster" }\n'
            '[log.applog]\ncomponent = "victorialogs"\n'
            '[log.applog.victorialogs]\nendpoint = "http://127.0.0.1:9428"\n'
            'query_kwargs = { service_name = "example-cluster", app = "example-training" }\n'
        )
    )

    cfg = load_config(p)
    assert len(cfg.log_connectors) == 2
    assert all(isinstance(connector, VictoriaLogsConnector) for connector in cfg.log_connectors)
    assert {connector.source.value for connector in cfg.log_connectors} == {"applog", "syslog"}
    assert all(connector._auth is None for connector in cfg.log_connectors)


def test_victorialogs_token_auth_from_toml(monkeypatch, tmp_path):
    monkeypatch.setenv("ATTRIBUTION_TEST_VICTORIALOGS_TOKEN", "x")
    p = tmp_path / "c.toml"
    p.write_text(
        _victorialogs_config(
            '[log.syslog]\ncomponent = "victorialogs"\n'
            '[log.syslog.victorialogs]\nendpoint = "http://127.0.0.1:9428"\n'
            '[log.syslog.victorialogs.auth]\ntype = "token"\n'
            'token_env = "ATTRIBUTION_TEST_VICTORIALOGS_TOKEN"\n'
        )
    )

    cfg = load_config(p)
    assert cfg.log_connectors[0]._session.headers["Authorization"] == "Bearer x"


@pytest.mark.parametrize(
    ("settings", "message"),
    [
        ("[log.syslog.victorialogs]\n", "endpoint"),
        (
            '[log.syslog.victorialogs]\nendpoint = "http://127.0.0.1:9428"\n'
            '[log.syslog.victorialogs.auth]\ntype = "unknown"\n',
            r"unknown (victorialogs\.)?auth type",
        ),
        (
            '[log.syslog.victorialogs]\nendpoint = "http://127.0.0.1:9428"\nlimit = 0\n',
            "limit",
        ),
    ],
)
def test_victorialogs_invalid_configuration_raises(settings, message, tmp_path):
    p = tmp_path / "c.toml"
    p.write_text(_victorialogs_config(f'[log.syslog]\ncomponent = "victorialogs"\n{settings}'))

    with pytest.raises(MCAError, match=message):
        load_config(p)


def test_victorialogs_empty_node_field_disables_node_filter(tmp_path):
    p = tmp_path / "c.toml"
    p.write_text(
        _victorialogs_config(
            '[log.syslog]\ncomponent = "victorialogs"\n'
            '[log.syslog.victorialogs]\nendpoint = "http://127.0.0.1:9428"\n'
            'node_field = ""\n'
        )
    )

    cfg = load_config(p)
    assert cfg.log_connectors[0]._node_field is None


def test_victorialogs_example_config_loads():
    example = (
        Path(__file__).resolve().parents[1] / "examples" / "victorialogs" / ("attribution-blueprint.victorialogs.toml")
    )
    cfg = load_config(example)

    assert len(cfg.log_connectors) == 2
    assert all(isinstance(connector, VictoriaLogsConnector) for connector in cfg.log_connectors)


_CLUSTER_FROM_CONTEXT_SECTIONS = {
    "log": (
        '[log.syslog]\ncomponent = "victorialogs"\n'
        '[log.syslog.victorialogs]\nendpoint = "http://127.0.0.1:9428"\n'
        'query_kwargs = { cluster = "cluster-a" }\n',
        "NVAB_LOG_SYSLOG_VICTORIALOGS_CLUSTER_FROM_CONTEXT",
        ["log", "syslog", "victorialogs", "cluster_from_context"],
    ),
    "metrics": (
        '[metrics.node_metrics]\ncomponent = "promql"\n'
        '[metrics.node_metrics.promql]\nendpoint = "http://127.0.0.1:8428"\n'
        'cluster = "cluster-a"\n',
        "NVAB_METRICS_NODE_METRICS_PROMQL_CLUSTER_FROM_CONTEXT",
        ["metrics", "node_metrics", "promql", "cluster_from_context"],
    ),
}


def _cluster_from_context_connector(framework, tmp_path, *, toml_value=None, environ=None, cli_value=None):
    from attribution_blueprint.mca import build_config, load_settings

    section, _env, _cli = _CLUSTER_FROM_CONTEXT_SECTIONS[framework]
    if toml_value is not None:
        section += f"cluster_from_context = {toml_value}\n"
    p = tmp_path / "c.toml"
    p.write_text(_victorialogs_config(section))
    cli = [[*_cli, cli_value]] if cli_value is not None else None
    cfg = build_config(load_settings(p, cli_invocations=cli, environ=environ or {}))
    connectors = cfg.log_connectors if framework == "log" else cfg.metrics_connectors
    assert len(connectors) == 1
    return connectors[0]


@pytest.mark.parametrize("framework", ["log", "metrics"])
def test_cluster_from_context_defaults_to_false(framework, tmp_path):
    assert _cluster_from_context_connector(framework, tmp_path)._cluster_from_context is False


@pytest.mark.parametrize("framework", ["log", "metrics"])
@pytest.mark.parametrize(("toml_value", "expected"), [("true", True), ("false", False), ('"yes"', True)])
def test_cluster_from_context_from_toml(framework, toml_value, expected, tmp_path):
    connector = _cluster_from_context_connector(framework, tmp_path, toml_value=toml_value)
    assert connector._cluster_from_context is expected


@pytest.mark.parametrize("framework", ["log", "metrics"])
@pytest.mark.parametrize(("value", "expected"), [("true", True), ("1", True), ("false", False), ("0", False)])
def test_cluster_from_context_from_env(framework, value, expected, tmp_path):
    env_name = _CLUSTER_FROM_CONTEXT_SECTIONS[framework][1]
    connector = _cluster_from_context_connector(framework, tmp_path, toml_value="false", environ={env_name: value})
    assert connector._cluster_from_context is expected


@pytest.mark.parametrize("framework", ["log", "metrics"])
def test_cluster_from_context_from_cli(framework, tmp_path):
    connector = _cluster_from_context_connector(framework, tmp_path, cli_value="true")
    assert connector._cluster_from_context is True


@pytest.mark.parametrize(
    ("framework", "field"),
    [
        ("log", r"log\.syslog\.victorialogs\.cluster_from_context"),
        ("metrics", r"metrics\.node_metrics\.promql\.cluster_from_context"),
    ],
)
def test_cluster_from_context_rejects_non_bool(framework, field, tmp_path):
    with pytest.raises(MCAError, match=rf"{field}='maybe' must be a bool"):
        _cluster_from_context_connector(framework, tmp_path, toml_value='"maybe"')


def test_slurm_cluster_tz_from_toml(tmp_path):
    """Slurm ECA `cluster_tz` flows from TOML so the connector anchors sacct
    timestamps to the cluster timezone, not the blueprint host's."""
    from zoneinfo import ZoneInfo

    p = tmp_path / "c.toml"
    p.write_text(
        '[attribution]\nservice_url = "http://x"\n'
        '[eca]\ncomponent = "slurm"\n'
        '[eca.slurm]\ncluster_tz = "America/Los_Angeles"\n'
        '[output.console]\ncomponent = "stdout"\n'
    )
    cfg = load_config(p)
    assert cfg.execution_context_adapters[0].cluster_tz == ZoneInfo("America/Los_Angeles")


def test_static_eca_workload_framework_from_toml(tmp_path):
    """Static ECA accepts an optional `workload_framework` (e.g. megatron) and
    emits it on the produced ExecutionContext."""
    p = tmp_path / "c.toml"
    p.write_text(
        '[attribution]\nservice_url = "http://x"\n'
        '[eca]\ncomponent = "static"\n'
        "[eca.static]\n"
        'id = "1234"\n'
        'start_time = "2026-05-08T12:00:00+00:00"\n'
        'end_time = "2026-05-08T18:00:00+00:00"\n'
        'nodes = ["n1"]\n'
        'workload_framework = "megatron"\n'
        '[output.console]\ncomponent = "stdout"\n'
    )
    cfg = load_config(p)
    eca = cfg.execution_context_adapters[0]
    ctx = eca.discover()[0]
    assert ctx["workload_framework"] == "megatron"


def test_promql_queries_via_open_namespace_cli(monkeypatch, tmp_path):
    """Verify the `queries` _open namespace merges with bundled defaults: a customer-named
    metric is present alongside the bundled ones in the connector's templates."""
    monkeypatch.setenv("ATTRIBUTION_TEST_MIMIR_TOKEN", "x")
    p = tmp_path / "c.toml"
    p.write_text(
        '[attribution]\nservice_url = "http://x"\n'
        '[eca]\ncomponent = "slurm"\n'
        '[output.console]\ncomponent = "stdout"\n'
        '[metrics.node_metrics]\ncomponent = "promql"\n'
        "[metrics.node_metrics.promql]\n"
        'endpoint = "https://mimir.example"\ncluster = "c"\n'
        "[metrics.node_metrics.promql.queries]\n"
        "foo_dropped = 'increase({name}{{net_host_name=~\"{nodes}\"}}[5m])'\n"
        "[metrics.node_metrics.promql.auth]\n"
        'type = "token"\ntoken_env = "ATTRIBUTION_TEST_MIMIR_TOKEN"\n'
    )
    cfg = load_config(p)
    conn = cfg.metrics_connectors[0]
    assert "foo_dropped" in conn._templates
    # Bundled defaults still present:
    assert "node_infiniband_link_downed_total" in conn._templates


def test_promql_unset_token_env_raises_mca_error(monkeypatch, tmp_path):
    """Unset token_env for promql must surface as MCAError so the CLI's
    parser.error path produces a clean usage message. Mirrors the loki
    behavior - previously promql raised an uncaught KeyError."""
    monkeypatch.delenv("DOES_NOT_EXIST_PROMQL", raising=False)
    p = tmp_path / "c.toml"
    p.write_text(
        '[attribution]\nservice_url = "http://x"\n'
        '[eca]\ncomponent = "slurm"\n'
        '[output.console]\ncomponent = "stdout"\n'
        '[metrics.node_metrics]\ncomponent = "promql"\n'
        "[metrics.node_metrics.promql]\n"
        'endpoint = "https://mimir.example/prometheus"\n'
        'cluster = "example-cluster"\n'
        "[metrics.node_metrics.promql.auth]\n"
        'type = "token"\ntoken_env = "DOES_NOT_EXIST_PROMQL"\n'
    )
    with pytest.raises(MCAError, match="DOES_NOT_EXIST_PROMQL"):
        load_config(p)


def test_nvl_source_hints_are_loaded_without_an_inventory_file(tmp_path):
    config_path = tmp_path / "config.toml"
    config_path.write_text(
        '[workload]\nnvl_domain_log_pattern = "fabric=(?P<domain>.+)"\nnvl_domain_trust_nccl = true\n'
    )
    config = load_config(config_path)
    assert config.nvl_domain_log_pattern == "fabric=(?P<domain>.+)"
    assert config.nvl_domain_trust_nccl is True


@pytest.mark.parametrize("pattern", ["[", "fabric=(.+)"])
def test_invalid_nvl_log_hints_fail_configuration(tmp_path, pattern):
    config_path = tmp_path / "config.toml"
    config_path.write_text(f"[workload]\nnvl_domain_log_pattern = '{pattern}'\n")
    with pytest.raises(MCAError, match="nvl_domain_log_pattern"):
        load_config(config_path)


def test_topology_inventory_files_are_not_a_supported_configuration(tmp_path):
    config_path = tmp_path / "config.toml"
    inventory = tmp_path / "domains.json"
    inventory.write_text("{}")
    config_path.write_text(f'[workload]\nnvl_domain_mapping_path = "{inventory}"\n')
    with pytest.raises(MCAError, match="nvl_domain_mapping_path"):
        load_config(config_path)


def test_metric_identity_hints_use_the_existing_connector_configuration(tmp_path, mocker):
    config_path = tmp_path / "config.toml"
    config_path.write_text('''
[metrics.node_metrics]
component = "promql"
[metrics.node_metrics.promql]
endpoint = "https://metrics.example"
cluster = "example"
nvl_domain_label = "physical_fabric"
nvl_domain_device_label = "gpu_uuid"
nvl_domain_query = 'gpu_identity{{{cluster_label}="{cluster}"}}'
''')
    config = load_config(config_path)
    response = mocker.Mock()
    response.json.return_value = {"status": "success", "data": {"result": [{
        "metric": {"net_host_name": "alpha", "physical_fabric": "fabric-a", "gpu_uuid": "GPU-a"},
        "values": [[datetime(2026, 5, 1, tzinfo=timezone.utc).timestamp(), "1"]],
    }]}}
    post = mocker.patch("requests.Session.post", return_value=response)
    evidence = config.metrics_connectors[0].collect_nvl_domain_evidence({
        "nodes": ["alpha"], "start_time": datetime(2026, 5, 1, tzinfo=timezone.utc),
        "end_time": datetime(2026, 5, 1, 1, tzinfo=timezone.utc),
    })
    assert "gpu_identity{" in post.call_args.kwargs["data"]["query"]
    assert [(item.node, item.domain, item.device) for item in evidence] == [("alpha", "fabric-a", "GPU-a")]
