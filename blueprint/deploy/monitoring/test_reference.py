# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Check metric freshness using Prometheus response semantics, and validate the shipped configuration."""

import http.client
import io
import json
import subprocess
from pathlib import Path
from unittest.mock import Mock, patch

import integration
import pytest
import smoke
import yaml

ROOT = Path(__file__).parent
TARGET = "localhost:8000"


def point(value="1", version="test-build"):
    return [smoke.Sample({"version": version, "instance": TARGET}, 1000.0, float(value))]


@pytest.mark.parametrize("sample_time", ["999", "910", "1001", "NaN"])
def test_stored_sample_time_not_evaluation_time_controls_freshness(sample_time):
    # All API result points have a fresh evaluation timestamp, including old data.
    with patch.object(smoke, "query", side_effect=[point(), point(sample_time)] * 3):
        with patch.object(smoke.time, "time", return_value=1000), patch.object(smoke, "check_http_metrics"):
            if sample_time == "999":
                smoke.check("http://localhost", target=TARGET)
            else:
                with pytest.raises(smoke.SmokeFailure, match="Collector scrape: sample stale or missing"):
                    smoke.check("http://localhost", target=TARGET)


@pytest.mark.parametrize("since", [998, 999, 1000])
def test_recovery_requires_samples_newer_than_the_restart(since):
    with patch.object(smoke, "query", side_effect=[point(), point("999")] * 3):
        with patch.object(smoke.time, "time", return_value=1000), patch.object(smoke, "check_http_metrics"):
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


@pytest.mark.parametrize(
    "arguments",
    [[], ["--demo", "--target", "localhost:8000"], ["--demo", "--service-port", "0"]],
)
def test_demo_requires_explicit_exclusive_choice_and_valid_port(arguments):
    with patch("sys.argv", ["integration.py", *arguments]), pytest.raises(SystemExit) as error:
        integration.parse_arguments()
    assert error.value.code == 2


@pytest.mark.parametrize("demo", [False, True])
def test_only_explicit_demo_can_build_or_stop_a_service(demo):
    arguments = ["--demo"] if demo else ["--target", "localhost:8000"]
    running = "collector prometheus grafana attribution-service" if demo else "collector prometheus grafana"
    compose = Mock(side_effect=["", "", running, ""])
    with (
        patch("sys.argv", ["integration.py", *arguments]),
        patch.object(integration, "compose_command", return_value=compose),
        patch.object(integration, "wait_for"),
        patch.object(integration, "check_recovery"),
        patch.object(integration, "check_service_recovery") as service_recovery,
        patch.object(integration, "check_retargeting") as retargeting,
    ):
        integration.main()
    assert service_recovery.call_count == int(demo)
    assert retargeting.call_count == int(demo)
    assert compose.call_args_list[1].args == (("up", "--build", "-d") if demo else ("up", "-d"))
    assert compose.call_args_list[-1].args == ("down",)


@pytest.mark.parametrize("demo", [False, True])
def test_compose_profile_cannot_be_enabled_by_inherited_environment(demo):
    arguments = ["--demo"] if demo else ["--target", "localhost:8000"]
    with patch("sys.argv", ["integration.py", *arguments]):
        args = integration.parse_arguments()
    with (
        patch.dict(integration.os.environ, {"COMPOSE_PROFILES": "demo"}),
        patch.object(integration.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, stdout="")) as run,
    ):
        integration.compose_command(args)("ps")
    command = run.call_args.args[0]
    assert ("--profile" in command) is demo
    assert run.call_args.kwargs["env"]["COMPOSE_PROFILES"] == ""
    assert run.call_args.kwargs["env"]["MONITORING_SERVICE_TARGET"] == (
        "attribution-service:8000" if demo else "localhost:8000"
    )


