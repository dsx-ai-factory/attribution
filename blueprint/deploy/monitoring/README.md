<!--
SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
SPDX-License-Identifier: Apache-2.0
-->

# Reference Service metrics setup

Collect the Attribution Service's existing `/metrics` endpoint and query it in
Grafana. These source-checkout assets are not installed by the Blueprint Python
package and require no GPU, scheduler, Kafka or NVIDIA-internal services.

| Your environment | Recommended path |
| --- | --- |
| Existing monitoring | Service → Prometheus-compatible scraper → existing Grafana. Use a Collector only if you need its processing, routing or existing OpenTelemetry integration. |
| No monitoring stack | Optional local reference: Service → Collector → Prometheus → Grafana. |
| No Service yet | Opt into the reference stack's `demo` profile to build one. |

This slice provides configurations, a smoke check and recovery tests—not a
production monitoring platform. Operational dashboards, alerts, logs, Kubernetes
packaging and processing/evidence/output-delivery signals remain follow-ups.

## Connect your existing monitoring

Do not start the reference stack if you already have monitoring.

1. Merge [`scrape-service.yaml`](scrape-service.yaml) into your scraper settings.
   Replace `127.0.0.1:8000` with the Service address reachable **from the scraper**;
   use a distinct job name if needed. Preserve other jobs and follow your usual
   validation/reload procedure. For an existing Collector, merge the receiver and
   pipeline from [`collector.yaml`](collector.yaml) instead.
2. Reuse your Grafana datasource. If adding one, adapt
   [`grafana/datasources.yaml`](grafana/datasources.yaml) with your backend URL,
   a unique name/UID and `isDefault: false` unless changing the default intentionally.
3. Check your job and target using the queries below. Adapt labels and freshness
   thresholds to your installation and scrape interval.

```promql
up{job="attribution-service"}
nvidia_attribution_service_version_info{job="attribution-service"}
time() - timestamp(nvidia_attribution_service_version_info{job="attribution-service"})
```

VictoriaMetrics users can reuse compatible collection and Grafana infrastructure;
VictoriaMetrics-specific query and alert semantics are not validated here.

## Try the optional local reference

Prerequisites: a source checkout, Docker with Compose v2 and permission to access
its running daemon, Python 3.11+, registry access and free localhost ports below.
Demo builds also need access to the Dockerfile's system and Python dependency
repositories (or approved mirrors). Run from the repository root.

### Monitor an existing Service

Set the target as reachable from the Collector container. For a local test
Service on Docker Desktop:

```bash
export MONITORING_SERVICE_TARGET=host.docker.internal:18000
export MONITORING_GRAFANA_PORT=13001
export MONITORING_PROMETHEUS_PORT=19091
export COMPOSE_PROFILES=
docker compose -p attribution-monitoring-existing -f blueprint/deploy/monitoring/compose.yaml config --quiet
docker compose -p attribution-monitoring-existing -f blueprint/deploy/monitoring/compose.yaml up -d
python3 blueprint/deploy/monitoring/smoke.py --grafana-url http://127.0.0.1:13001
```

Only monitoring containers start; the existing Service is not built, changed or
stopped. The target is required. Clearing `COMPOSE_PROFILES` prevents inherited
settings from enabling the demo. Keep these settings for subsequent commands.

`localhost` inside Collector means the container itself. Compose includes a
host-gateway mapping, but a Linux host Service bound only to 127.0.0.1 may remain
unreachable. Use an approved private interface/network and firewall controls;
do not expose an unauthenticated Service publicly to make the example work.

### Or build a demonstration Service

This separate project builds the real Service from the checkout and its locked
Python dependencies. Do not enable `demo` for an existing Service.

```bash
export MONITORING_SERVICE_TARGET=attribution-service:8000
export MONITORING_SERVICE_PORT=18000
export MONITORING_GRAFANA_PORT=13000
export MONITORING_PROMETHEUS_PORT=19090
export COMPOSE_PROFILES=
docker compose -p attribution-monitoring-demo -f blueprint/deploy/monitoring/compose.yaml --profile demo up --build -d
python3 blueprint/deploy/monitoring/smoke.py
```

