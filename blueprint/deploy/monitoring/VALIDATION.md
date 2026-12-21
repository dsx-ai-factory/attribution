<!--
SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
SPDX-License-Identifier: Apache-2.0
-->

# Local validation: 2026-11-30

Environment: Docker Desktop on macOS, local HTTP, the image tags in `compose.yaml`.
Real-Service tests normally build this checkout; synthetic tests use `metrics_fixture.py`.
Refer to [README.md](README.md#tests) for commands.

| Coverage | Evidence |
| --- | --- |
| Existing Service | Monitoring-only path starts four monitoring components; supplied Service remains untouched. |
| Service and Collector outages | Failed `up` fails smoke; recovery requires samples collected after restart. An observed cached-sample restamp fails immediately, even if that sample later expires. |
| Stack recreation and retargeting | Historical labels, values and stored timestamps are checked at an already-observed source timestamp. New target checks use its own instance selector. |
| HTTP errors and conversion | Real-Service counter/histogram presence is verified. A synthetic endpoint injects one 500; healthy smoke resumes without resetting counters. Count comparisons each use one PromQL request. |
| Same-address upgrade | Only the new version remains current after cache expiry; the old sample remains historically queryable. |
| Blueprint push (2026-12-03) | Real CLI runs of `workload-0001` against a disposable Service: totals grow per run and stay separate per `service.namespace`; a run during a Collector outage keeps exit code 0 and finishes in under 15 seconds; a restart starts totals again; expired series have no current value while stored samples remain. |
| Alert rules (2026-12-16) | `promtool check config` and `promtool test rules` pass with promtool 3.2.1, the pinned Prometheus version, and 3.5.0. With native Collector 0.161.0 and Prometheus 3.2.1 builds of the pinned versions, on loopback ports and with rules evaluated every 15 seconds, the pass metrics reach Prometheus with the names and labels that the rules read, one sample per push. A real run against an unreachable Service ended `failed` with exit code 1, and BlueprintPassFailed fired at the next evaluation; a run killed after two pushes fired BlueprintPassStale 8 minutes after its last push. |
| Dashboard (2026-12-16 to 2026-12-21) | A native Grafana 12.3.0 build, the pinned version, provisions it from `grafana/dashboards.yaml` beside the Collector and Prometheus builds above, and promtool 3.2.1 parses every panel query. Through Grafana's query API, Duration of the last pass and the started, succeeded and failed counts of Executions in the last pass returned the values of the records of real runs at two installations against a Service run from this checkout; Latest pass, Open passes and Failure kinds were checked on the samples of the alert-rule runs above and, with promtool 3.2.1, on synthetic series. The discovered count was checked with promtool 3.2.1 and 3.5.0 on synthetic series, and through Grafana's query API and in a headless Chrome render on pushes from Blueprint's metrics code to the builds above: after a pass whose discovery did not complete, it showed `unknown`, also right after that pass's push and when the Collector stopped 5 seconds after it. Passes by outcome was checked on such series and pushes, across a Collector restart; the attributed and conflicted counts were only parsed. In a headless Chrome render on 2026-12-18, at 1366 and 1920 pixels wide in light and dark themes, Executions in the last pass and Failure kinds showed every column without scrolling, and Executions in the last pass listed the `unknown` rows first. On 2026-12-21, with the simplified queries and the discovered gauge at `-1` when unknown, all 11 panel queries again returned the values of the records of real runs through Grafana's query API, and discovered showed `unknown`, never the earlier count, after a run in a new process whose discovery did not complete. |
| Service logs (2026-12-04) | The demonstration Service's startup lines reach Loki 3.7.10 over OTLP/gRPC through the Collector and are read through the provisioned Grafana datasource. |
| Configurations | Both Compose modes and native Collector/Prometheus/Loki validation, including direct scraping. Earlier live direct-scrape validation also passed. |
| Offline contracts | Freshness, target scoping/IPv6, safe parsing/errors, retries, profile isolation, private bindings, persistence and pipeline wiring. |

Results (2026-12-21): 92 offline cases and the rule tests passed; `validate.sh`
and the Docker tests were not run (no Docker).
Results (2026-12-18): 93 offline cases and the rule tests passed; `validate.sh`
and the Docker tests were not run (no Docker).
Results (2026-12-16): 73 offline cases and the rule tests passed; `validate.sh`
and the Docker tests were not run (no Docker).
Results (2026-12-04): 69 offline cases and the CI hook passed; five Docker
cases passed (the existing-Service case skips without `MONITORING_TEST_TARGET`).
Results (2026-12-03): 67 offline cases and the CI hook passed; all five Docker
cases passed (the existing-Service case skips without `MONITORING_TEST_TARGET`).
Results (2026-11-30): 64 offline cases plus the CI hook passed (65 focused checks); all four
Docker cases passed. Native configuration, Ruff lint/format/complexity and license
checks passed. Registry timeouts prevented a fresh Service-image rebuild in the
final run, so local validation reused the previously built, unchanged Service
image, bypassing only rebuilds—not assertions. No fallback was added to shipped code.
Tests use unique projects and ephemeral localhost ports, removed all their
containers and retained monitoring volumes. No application, rule, API or generated
client files change.

Earlier application-suite results: Blueprint 1,858 passed/35 skipped; Service 279
passed; Library 7,079 passed/6 expected failures. Those suites were not rerun for
monitoring-only simplification. Three release/cherry-pick tests failed both here
and in an untouched base worktree (`8ac3633`). Full Docker end-to-end,
generated-client drift and frontend gates were not rerun; local Node.js/pnpm
versions differ from CI requirements.

Not validated: production load, remote authentication/TLS, Loki retention
deletion, Linux host-gateway
behavior, VictoriaMetrics-specific semantics, alert delivery, the dashboard in a browser other than the discovered count and the layout of
Executions in the last pass and Failure kinds,
Blueprint logs and records, attribution results
or a customer deployment. Service availability is not attribution progress.
