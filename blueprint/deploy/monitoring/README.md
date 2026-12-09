<!--
SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
SPDX-License-Identifier: Apache-2.0
-->

# Reference metrics setup

Collect the Attribution Service's existing `/metrics` endpoint and logs, and the
metrics that Blueprint pushes over OTLP, and query them in Grafana. These
source-checkout assets are not installed by the Blueprint Python package and
require no GPU, scheduler, Kafka or NVIDIA-internal services.

| Your environment | Recommended path |
| --- | --- |
| Existing monitoring | Service → Prometheus-compatible scraper → existing Grafana. Use a Collector only if you need its processing, routing or existing OpenTelemetry integration. |
| No monitoring stack | Optional local reference: Service → Collector → Prometheus → Grafana. |
| No Service yet | Opt into the reference stack's `demo` profile to build one. |

This slice provides configurations, a smoke check and recovery tests—not a
production monitoring platform. Operational dashboards, alerts, Blueprint logs and
records, Kubernetes packaging and processing/evidence/output-delivery signals remain
follow-ups.
Blueprint currently reports connector requests, errors and durations; these show
activity, not whether attribution is progressing.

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
nvidia_attribution_service_ready{job="attribution-service"}
time() - timestamp(nvidia_attribution_service_version_info{job="attribution-service"})
```

VictoriaMetrics users can reuse compatible collection and Grafana infrastructure;
VictoriaMetrics-specific query and alert semantics are not validated here.

## Try the optional local reference

Prerequisites: a source checkout, Docker with Compose v2 and permission to access
its running daemon, Python 3.11+, `uv` (for the Blueprint example), registry access
and free localhost ports below.
Demo builds also need access to the Dockerfile's system and Python dependency
repositories (or approved mirrors). Run from the repository root.

### Monitor an existing Service

Set the target as reachable from the Collector container. For a local test
Service on Docker Desktop:

```bash
export MONITORING_SERVICE_TARGET=host.docker.internal:18000
export MONITORING_GRAFANA_PORT=13001
export MONITORING_PROMETHEUS_PORT=19091
export MONITORING_OTLP_PORT=14319
export MONITORING_OTLP_GRPC_PORT=14327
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
export MONITORING_OTLP_PORT=14318
export MONITORING_OTLP_GRPC_PORT=14317
export COMPOSE_PROFILES=
docker compose -p attribution-monitoring-demo -f blueprint/deploy/monitoring/compose.yaml --profile demo up --build -d
python3 blueprint/deploy/monitoring/smoke.py
```

## Collect Blueprint metrics

A Blueprint command exits when its run ends, usually before any scrape, so it
pushes its metrics over OTLP/HTTP instead. Refer to
[Push to an OTLP Receiver](../../docs/CONFIGURATION.md#push-to-an-otlp-receiver)
for the push settings, what can be lost, and why runs with the same resource
attributes must not overlap.

Blueprint pushes counters and histograms as deltas. Prometheus needs cumulative
values, so the Collector's `delta_to_cumulative` processor adds each run to a
running total per series. With an existing Collector, merge the `otlp` receiver,
the `delta_to_cumulative` processor and the `metrics/blueprint` pipeline from
[`collector.yaml`](collector.yaml), and use your own exporter. The processor is
only in the `otelcol-contrib` distribution; older versions name it
`deltatocumulative`. Send each installation to one Collector instance, because
totals split across load-balanced replicas. If Prometheus scrapes the Collector,
set `honor_labels: true` so it keeps the `job` label that separates installations.

With the demonstration stack running, push one real run of a sample workload
(for the existing-Service example, use port 14319 and your Service URL). Each
installation sets its own `service.namespace`, which becomes the `job` label:

```bash
export ATTRIBUTION_METRICS_OTLP_ENDPOINT=http://127.0.0.1:14318
export OTEL_RESOURCE_ATTRIBUTES=service.namespace=reference-demo
uv run --project blueprint --frozen --extra metrics nvidia-attribution-blueprint \
  --config blueprint/examples/static/configs/workload-0001.toml \
  --connector attribution service_url http://127.0.0.1:18000 \
  --connector output db sqlite path "$(mktemp -d)/attributions.db"
