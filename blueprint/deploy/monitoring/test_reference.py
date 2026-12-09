# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Check metric freshness using Prometheus response semantics, and validate the shipped configuration."""

import http.client
import io
import json
import subprocess
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
import smoke
import test_pipeline as pipeline
import yaml

ROOT = Path(__file__).parent
TARGET = "localhost:8000"


def point(value="1", version="test-build"):
    return [smoke.Sample({"version": version, "instance": TARGET}, 1000.0, float(value))]


@pytest.mark.parametrize("sample_time", ["999", "910", "1001", "NaN"])
def test_stored_sample_time_not_evaluation_time_controls_freshness(sample_time):
    # All API result points have a fresh evaluation timestamp, including old data.
    with patch.object(smoke, "query", side_effect=[point(), point(sample_time)] * 3):
        with patch.object(smoke.time, "time", return_value=1000):
            if sample_time == "999":
                smoke.check("http://localhost", target=TARGET)
            else:
                with pytest.raises(smoke.SmokeFailure, match="Collector scrape: sample stale or missing"):
                    smoke.check("http://localhost", target=TARGET)


@pytest.mark.parametrize("since", [998, 999, 1000])
def test_recovery_requires_samples_newer_than_the_restart(since):
    with patch.object(smoke, "query", side_effect=[point(), point("999")] * 3):
        with patch.object(smoke.time, "time", return_value=1000):
            if since < 999:
                smoke.check("http://localhost", target=TARGET, since=since)
            else:
                with pytest.raises(ValueError, match="after recovery"):
                    smoke.check("http://localhost", target=TARGET, since=since)


@pytest.mark.parametrize("rows", [[], point() * 2, point("0"), point(version="")])
def test_missing_duplicate_failed_or_unversioned_values_fail(rows):
    with patch.object(smoke.time, "time", return_value=1000), pytest.raises(ValueError):
        smoke.assert_current(rows, require_version=True)


@pytest.mark.parametrize(
    "payload",
    [
        {"status": "error"},
        {"status": "success", "warnings": ["partial response"]},
        {"status": "success", "data": {"resultType": "matrix", "result": []}},
        [],
    ],
)
def test_query_rejects_incomplete_responses(payload):
    with patch.object(smoke.urllib.request, "build_opener") as opener:
        opener.return_value.open.return_value = io.BytesIO(json.dumps(payload).encode())
        with pytest.raises(ValueError):
            smoke.query("http://localhost", smoke.VERSION_QUERY)


def test_queries_include_datasource_encoded_expression_and_history_time():
    payload = {
        "status": "success",
        "data": {"resultType": "vector", "result": [{"metric": {"version": "test"}, "value": [1000, "1"]}]},
    }
    with patch.object(smoke.urllib.request, "build_opener") as opener:
        opener.return_value.open.return_value = io.BytesIO(json.dumps(payload).encode())
        rows = smoke.query("http://localhost/", smoke.VERSION_QUERY, at=123.5)
        url = opener.return_value.open.call_args.args[0]
    assert "/proxy/uid/attribution-prometheus/api/v1/query?query=" in url
    assert "%7Bjob%3D%22attribution-service%22%7D" in url
    assert "time=123.5" in url
    assert rows == [smoke.Sample({"version": "test"}, 1000.0, 1.0)]


@pytest.mark.parametrize("value", ["0", "-1", "nan", "inf"])
def test_invalid_timeouts_fail_before_network(value):
    with patch("sys.argv", ["smoke.py", "--timeout", value]), pytest.raises(SystemExit) as error:
        smoke.main()
    assert error.value.code == 2


def test_docker_tests_clear_inherited_profiles_and_use_ephemeral_localhost_ports():
    with (
        patch.dict(pipeline.os.environ, {"COMPOSE_PROFILES": "demo"}),
        patch.object(pipeline.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, stdout="")) as run,
    ):
        pipeline.compose_runner("attribution-monitoring-test-unit")("ps")
    assert run.call_args.kwargs["env"]["COMPOSE_PROFILES"] == ""
    assert run.call_args.kwargs["env"]["MONITORING_GRAFANA_PORT"] == "0"
    assert run.call_args.args[0][-3:] == ["--profile", "demo", "ps"]