## Verify and investigate

Open <http://127.0.0.1:13000> for the demo or <http://127.0.0.1:13001> for the
existing-Service example. In Explore, select **Attribution Prometheus** and use
the version query above. No operational dashboard is provisioned yet.

The read-only smoke check verifies both scrape hops, one version for the configured
Service instance, and actual stored-sample freshness through Grafana. It uses
`MONITORING_SERVICE_TARGET` or `--target host:port` (including bracketed IPv6).
Pass `--grafana-url` when changing the Grafana port. The check is specific to this
reference topology, datasource UID and 5-second intervals—not a general test for
your existing stack. Detailed HTTP counter/histogram checks stay in integration
tests, so past HTTP errors do not prevent a recovered Service from passing.

| Signal | Interpretation |
| --- | --- |
| `up{job="attribution-collector"}` | Prometheus can scrape Collector. |
| `up{job="attribution-service"}` | Collector can scrape Service. |
| Service version | Identifies the build; does not prove attribution is progressing. |

Zero `up` means a failed scrape; missing or stale data is unknown, not healthy.
Collector preserves source timestamps and expires cached metrics after 30 seconds.
Prometheus tracks disappeared series as stale while retaining historical samples,
including old version labels. A fresh query response is not proof of fresh data.
None of these signals proves evidence completeness, result delivery or accuracy.

For failures, use `docker compose -p PROJECT -f blueprint/deploy/monitoring/compose.yaml
ps` and `logs`, choosing the project you started. Check target reachability, Service
startup, datasource provisioning and port conflicts. Smoke errors identify the
affected hop without printing backend responses or credentials; do not share raw
logs/configuration containing your own secrets.

## Security, persistence and cleanup

- Published ports bind to localhost; Collector port 8889 stays private. Reference
  Grafana allows anonymous Viewer access and Explore but no saved edits, login or
  reusable administrator password. Any local user reaching the port can read metrics.
  Do not expose this instance through a public tunnel or wildcard bind.
- Before crossing hosts, configure verified TLS and your authentication on every
  affected connection. Supply credentials through secret mounts or a secret manager,
  not committed files or URLs. Authenticated remote access is not tested here.
- Prometheus stores samples for up to 24 hours or 512 MB, whichever limit is reached
  first; this is not a total filesystem quota. Grafana stores settings in its own
  volume. Collector has no durable queue. Images use fixed tags, not immutable digests.
- Back up relevant volumes before upgrades, validate configuration and rerun smoke.
  Customers own production access controls, storage, retention and availability.

Stop only the project you started, retaining its environment settings:

```bash
docker compose -p attribution-monitoring-existing -f blueprint/deploy/monitoring/compose.yaml down
```

Alternatively, stop the separate demo, including its disposable Service:

```bash
docker compose -p attribution-monitoring-demo -f blueprint/deploy/monitoring/compose.yaml --profile demo down
```

`down` preserves named volumes and does not stop an external Service.
For disposable resets only, `down --volumes` **irreversibly deletes** that project's
monitoring history and Grafana settings.

## Tests

Offline checks and native validation with the pinned tools:

```bash
uv run --project blueprint --frozen --extra dev pytest blueprint/deploy/monitoring -q
bash blueprint/deploy/monitoring/validate.sh
```

Opt-in Docker tests build a disposable Service, exercise Service/Collector outages,
fresh recovery, stack recreation, retained history and retargeting. A synthetic
endpoint covers a recovered HTTP 500, metric conversion and a same-address version
upgrade. Tests use unique projects and automatically assigned localhost ports;
they stop their containers and retain volumes.

```bash
MONITORING_PIPELINE_TEST=1 uv run --project blueprint --frozen --extra dev pytest blueprint/deploy/monitoring/test_pipeline.py -q
```

To include the monitoring-only path against an existing **local test** Service,
also set `MONITORING_TEST_TARGET=host.docker.internal:18000`. That case starts no
second Service and never stops/reconfigures the supplied target. Do not use
production targets. Refer to [VALIDATION.md](VALIDATION.md) for evidence and limits.
