# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Test the smoke check's success and failure conditions without running containers."""

import io
import json
import time
import unittest
from unittest.mock import patch

import integration
import smoke


def sample(value="1", age=0, version="test-build"):
    return [{"metric": {"version": version}, "value": [time.time() - age, value]}]


class SmokeTests(unittest.TestCase):
    """Keep stale, missing and failed scrapes from passing the smoke check."""

    def test_current_service_version_passes(self):
        smoke.assert_current(sample(), require_version=True)

    def test_missing_duplicate_stale_failed_and_unversioned_samples_fail(self):
        for rows in ([], sample() * 2, sample(age=60), sample(value="0"), sample(version="")):
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                smoke.assert_current(rows, require_version=True)

    def test_both_scrape_hops_and_service_version_are_checked(self):
        with patch.object(smoke, "query", return_value=sample()) as query:
            smoke.check("http://127.0.0.1:13000")
        self.assertEqual(
            [call.args[1] for call in query.call_args_list],
            [smoke.COLLECTOR_QUERY, smoke.SOURCE_QUERY, smoke.VERSION_QUERY],
        )

    def test_a_failed_scrape_fails_even_when_a_version_metric_exists(self):
        with patch.object(smoke, "query", side_effect=[sample(), sample(value="0"), sample()]):
            with self.assertRaises(ValueError):
                smoke.check("http://127.0.0.1:13000")

    def test_query_uses_the_provisioned_datasource_and_encodes_promql(self):
        payload = {"status": "success", "data": {"resultType": "vector", "result": sample()}}
        with patch.object(smoke.urllib.request, "build_opener") as build_opener:
            build_opener.return_value.open.return_value = io.BytesIO(json.dumps(payload).encode())
            self.assertEqual(len(smoke.query("http://127.0.0.1:13000/", smoke.VERSION_QUERY)), 1)
            call = build_opener.return_value.open.call_args
        self.assertIn("/proxy/uid/attribution-prometheus/api/v1/query?query=", call.args[0])
        self.assertIn("%7Bjob%3D%22attribution-service%22%7D", call.args[0])
        self.assertEqual(call.kwargs["timeout"], 3)

    def test_query_rejects_warnings_errors_and_wrong_result_types(self):
        payloads = [
            {"status": "error"},
            {"status": "success", "warnings": ["partial response"]},
            {"status": "success", "data": {"resultType": "matrix", "result": []}},
        ]
        for payload in payloads:
            with self.subTest(payload=payload), patch.object(smoke.urllib.request, "build_opener") as opener:
                opener.return_value.open.return_value = io.BytesIO(json.dumps(payload).encode())
                with self.assertRaises(ValueError):
                    smoke.query("http://127.0.0.1:13000", smoke.VERSION_QUERY)

    def test_history_query_uses_the_original_evaluation_time(self):
        payload = {"status": "success", "data": {"resultType": "vector", "result": sample()}}
        with patch.object(smoke.urllib.request, "build_opener") as opener:
            opener.return_value.open.return_value = io.BytesIO(json.dumps(payload).encode())
            smoke.query("http://127.0.0.1:13000", smoke.VERSION_QUERY, at=123.5)
            self.assertIn("time=123.5", opener.return_value.open.call_args.args[0])

    def test_integration_rejects_unsafe_project_and_target_before_docker(self):
        settings = [
            ["--target", "localhost:8000", "--project", "someone-elses-project"],
            ["--target", "http://localhost:8000/metrics"],
            ["--target", "localhost:8000", "--grafana-port", "0"],
        ]
        for arguments in settings:
            with self.subTest(arguments=arguments), patch("sys.argv", ["integration.py", *arguments]):
                with patch("sys.stderr", new_callable=io.StringIO), self.assertRaises(SystemExit) as error:
                    integration.main()
                self.assertEqual(error.exception.code, 2)

    def test_invalid_timeouts_are_rejected_before_any_network_call(self):
        for value in ("0", "-1", "nan", "inf"):
            with self.subTest(value=value), patch("sys.argv", ["smoke.py", "--timeout", value]):
                with patch("sys.stderr", new_callable=io.StringIO), self.assertRaises(SystemExit) as error:
                    smoke.main()
                self.assertEqual(error.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
