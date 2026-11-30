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
| Service → Collector → Prometheus → Grafana datasource | Passed using the real Service version metric and both scrape-hop `up` metrics. |
| Existing Service, separate monitoring project | Passed through `host.docker.internal:18000`; only Collector, Prometheus and Grafana started in the test project. |
| Collector outage | Passed: Prometheus reported Collector `up=0`; the smoke assertion failed rather than accepting retained version data. |
| Collector recovery | Passed: both scrape hops and the Service version became queryable again. |
| Monitoring stack recreation | Passed: `down` without volume deletion, then `up`; a version sample queried at the same pre-restart evaluation time was identical, and fresh scrapes resumed. |
| Test cleanup | Passed: only the dedicated monitoring test containers stopped; volumes were retained and the existing Service was not operated by the test. |

Reproduce the acceptance cases against an existing local test Service:

```bash
python3 blueprint/deploy/monitoring/integration.py --target host.docker.internal:18000
```

The 23 pytest monitoring cases and the `.ci/tests/test_monitoring_reference.py`
CI hook pass (24 focused checks). This includes a regression where a fresh query response contains a
90-second-old sample; the smoke check now rejects it using `timestamp(...)`.
YAML contract checks cover private port bindings, required target configuration,
the optional demo profile, data volumes and datasource/pipeline wiring. Both
Compose modes and native Collector/Prometheus validation pass; the native
checks are also wired into the Blueprint CI job. Ruff lint/format and repository
license checks pass.
The broader CI-script rerun had 102 passes and three release/cherry-pick
test failures; those three also failed in an untouched worktree at the base
commit. They are not fixed by this change. The full application/frontend gate
has not been run for this packaging change.

This evidence does not validate production load, authenticated remote targets,
TLS, Linux host-gateway behavior, alert delivery, attribution results, operational
log collection or a customer deployment. Monitoring images are the fixed tags
in `compose.yaml`; they are not immutable digest pins.