```

Run it again and query the total in Explore; it grows with each run. A series
has no current value about 30 seconds after a push, so query a window:

```promql
sum by (operation) (last_over_time(attribution_connector_requests_total{job="reference-demo/attribution-blueprint"}[1h]))
```

Limits of the conversion:

- The processor is
  [alpha](https://github.com/open-telemetry/opentelemetry-collector-contrib/blob/v0.161.0/processor/deltatocumulativeprocessor/README.md)
  in the pinned Collector and keeps totals only in memory. A Collector restart
  starts every total again; Prometheus treats that as a counter reset.
- A series with no push for `max_stale` (25 hours here) is forgotten, and its
  next run starts from zero. Set it longer than your longest gap between runs.
  `max_streams` (10,000) bounds memory; points of further series are dropped.
- Samples arrive only when runs push, so they are sparse. `rate()` and
  `increase()` extrapolate between them; compare totals, or use windows that
  span several runs.
- The Collector stops showing a series 30 seconds after its last push; unlike
  `max_stale`, this does not reset its total. Prometheus keeps the stored
  samples, so a run's totals remain queryable at their own timestamps without
  looking freshly reported.

## Collect Service logs

The Service always logs to stdout. With `OTEL_EXPORTER_OTLP_ENDPOINT` set, it
also sends its logs over OTLP/gRPC; refer to the
[Service operator guide](../../../docs/service-operators.md) for its settings.
The Collector forwards them to Loki's native OTLP endpoint, and Grafana reads
them through the **Attribution Loki** datasource.

The demonstration Service sends its logs to the Collector already. For an
existing Service, set `OTEL_EXPORTER_OTLP_ENDPOINT` to the example's gRPC port as
reachable from the Service, such as `http://127.0.0.1:14327` on the same host or
`http://host.docker.internal:14327` from a container on Docker Desktop, and restart it. With an existing Collector, merge the `grpc`
endpoint of the `otlp` receiver, the `otlp_http/loki` exporter and the `logs`
pipeline from [`collector.yaml`](collector.yaml), and point the exporter at your
Loki; any backend that accepts OTLP logs works the same way. Loki is the
validated example, not a requirement.

In Explore, select **Attribution Loki** and query:

```logql
{service_name="attribution-service"}
```

Loki indexes the resource attributes `service_name` and `service_instance_id`,
which changes with each Service start; other attributes are structured
metadata. A Service that loses its Collector keeps running and serving; log
records it could not send are lost.

## Require TLS and a token on the OTLP ports

By default the OTLP ports take plain-text pushes from anyone who can reach
them. [`compose.tls.yaml`](compose.tls.yaml) loads
[`collector-tls.yaml`](collector-tls.yaml) after `collector.yaml`, so both OTLP
receivers require TLS and a bearer token; everything else, including the
Service scrape, stays as it is. Use this before a push crosses hosts.

To try it with the demonstration Service, make throwaway certificates and a
random token, then add the overlay to the commands above:

```bash
export MONITORING_TLS_DIR="$(mktemp -d)"
bash blueprint/deploy/monitoring/tls-certs.sh "$MONITORING_TLS_DIR"
export MONITORING_OTLP_TOKEN="$(openssl rand -hex 32)"
docker compose -p attribution-monitoring-demo -f blueprint/deploy/monitoring/compose.yaml \
  -f blueprint/deploy/monitoring/compose.tls.yaml --profile demo up --build -d
```

The demonstration Service then sends its logs to `https://collector:4317`,
trusts `ca.crt` and sends the token. Point Blueprint at the HTTPS port with the
standard OpenTelemetry settings; the SDK URL-decodes header values, so the space
after `Bearer` is `%20`:

```bash
export ATTRIBUTION_METRICS_OTLP_ENDPOINT=https://127.0.0.1:14318
export OTEL_EXPORTER_OTLP_CERTIFICATE="$MONITORING_TLS_DIR/ca.crt"
export OTEL_EXPORTER_OTLP_HEADERS="Authorization=Bearer%20$MONITORING_OTLP_TOKEN"
```

For an existing Service, set `OTEL_EXPORTER_OTLP_ENDPOINT` to an `https://` URL,
`OTEL_EXPORTER_OTLP_CERTIFICATE` to the CA file and `OTEL_EXPORTER_OTLP_TOKEN`
to the token. The Collector rejects a push without the right token, over plain
HTTP, or from a client that does not trust the CA; that data is lost.

Limits:

- `tls-certs.sh` makes a CA and a server certificate for `collector`,
  `localhost` and `127.0.0.1` that expire after 30 days, and deletes the CA key.
  For real use, issue the server certificate from your own PKI for the name
  that clients connect to. The Collector runs as UID 10001 and must be able to
  read the key file.
