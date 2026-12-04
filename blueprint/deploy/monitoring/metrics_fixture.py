# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Serve synthetic metrics only for the opt-in, disposable pipeline regression test."""

import json
from http.server import BaseHTTPRequestHandler, HTTPServer


class MetricsHandler(BaseHTTPRequestHandler):
    """Model a version upgrade and a failed scrape without changing application code."""

    version = "fixture-before"
    successes = 0
    errors = 0
    fail_next = False

    def do_GET(self) -> None:
        """Expose counters by status and a histogram covering every metrics request."""
        state = type(self)
        if self.path != "/metrics":
            self.send_response(200)
            self.end_headers()
            return
        if state.fail_next:
            state.fail_next = False
            state.errors += 1
            self.send_response(500)
            self.end_headers()
            return
        state.successes += 1
        count = state.successes + state.errors
        labels = 'handler="/metrics",method="GET"'
        body = (
            "# TYPE nvidia_attribution_service_version_info gauge\n"
            f'nvidia_attribution_service_version_info{{version="{state.version}"}} 1\n'
            "# TYPE http_requests_total counter\n"
            f'http_requests_total{{{labels},status="2xx"}} {state.successes}\n'
            f'http_requests_total{{{labels},status="5xx"}} {state.errors}\n'
            "# TYPE http_request_duration_seconds histogram\n"
            f'http_request_duration_seconds_bucket{{{labels},le="+Inf"}} {count}\n'
            f"http_request_duration_seconds_count{{{labels}}} {count}\n"
            f"http_request_duration_seconds_sum{{{labels}}} {count * 0.01}\n"
        ).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; version=0.0.4")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:
        """Accept only two fixed test controls; never expose this fixture beyond localhost."""
        state = type(self)
        if self.path == "/fail-next":
            state.fail_next = True
        elif self.path == "/upgrade":
            state.version = "fixture-after"
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.end_headers()
        self.wfile.write(json.dumps({"version": state.version}).encode())

    def log_message(self, format: str, *args: object) -> None:
        """Keep the test fixture silent."""


if __name__ == "__main__":
    HTTPServer(("0.0.0.0", 8000), MetricsHandler).serve_forever()