@pytest.mark.parametrize(
    ("service", "command"),
    [
        (False, ("up", "-d", "collector", "prometheus", "loki", "grafana")),
        (
            True,
            ("up", "-d", "--build", "collector", "prometheus", "loki", "grafana", "attribution-service"),
        ),
    ],
)
def test_existing_service_path_cannot_build_or_start_another_service(service, command):
    compose = Mock(side_effect=["", "127.0.0.1:12345"])
    with patch.object(pipeline, "wait_for"):
        pipeline.start(compose, service=service)
    assert compose.call_args_list[0].args == command


def test_observed_restamp_fails_before_retry_can_hide_it_with_cache_expiry():
    samples = Mock(side_effect=[point("1001"), []])
    with pytest.raises(pytest.fail.Exception, match="restamped"):
        pipeline.wait_for(lambda: pipeline.verify_cached_timestamp(samples(), point("999")))
    assert samples.call_count == 1


@pytest.mark.parametrize("rows", [point("999"), []], ids=["unchanged", "expired"])
def test_unchanged_or_expired_cached_samples_remain_valid(rows):
    pipeline.verify_cached_timestamp(rows, point("999"))


def test_history_uses_an_observed_sample_time_not_wall_clock():
    with (
        patch.object(pipeline, "start", return_value="http://localhost"),
        patch.object(pipeline, "wait_for"),
        patch.object(smoke, "stored_timestamp", return_value=999),
        patch.object(smoke, "query", return_value=point()) as query,
        patch.object(pipeline.time, "time", return_value=1000),
    ):
        pipeline.test_collector_recovery_and_exact_history_after_stack_recreation(Mock(), existing=False)
    assert query.call_count == 2
    assert all(call.kwargs["at"] == 999 for call in query.call_args_list)


@pytest.mark.parametrize("kind", ["count", "bucket"])
def test_conversion_rejects_extra_zero_histogram_series_before_summing(kind):
    def query(url, expression, **kwargs):
        if expression.startswith(f"http_request_duration_seconds_{kind}"):
            return [*point(), smoke.Sample({"unexpected": "extra"}, 1000.0, 0.0)]
        return point()

    with (
        patch.object(pipeline, "start", return_value="http://localhost"),
        patch.object(pipeline, "wait_for", side_effect=lambda check: check()),
        patch.object(pipeline.subprocess, "run", return_value=Mock(stdout="127.0.0.1:12345")),
        patch.object(pipeline.urllib.request, "build_opener"),
        patch.object(smoke, "check"),
        patch.object(smoke, "query", side_effect=query),
        pytest.raises(AssertionError, match=f"expected one histogram {kind} series"),
    ):
        pipeline.test_http_error_recovery_conversion_and_same_address_upgrade(Mock())


@pytest.mark.parametrize(
    ("collector", "service", "version", "reason"),
    [("0", "1", "1", "Collector scrape"), ("1", "0", "1", "Service scrape"), ("1", "1", "0", "Service version")],
)
def test_failed_metric_identifies_the_affected_hop(collector, service, version, reason):
    samples = [point(collector), point("999"), point(service), point("999"), point(version), point("999")]
    with patch.object(smoke, "query", side_effect=samples), patch.object(smoke.time, "time", return_value=1000):
        with pytest.raises(smoke.SmokeFailure, match=reason):
            smoke.check("http://localhost", target=TARGET)


@pytest.mark.parametrize("response", [OSError("private-backend-detail"), ValueError("private-backend-detail")])
def test_datasource_errors_do_not_include_backend_details(response):
    with patch.object(smoke.urllib.request, "build_opener") as opener:
        opener.return_value.open.side_effect = response
        with pytest.raises(smoke.SmokeFailure) as error:
            smoke.query("http://localhost", smoke.VERSION_QUERY)
    assert "private-backend-detail" not in str(error.value)
    assert "datasource" in str(error.value)