def test_integration_refuses_existing_test_containers_without_cleanup():
    compose = Mock(return_value="existing-container")
    with (
        patch("sys.argv", ["integration.py", "--demo"]),
        patch.object(integration, "compose_command", return_value=compose),
        pytest.raises(SystemExit, match="already has containers"),
    ):
        integration.main()
    compose.assert_called_once_with("ps", "--all", "--quiet")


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
    ("counter", "count", "total", "bucket", "passes"),
    [
        ("2", "2", "0.25", "2", True),
        ("11", "12", "0.25", "12", True),
        ("2", "2", "0.25", "1", True),
        ("0", "0", "0", "0", True),
        ("-1", "2", "0.25", "2", False),
        ("2", "2", "NaN", "2", False),
        ("2", "2", "-1", "2", False),
    ],
)
def test_http_metrics_are_checked_independently_not_against_successful_request_count(
    counter, count, total, bucket, passes
):
    responses = [
        point(counter),
        point("999"),
        point(count),
        point("999"),
        point(total),
        point("999"),
        point(bucket),
        point("999"),
    ]
    with (
        patch.object(smoke, "query", side_effect=responses) as query,
        patch.object(smoke.time, "time", return_value=1000),
    ):
        if passes:
            smoke.check_http_metrics("http://localhost", target=TARGET)
            assert query.call_args_list[0].args[1] == smoke.service_query(smoke.HTTP_COUNTER_QUERY, TARGET)
            assert query.call_args_list[2].args[1] == smoke.service_query(smoke.HTTP_COUNT_QUERY, TARGET)
            assert query.call_args_list[4].args[1] == smoke.service_query(smoke.HTTP_SUM_QUERY, TARGET)
            assert query.call_args_list[6].args[1] == smoke.service_query(smoke.HTTP_BUCKET_QUERY, TARGET)
            assert all(call.kwargs["at"] == 1000 for call in query.call_args_list)
        else:
            with pytest.raises(smoke.SmokeFailure):
                smoke.check_http_metrics("http://localhost", target=TARGET)


@pytest.mark.parametrize("rows", [[], point() * 2])
def test_missing_or_duplicate_http_metrics_fail(rows):
    with (
        patch.object(smoke, "query", return_value=rows),
        pytest.raises(smoke.SmokeFailure, match="HTTP metrics missing"),
    ):
        smoke.check_http_metrics("http://localhost", target=TARGET)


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
        patch.object(smoke, "query", side_effect=[point(), point("999")] * 7) as query,
        patch.object(smoke.time, "time", return_value=1000),
    ):
        smoke.check("http://localhost", target=TARGET)
    expressions = [call.args[1] for call in query.call_args_list]
    service_expressions = [expression for expression in expressions if 'job="attribution-service"' in expression]
    assert len(service_expressions) == 12
    assert all('instance="localhost:8000"' in expression for expression in service_expressions)
    assert smoke.service_query(smoke.SOURCE_QUERY, "service-b:8000") == (
        'up{instance="service-b:8000",job="attribution-service"}'
    )


@pytest.mark.parametrize("restored_timestamp", [999, 998])
def test_history_check_compares_stored_timestamp_even_when_version_results_match(restored_timestamp):
    with (
        patch.object(smoke, "query", side_effect=[point(), point()]),
        patch.object(smoke, "stored_timestamp", side_effect=[999, restored_timestamp]),
        patch.object(integration, "wait_for"),
        patch.object(integration.time, "time", return_value=1000),
    ):
        if restored_timestamp == 999:
            integration.check_recovery(Mock(), "http://localhost", target=TARGET)
        else:
            with pytest.raises(AssertionError, match="history was not preserved"):
                integration.check_recovery(Mock(), "http://localhost", target=TARGET)


@pytest.mark.parametrize("restamped", [False, True])
def test_cached_source_timestamp_must_not_advance_with_downstream_scrapes(restamped):
    with (
        patch.object(smoke, "stored_timestamp", return_value=1001),
        patch.object(smoke, "query", return_value=point("1001" if restamped else "999")),
    ):
        if restamped:
            with pytest.raises(AssertionError, match="new timestamp"):
                integration.assert_cached_timestamp(
                    "http://localhost", smoke.VERSION_QUERY, previous_scrape=1000, expected=999
                )
        else:
            integration.assert_cached_timestamp(
                "http://localhost", smoke.VERSION_QUERY, previous_scrape=1000, expected=999
            )


def test_stale_marker_may_remove_a_cached_sample_after_the_source_goes_down():
    with patch.object(smoke, "stored_timestamp", return_value=1001), patch.object(smoke, "query", return_value=[]):
        integration.assert_cached_timestamp("http://localhost", smoke.VERSION_QUERY, previous_scrape=1000, expected=999)


@pytest.mark.parametrize(
    "error", [http.client.IncompleteRead(b"private-backend-detail", 1), http.client.RemoteDisconnected()]
)
def test_http_protocol_failures_become_safe_retryable_smoke_failures(error):
    with patch.object(smoke.urllib.request, "build_opener") as opener:
        opener.return_value.open.side_effect = error
        with pytest.raises(smoke.SmokeFailure, match="datasource unavailable") as failure:
            smoke.query("http://localhost", smoke.VERSION_QUERY)
    assert "private-backend-detail" not in str(failure.value)


