<!--
SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
SPDX-License-Identifier: Apache-2.0
-->

# Metrics push validation

Run from `blueprint/` with the locked development dependencies:

```bash
uv run --frozen --extra dev pytest tests/test_metrics_push.py tests/test_telemetry.py -q
```

These regressions exercise the built-in OTLP/HTTP export path, including final
export, configuration errors, bounded shutdown and scrape/push coexistence.

## Real attribution and output checks

Start a disposable Attribution Service using the
[Service operator guide](../../docs/service-operators.md), then run:

```bash
ATTRIBUTION_TEST_SERVICE_URL=http://127.0.0.1:8000 \
  uv run --frozen --extra dev pytest tests/test_metrics_push_integration.py -q
```

Do not use a production or shared Service. The tests create temporary attribution
sessions and delete them through the normal Blueprint lifecycle. Without the URL,
the integration cases skip. The repository's Docker end-to-end gate supplies its
own Service URL and includes these cases.

The tests use the real CLI, static discovery, synthetic local XID evidence, the
Attribution Service, stdout and SQLite. They compare the diagnosis and evidence
reports with export disabled, enabled and rejected, independently read back the
stored SQLite result, and check export recovery on a later run. Connection
refusal and a listening receiver that never answers must preserve the diagnosis
and complete within a bounded whole-process budget. These checks use the real
five-second shutdown limit; they do not patch it to shorten the test.

The existing `--strict` failure for missing evidence must also retain its nonzero
exit and persisted result with export enabled or rejected. This is distinct from
a failed training job, which can be successfully attributed. The final OTLP delta
must contain only the new run's requests, not the lost increments of a previously
exited process.

The OTLP receiver is an HTTP/protobuf test fixture, not an OpenTelemetry Collector
or a metrics database. Receipt does not establish backend storage or Grafana
visibility. Collector delta-to-cumulative conversion, retention, authentication,
TLS and deployment packaging need separate integration validation. SIGTERM and
SIGKILL final reporting are not promised by this export path.