@pytest.mark.parametrize(
    "error", [smoke.SmokeFailure("Service scrape: sample stale"), ValueError("private-backend-detail")]
)
def test_cli_prints_safe_reason_without_backend_details(error, capsys):
    with (
        patch("sys.argv", ["smoke.py", "--target", TARGET, "--timeout", "1"]),
        patch.object(smoke, "check", side_effect=error),
        patch.object(smoke.time, "monotonic", side_effect=[0, 2]),
        pytest.raises(SystemExit) as exit_error,
    ):
        smoke.main()
    assert exit_error.value.code == 1
    message = capsys.readouterr().err
    assert "private-backend-detail" not in message
    assert (
        "Service scrape: sample stale" if isinstance(error, smoke.SmokeFailure) else "malformed or unavailable"
    ) in message


@pytest.mark.parametrize(
    "row",
    [
        None,
        {},
        {"metric": [], "value": [1000, "1"]},
        {"metric": {"bad": 1}, "value": [1000, "1"]},
        {"metric": {}, "value": []},
        {"metric": {}, "value": [1000, "invalid-metric-sample"]},
        {"metric": {}, "value": ["NaN", "1"]},
    ],
)
def test_malformed_samples_are_rejected_without_printing_contents(row):
    with pytest.raises(smoke.SmokeFailure) as error:
        smoke.parse_sample(row)
    assert "invalid-metric-sample" not in str(error.value)


@pytest.mark.parametrize(
    "target",
    [
        None,
        "",
        "http://localhost:8000",
        "localhost:0",
        "localhost:65536",
        "[::1]:0",
        "[::1]:65536",
        "::1:8000",
        "[gg::1]:8000",
        "[:::]:8000",
        "localhost:8000/path",
        "user@localhost:8000",
        "[::1]:8000?query",
    ],
)
def test_service_target_must_be_explicit_valid_host_and_port(target):
    with pytest.raises(smoke.SmokeFailure):
        smoke.validate_target(target)


@pytest.mark.parametrize("target", ["localhost:8000", "127.0.0.1:8000", "[::1]:8000", "[2001:db8::1]:65535"])
def test_hostname_ipv4_and_bracketed_ipv6_targets_keep_the_exact_instance_label(target):
    assert smoke.validate_target(target) == target
    assert smoke.service_query(smoke.SOURCE_QUERY, target) == f'up{{instance="{target}",job="attribution-service"}}'


def test_every_service_query_is_scoped_to_current_target_not_retained_instances():
    with (
        patch.object(smoke, "query", side_effect=[point(), point("999")] * 3) as query,
        patch.object(smoke.time, "time", return_value=1000),
    ):
        smoke.check("http://localhost", target=TARGET)
    expressions = [call.args[1] for call in query.call_args_list]
    service_expressions = [expression for expression in expressions if 'job="attribution-service"' in expression]
    assert len(service_expressions) == 4
    assert all('instance="localhost:8000"' in expression for expression in service_expressions)
    assert smoke.service_query(smoke.SOURCE_QUERY, "service-b:8000") == (
        'up{instance="service-b:8000",job="attribution-service"}'
    )


@pytest.mark.parametrize(
    "error", [http.client.IncompleteRead(b"private-backend-detail", 1), http.client.RemoteDisconnected()]
)
def test_http_protocol_failures_become_safe_retryable_smoke_failures(error):
    with patch.object(smoke.urllib.request, "build_opener") as opener:
        opener.return_value.open.side_effect = error
        with pytest.raises(smoke.SmokeFailure, match="datasource unavailable") as failure:
            smoke.query("http://localhost", smoke.VERSION_QUERY)
    assert "private-backend-detail" not in str(failure.value)