def test_cli_retries_safe_transport_failure_and_then_succeeds():
    with (
        patch("sys.argv", ["smoke.py", "--target", TARGET]),
        patch.object(smoke, "check", side_effect=[smoke.SmokeFailure("datasource unavailable"), None]) as check,
        patch.object(smoke.time, "sleep"),
    ):
        smoke.main()
    assert check.call_count == 2


def test_integration_retries_safe_transport_failure_and_then_succeeds():
    check = Mock(side_effect=[smoke.SmokeFailure("datasource unavailable"), None])
    with patch.object(integration.time, "sleep"):
        integration.wait_for(check)
    assert check.call_count == 2


def test_retargeting_keeps_both_histories_but_checks_only_new_instance():
    with patch("sys.argv", ["integration.py", "--demo"]):
        args = integration.parse_arguments()
    new_target = "172.20.0.2:8000"
    rows = point()
    compose, retargeted = Mock(side_effect=["", "", "172.20.0.2\n"]), Mock()
    with (
        patch.object(integration, "compose_command", return_value=retargeted) as factory,
        patch.object(integration, "wait_for"),
        patch.object(smoke, "query", return_value=rows) as query,
        patch.object(smoke, "stored_timestamp", return_value=999),
        patch.object(integration.time, "time", return_value=1000),
    ):
        integration.check_retargeting(compose, args, "http://localhost")
    assert compose.call_args_list[0].args == ("down",)
    assert compose.call_args_list[1].args == ("up", "-d", "attribution-service")
    assert compose.call_args_list[2].args[:3] == ("exec", "-T", "attribution-service")
    retargeted.assert_called_once_with("up", "-d")
    assert factory.call_args.args[0].target == new_target
    assert args.target == "attribution-service:8000"
    assert query.call_count == 2
    assert all(call.kwargs == {"at": 1000} for call in query.call_args_list)
    assert all('instance="attribution-service:8000"' in call.args[1] for call in query.call_args_list)


@pytest.mark.parametrize(
    "arguments",
    [
        ["--target", "localhost:8000", "--project", "someone-elses-project"],
        ["--target", "http://localhost:8000/metrics"],
        ["--target", "localhost:8000", "--grafana-port", "0"],
    ],
)
def test_invalid_integration_settings_fail_before_docker(arguments):
    with patch("sys.argv", ["integration.py", *arguments]), pytest.raises(SystemExit) as error:
        integration.parse_arguments()
    assert error.value.code == 2


def test_configurations_are_connected_and_keep_exposure_local():
    compose = yaml.safe_load((ROOT / "compose.yaml").read_text())
    services = compose["services"]
    assert services["attribution-service"]["profiles"] == ["demo"]
    assert set(services) == {"attribution-service", "collector", "prometheus", "grafana"}
    assert ":?" in services["collector"]["environment"]["MONITORING_SERVICE_TARGET"]
    assert "depends_on" not in services["collector"]
    assert "ports" not in services["collector"]
    for name in ("attribution-service", "prometheus", "grafana"):
        assert all(port.startswith("127.0.0.1:") for port in services[name]["ports"])
    assert "prometheus-data:/prometheus" in services["prometheus"]["volumes"]
    assert "grafana-data:/var/lib/grafana" in services["grafana"]["volumes"]
    assert services["grafana"]["environment"]["GF_AUTH_ANONYMOUS_ORG_ROLE"] == "Viewer"
    for name in ("collector", "prometheus", "grafana"):
        assert ":" in services[name]["image"] and not services[name]["image"].endswith(":latest")
    collector = yaml.safe_load((ROOT / "collector.yaml").read_text())
    scrape = collector["receivers"]["prometheus"]["config"]["scrape_configs"][0]
    assert scrape["static_configs"][0]["targets"] == ["${env:MONITORING_SERVICE_TARGET}"]
    assert collector["service"]["pipelines"]["metrics"]["exporters"] == ["prometheus"]
    assert collector["exporters"]["prometheus"]["send_timestamps"] is True
    prometheus = yaml.safe_load((ROOT / "prometheus.yaml").read_text())
    assert prometheus["scrape_configs"][0]["static_configs"][0]["targets"] == ["collector:8889"]
    assert prometheus["scrape_configs"][0]["track_timestamps_staleness"] is True
    datasource = yaml.safe_load((ROOT / "grafana/datasources.yaml").read_text())["datasources"][0]
    assert datasource["uid"] == smoke.DATASOURCE
    assert datasource["url"] == "http://prometheus:9090"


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