- The token is one shared secret in the environment of the Collector and each
  client. Inject it from your secret manager, rotate it by restarting them with
  a new one, and never put it in a URL or a committed file.
- TLS here authenticates the Collector to clients, not clients to the Collector.
  For client certificates (mTLS), add `client_ca_file` to the receivers' `tls`
  settings.
- The Collector's exporters to Prometheus and Loki stay plain HTTP on the
  private Compose network.

## Verify and investigate

Open <http://127.0.0.1:13000> for the demo or <http://127.0.0.1:13001> for the
existing-Service example. In Explore, select **Attribution Prometheus** and use
the version query above. No operational dashboard is provisioned yet.

The read-only smoke check verifies both scrape hops, one version for the configured
Service instance, and actual stored-sample freshness through Grafana. It also
prints the Service's readiness, but does not fail on it: it checks the monitoring
path, not the Service. It uses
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
| `nvidia_attribution_service_ready{job="attribution-service"}` | `1` while the Service's `/readyz` would answer `200`, otherwise `0`. No series means a Service without readiness metrics or a failed scrape: unknown, not ready. |
| `{service_name="attribution-service"}` in Loki | Service log lines. No lines can mean a quiet Service or a failed export. |
| `attribution_connector_requests_total{job="NAMESPACE/attribution-blueprint"}` | Totals of pushed Blueprint runs. No sample in a window means no run pushed or its push was lost, not a healthy idle state. |
| `attribution_metrics_push_failures_total{job="NAMESPACE/attribution-blueprint"}` | Blueprint pushes that failed, carried by a later push that succeeds. The series appears only after a failure; Blueprint runs are short and the Collector drops the series 30 seconds after a push, so check stored samples with `present_over_time(attribution_metrics_push_failures_total[1d])`, not the current value or a graph. A run's last failed push is never counted; Blueprint logs a warning starting `the last metrics push` instead. |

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

- Published ports bind to localhost; Collector port 8889 and Loki stay private.
  The OTLP ports accept unauthenticated pushes, so any local process can add to
  the Blueprint totals, imitate other series or add log lines. Service logs can
  include job, node and file details. Reference
  Grafana allows anonymous Viewer access and Explore but no saved edits, login or
  reusable administrator password. Any local user reaching the port can read metrics and logs.
  Do not expose this instance through a public tunnel or wildcard bind.
- Before crossing hosts, configure verified TLS and your authentication on every
  affected connection. Supply credentials through secret mounts or a secret manager,
  not committed files or URLs. For the OTLP ports, refer to
  [Require TLS and a token on the OTLP ports](#require-tls-and-a-token-on-the-otlp-ports).
- Prometheus stores samples for up to 24 hours or 512 MB, whichever limit is reached
  first; this is not a total filesystem quota. Loki keeps logs for 24 hours, with
  no size limit, in its own volume. Grafana stores settings in its own volume.
  Collector has no durable queue. Images use fixed tags, not immutable digests.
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
monitoring history, logs and Grafana settings.

## Tests

Offline checks and native validation with the pinned tools:

```bash
uv run --project blueprint --frozen --extra dev pytest blueprint/deploy/monitoring -q
bash blueprint/deploy/monitoring/validate.sh
```

Opt-in Docker tests build a disposable Service, exercise Service/Collector outages,
fresh recovery, stack recreation, retained history and retargeting. One checks that
the Service's logs reach Loki. Another runs
the real Blueprint command and checks per-installation totals across runs, a run
during a Collector outage, the reset after a restart, and series expiry. A synthetic
endpoint covers a recovered HTTP 500, metric conversion and a same-address version
upgrade. With the TLS overlay, two tests check that the Collector accepts a push
only over verified TLS with its token, and that Service logs and a real Blueprint
run arrive through it. Tests use unique projects and automatically assigned localhost ports;
they stop their containers and retain volumes.

```bash
MONITORING_PIPELINE_TEST=1 uv run --project blueprint --frozen --extra dev pytest blueprint/deploy/monitoring/test_pipeline.py -q
```

To include the monitoring-only path against an existing **local test** Service,
also set `MONITORING_TEST_TARGET=host.docker.internal:18000`. That case starts no
second Service and never stops/reconfigures the supplied target. Do not use
production targets. Refer to [VALIDATION.md](VALIDATION.md) for evidence and limits.