def test_cli_retries_safe_transport_failure_and_then_succeeds(capsys):
    with (
        patch("sys.argv", ["smoke.py", "--target", TARGET]),
        patch.object(smoke, "check", side_effect=[smoke.SmokeFailure("datasource unavailable"), None]) as check,
        patch.object(smoke, "query", return_value=point("0")),
        patch.object(smoke.time, "sleep"),
    ):
        smoke.main()
    assert check.call_count == 2
    assert "Service readiness: not ready." in capsys.readouterr().out


@pytest.mark.parametrize(
    ("rows", "state"),
    [
        (point("1"), "ready"),
        (point("0"), "not ready"),
        ([], "unknown"),
        (smoke.SmokeFailure("datasource unavailable"), "unknown (datasource unavailable)"),
        (ValueError("private-backend-detail"), "unknown (malformed or unavailable monitoring data)"),
    ],
    ids=["ready", "not-ready", "no-readiness-gauge", "safe-query-failure", "unsafe-query-failure"],
)
def test_readiness_is_reported_and_a_missing_gauge_is_unknown(rows, state):
    with patch.object(smoke, "query", side_effect=[rows]) as query:
        assert smoke.readiness("http://localhost", target=TARGET) == state
    assert query.call_args.args[1] == smoke.service_query(smoke.READY_QUERY, TARGET)


def test_configurations_are_connected_and_keep_exposure_local():
    compose = yaml.safe_load((ROOT / "compose.yaml").read_text())
    services = compose["services"]
    assert services["attribution-service"]["profiles"] == ["demo"]
    assert set(services) == {"attribution-service", "collector", "prometheus", "loki", "grafana"}
    assert ":?" in services["collector"]["environment"]["MONITORING_SERVICE_TARGET"]
    assert "depends_on" not in services["collector"]
    # Only the OTLP receiver is published; the exporter port 8889 stays private to Prometheus.
    assert services["collector"]["ports"] == [
        "127.0.0.1:${MONITORING_OTLP_PORT:-14318}:4318",
        "127.0.0.1:${MONITORING_OTLP_GRPC_PORT:-14317}:4317",
    ]
    for name in ("attribution-service", "collector", "prometheus", "grafana"):
        assert all(port.startswith("127.0.0.1:") for port in services[name]["ports"])
    assert "ports" not in services["loki"]
    assert "prometheus-data:/prometheus" in services["prometheus"]["volumes"]
    assert "grafana-data:/var/lib/grafana" in services["grafana"]["volumes"]
    assert "loki-data:/loki" in services["loki"]["volumes"]
    assert services["grafana"]["environment"]["GF_AUTH_ANONYMOUS_ORG_ROLE"] == "Viewer"
    for name in ("collector", "prometheus", "loki", "grafana"):
        assert ":" in services[name]["image"] and not services[name]["image"].endswith(":latest")
    collector = yaml.safe_load((ROOT / "collector.yaml").read_text())
    scrape = collector["receivers"]["prometheus"]["config"]["scrape_configs"][0]
    assert scrape["static_configs"][0]["targets"] == ["${env:MONITORING_SERVICE_TARGET}"]
    assert collector["service"]["pipelines"]["metrics"] == {
        "receivers": ["prometheus"],
        "processors": ["memory_limiter", "batch"],
        "exporters": ["prometheus"],
    }
    assert collector["exporters"]["prometheus"]["send_timestamps"] is True
    prometheus = yaml.safe_load((ROOT / "prometheus.yaml").read_text())
    assert prometheus["scrape_configs"][0]["static_configs"][0]["targets"] == ["collector:8889"]
    assert prometheus["scrape_configs"][0]["track_timestamps_staleness"] is True
    datasource = yaml.safe_load((ROOT / "grafana/datasources.yaml").read_text())["datasources"][0]
    assert datasource["uid"] == smoke.DATASOURCE
    assert datasource["url"] == "http://prometheus:9090"


