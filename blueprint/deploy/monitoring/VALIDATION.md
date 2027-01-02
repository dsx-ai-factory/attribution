<!--
SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
SPDX-License-Identifier: Apache-2.0
-->

# Validation of the reference monitoring setup

This file has three parts: what ran on a Slurm cluster, what ran on a
workstation, and what is not validated or not shown. Refer to
[README.md](README.md#tests) for the test commands.

## Cluster results

End-to-end runs on one node of a Slurm cluster. Each run started the real
Service built from this checkout and the native Collector, Prometheus and
Grafana builds of the pinned versions on loopback ports, then ran the Blueprint
CLI against the cluster's real `sacct`. It compared every pass metric, alert and
dashboard query with the run's own `pass_started` and `pass_finished` records.

| Run | Result |
| --- | --- |
| 2026-12-18 | 21 of 21 scenarios passed, with the dashboard's first queries. |
| 2026-12-21 | 21 of 21 scenarios passed, with the simplified queries and the discovered count at `-1` when unknown. |
| 2026-12-21 | 21 of 21 scenarios passed with the four panels, Latest pass by status, reason and stage, and Prometheus's out-of-order window for late pushes. |

Of each run's 21 scenarios, 18 checked Blueprint passes, the alert rules and this
dashboard. The other 3 checked Attribution Service monitoring that is not part
of this reference setup.

The scenarios were: a short pass that succeeds; the Service unreachable; `sacct`
missing or exiting 1; no work in the window; Ctrl-C during a pass; SIGKILL after
the first push; reporting off; a failed pass followed by one that succeeds, and
the reverse; two passes of one configuration in one process; an output that
accepts no result; a reporting log that cannot be written; and a completed pass
followed by one whose discovery does not complete, in a new process. In each:

- Exit code, status, reason, stage and counts matched the pass records.
- BlueprintPassFailed fired for every configuration whose latest pass failed and
  resolved after a later pass succeeded; BlueprintPassStale fired for the killed
  pass.
- Every dashboard query, for all configurations and for each one alone, returned
  the values of the records. After an incomplete discovery, discovered showed
  `unknown`, never the earlier count.

## Local testing

Docker Desktop on macOS, local HTTP, the image tags in `compose.yaml`.
Real-Service tests normally build this checkout; synthetic tests use
`metrics_fixture.py`.

| Coverage | Evidence |
| --- | --- |
| Existing Service | Monitoring-only path starts four monitoring components; supplied Service remains untouched. |
| Service and Collector outages | Failed `up` fails smoke; recovery requires samples collected after restart. An observed cached-sample restamp fails immediately, even if that sample later expires. |
| Stack recreation and retargeting | Historical labels, values and stored timestamps are checked at an already-observed source timestamp. New target checks use its own instance selector. |
| HTTP errors and conversion | Real-Service counter/histogram presence is verified. A synthetic endpoint injects one 500; healthy smoke resumes without resetting counters. Count comparisons each use one PromQL request. |
| Same-address upgrade | Only the new version remains current after cache expiry; the old sample remains historically queryable. |
| Blueprint push (2026-12-03) | Real CLI runs of `workload-0001` against a disposable Service: totals grow per run and stay separate per `service.namespace`; a run during a Collector outage keeps exit code 0 and finishes in under 15 seconds; a restart starts totals again; expired series have no current value while stored samples remain. |
| Alert rules (2026-12-16) | `promtool check config` and `promtool test rules` pass with promtool 3.2.1, the pinned Prometheus version, and 3.5.0. With native Collector 0.161.0 and Prometheus 3.2.1 builds, rules evaluated every 15 seconds, a run against an unreachable Service fired BlueprintPassFailed at the next evaluation, and a run killed after two pushes fired BlueprintPassStale 8 minutes after its last push. |
| Dashboard (2026-12-16 to 2026-12-21) | A native Grafana 12.3.0 build, the pinned version, provisions it from `grafana/dashboards.yaml`. promtool 3.2.1 parses every panel query, and promtool tests check Latest pass and the discovered count of Executions in the last pass on synthetic series. In a headless Chrome render at 1366 and 1920 pixels wide, in light and dark themes, the wide tables showed every column without scrolling. |
| Service logs (2026-12-04) | The demonstration Service's startup lines reach Loki 3.7.10 over OTLP/gRPC through the Collector and are read through the provisioned Grafana datasource. |
| Configurations | Both Compose modes and native Collector/Prometheus/Loki validation, including direct scraping. |
| Offline contracts | Freshness, target scoping/IPv6, safe parsing/errors, retries, profile isolation, private bindings, persistence and pipeline wiring. |

Latest run (2026-12-21): the offline cases and the promtool tests passed; CI
runs the same tests with promtool. `validate.sh` and the Docker tests were not
run (no Docker). The last Docker run (2026-12-04) passed five cases; the
existing-Service case skips without `MONITORING_TEST_TARGET`.

## Outstanding limitations

Not validated: production load, remote authentication and TLS, Loki retention
deletion, Linux host-gateway behavior, VictoriaMetrics-specific semantics,
alert delivery, a browser other than headless Chrome, Blueprint logs and
records, attribution results, and a customer deployment. Service availability is not attribution progress.

What the dashboard does not show:

- **Failures before the last pass.** Each panel shows the last pass of each
  configuration. Earlier passes are in the `pass_finished` records and in
  `attribution_passes_total`.
- **A count of passes by outcome.** `increase()` over `attribution_passes_total`
  leaves out the first pass of each new status, reason and stage, and a
  Collector restart starts the totals again, so such a count is not exact. The
  `pass_finished` records are.
- **A run killed before its first push.** It sends no metric. Its scheduler or
  process supervisor reports it.
- **The stage a running pass is in.** Open passes shows that a pass started and
  has not ended, not its progress.
