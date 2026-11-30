<!--
SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
SPDX-License-Identifier: Apache-2.0
-->

# Local validation: 2026-11-30

Base: repository commit `8ac36338bc3eaa7f005f013a77f79db0345d5b2a`.
The real Service was built from this checkout; no readiness or reporting PR
was required. Test environment: Docker Desktop on macOS, local HTTP only.

| Scenario | Result |
| --- | --- |
| Service → Collector → Prometheus → Grafana datasource | Passed using the real Service version metric, both scrape-hop `up` metrics, and the existing HTTP request counter and duration histogram. |
| Existing Service, separate monitoring project | Passed through `host.docker.internal:18000`; only Collector, Prometheus and Grafana started in the test project. |
| Existing scraper, no Collector | Passed: a disposable Prometheus instance used `scrape-service.yaml` directly against the local Service; `up=1`, the Service version and fresh stored timestamps were queryable. |
| Missing Service target | Passed: Compose rejected an unset `MONITORING_SERVICE_TARGET` before startup. |
| Automated Service outage and recovery | Passed with `integration.py --demo`, which built a disposable Service from this checkout: `up=0` failed the smoke assertion; recovery required fresh samples collected after the Service restart. The original Service was not stopped. |
| Cached source timestamp | Passed: after stopping only the disposable Service, a later downstream scrape either retired its version series or retained the exact original timestamp; it did not make cached data fresh. |
| Retargeting with retained history | Passed: the acceptance test checked the old target at a fixed historical evaluation time, rather than requiring it in a current query. Target-scoped smoke checks passed using the disposable Service's private network address. |
| HTTP metric conversion | Passed with a controlled synthetic endpoint: the request count summed across all statuses matched the histogram count and `+Inf` bucket at one evaluation time. The normal smoke check validates individual metrics without requiring equality with the 2xx-only counter. |
| Recovered HTTP 500 | Passed using the pinned stack and synthetic endpoint: one metrics request returned 500; subsequent healthy scrapes passed without resetting counters. |
| Version change at the same address | Passed using the synthetic endpoint: current queries converged to only the new version, while the old version's labels, value and stored timestamp remained available at the original historical evaluation time. |
| Collector outage | Passed: Prometheus reported Collector `up=0`; the smoke assertion failed rather than accepting retained version data. |
| Collector recovery | Passed: both scrape hops and the Service version became queryable again. |
| Monitoring stack recreation | Passed: `down` without volume deletion, then `up`; a version sample's labels, value and actual stored timestamp were preserved at the same pre-restart evaluation time, and fresh scrapes resumed. |
| Test cleanup | Passed: only the dedicated monitoring test containers stopped; volumes were retained and the existing Service was not operated by the test. |

Reproduce the acceptance cases against an existing local test Service:

```bash
python3 blueprint/deploy/monitoring/integration.py --target host.docker.internal:18000
```

To reproduce the Service-outage case as well, run the explicit disposable-Service mode:

```bash
python3 blueprint/deploy/monitoring/integration.py --demo --project attribution-monitoring-test-demo
```

Both modes passed, including Collector recovery and history after stack recreation.
The 84 offline pytest monitoring cases and the `.ci/tests/test_monitoring_reference.py`
CI hook pass (85 focused checks). The opt-in Docker regression is skipped in this
offline command and passed separately, including fixture-container cleanup. This
includes a regression where a fresh query response contains a
90-second-old sample; the smoke check now rejects it using `timestamp(...)`.
YAML contract checks cover private port bindings, required target configuration,
the optional demo profile, data volumes and datasource/pipeline wiring. Both
Compose modes and native Collector/Prometheus validation pass; the native
checks are also wired into the Blueprint CI job. The direct-scrape example is
validated by `promtool` as well. Ruff lint/format/complexity and repository
license checks pass. Tests also cover explicit demo opt-in, preserving external
Services, refusing existing test projects, inherited profile isolation, independent
HTTP metric validation, bracketed IPv6 targets and safe actionable errors that do
not print backend response details.
Review regressions also cover typed sample decoding, required target selection,
target-scoped selectors, detecting older samples with unchanged values, cached
timestamp restamping, truncated HTTP responses and both retry loops. Both README
recipes were checked with Compose: monitoring-only selects three components;
the demo explicitly selects four, with separate project names and ports.
The unchanged application Python suites passed in the earlier packaging validation
and were not rerun for these monitoring-only review fixes:

- Blueprint: 1,858 passed, 35 skipped.
- Service: 279 passed.
- Attribution Library: 7,079 passed, 6 expected failures.

The broader CI-script rerun had 102 passes and three release/cherry-pick
test failures; those three also failed in an untouched worktree at the base
commit. They are not fixed by this change. The repository-wide Docker
end-to-end, generated-client drift and frontend gates have not been rerun for
this packaging change. Local Node.js 26 and pnpm 11 do not match the frontend
gate's Node.js 22 and pnpm 10 requirements. No application, rule, API or generated
client files are changed. A merge-tree check against `origin/main` at `86be729`
found no conflicts. The offline secret scan found no secrets in the changed files.

This evidence does not validate production load, authenticated remote targets,
TLS, Linux host-gateway behavior, alert delivery, attribution results, operational
log collection, VictoriaMetrics compatibility or a customer deployment.
Monitoring images are the fixed tags
in `compose.yaml`; they are not immutable digest pins.