def test_blueprint_pushes_are_converted_to_bounded_cumulative_totals_in_their_own_pipeline():
    collector = yaml.safe_load((ROOT / "collector.yaml").read_text())
    assert collector["receivers"]["otlp"]["protocols"]["http"] == {"endpoint": "0.0.0.0:4318"}
    assert collector["service"]["pipelines"]["metrics/blueprint"] == {
        "receivers": ["otlp"],
        "processors": ["memory_limiter", "delta_to_cumulative", "batch"],
        "exporters": ["prometheus"],
    }
    assert collector["processors"]["delta_to_cumulative"] == {"max_stale": "25h", "max_streams": 10_000}


def test_service_logs_go_to_loki_in_their_own_pipeline_with_bounded_retention_and_no_usage_reports():
    compose = yaml.safe_load((ROOT / "compose.yaml").read_text())["services"]
    assert compose["attribution-service"]["environment"]["OTEL_EXPORTER_OTLP_ENDPOINT"] == "http://collector:4317"
    collector = yaml.safe_load((ROOT / "collector.yaml").read_text())
    assert collector["receivers"]["otlp"]["protocols"]["grpc"] == {"endpoint": "0.0.0.0:4317"}
    assert collector["exporters"]["otlp_http/loki"] == {"endpoint": "http://loki:3100/otlp"}
    assert collector["service"]["pipelines"]["logs"] == {
        "receivers": ["otlp"],
        "processors": ["memory_limiter", "batch"],
        "exporters": ["otlp_http/loki"],
    }
    loki = yaml.safe_load((ROOT / "loki.yaml").read_text())
    assert loki["auth_enabled"] is False
    assert loki["limits_config"]["retention_period"] == "24h"
    assert loki["compactor"]["retention_enabled"] is True
    assert loki["analytics"]["reporting_enabled"] is False
    datasources = yaml.safe_load((ROOT / "grafana/datasources.yaml").read_text())["datasources"]
    assert [(source["uid"], source["url"], source["isDefault"]) for source in datasources] == [
        (smoke.DATASOURCE, "http://prometheus:9090", True),
        ("attribution-loki", "http://loki:3100", False),
    ]


def test_tls_overlays_require_tls_and_a_token_on_both_otlp_receivers_and_ship_no_secret():
    overlay = yaml.safe_load((ROOT / "collector-tls.yaml").read_text())
    receiver = {
        "tls": {"cert_file": "/etc/otelcol/tls/server.crt", "key_file": "/etc/otelcol/tls/server.key"},
        "auth": {"authenticator": "bearertokenauth"},
    }
    assert overlay == {
        "extensions": {"bearertokenauth": {"token": "${env:MONITORING_OTLP_TOKEN}"}},
        "receivers": {"otlp": {"protocols": {"grpc": receiver, "http": receiver}}},
        "service": {"extensions": ["bearertokenauth"]},
    }
    services = yaml.safe_load((ROOT / "compose.tls.yaml").read_text())["services"]
    collector = services["collector"]
    assert collector["command"] == ["--config=/etc/otelcol/config.yaml", "--config=/etc/otelcol/tls.yaml"]
    # The base file's localhost-only ports apply unchanged.
    assert "ports" not in collector
    environment = services["attribution-service"]["environment"]
    assert environment["OTEL_EXPORTER_OTLP_ENDPOINT"] == "https://collector:4317"
    assert environment["OTEL_EXPORTER_OTLP_CERTIFICATE"] == "/etc/attribution/tls/ca.crt"
    # The token comes from the caller's environment and is required; no file holds a value.
    required_token = "${MONITORING_OTLP_TOKEN:?Set the bearer token that OTLP clients send}"
    assert collector["environment"]["MONITORING_OTLP_TOKEN"] == required_token
    assert environment["OTEL_EXPORTER_OTLP_TOKEN"] == required_token


def test_existing_scraper_example_needs_no_collector_or_reference_stack():
    config = yaml.safe_load((ROOT / "scrape-service.yaml").read_text())
    assert config == {
        "scrape_configs": [
            {
                "job_name": "attribution-service",
                "scrape_interval": "15s",
                "scrape_timeout": "5s",
                "metrics_path": "/metrics",
                "static_configs": [{"targets": ["127.0.0.1:8000"]}],
            }
        ]
    }
