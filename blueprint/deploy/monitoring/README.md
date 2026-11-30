<!--
SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
SPDX-License-Identifier: Apache-2.0
-->

# Reference Service metrics setup

Run one local monitoring path:

**Attribution Service `/metrics` → OpenTelemetry Collector → Prometheus → Grafana**

Use your existing Service, or build a demonstration Service from your checkout.
This setup does not require
a GPU, scheduler, Kafka or NVIDIA-internal services. It does not run attribution
jobs, prove attribution accuracy, or provide processing/evidence/delivery alerts.
The Service's existing version metric works without the proposed readiness PRs.

## Start and verify

Prerequisites: Docker with Compose v2, permission to run local containers,
Python 3.11+ for the smoke check, network access to pull the pinned monitoring
images, and free localhost ports 19090 and 13000. Only the demo needs port 18000
and a Service build. Use a dedicated checkout and run from the repository root.

### Monitor an existing Service (no Service build or second instance)

Set the Service's **host:port as reachable from the Collector container**, not
from the browser. This reference path scrapes `/metrics` over HTTP. For a Service
on the Docker host, for example the demo below on port 18000:

```bash
export MONITORING_SERVICE_TARGET=host.docker.internal:18000
docker compose -p attribution-monitoring -f blueprint/deploy/monitoring/compose.yaml config --quiet
docker compose -p attribution-monitoring -f blueprint/deploy/monitoring/compose.yaml up -d
python3 blueprint/deploy/monitoring/smoke.py
```

Only Collector, Prometheus and Grafana start. No Service is built, started,
reconfigured or stopped. The target is required; missing configuration fails
before startup. Keep it set for subsequent Compose commands.
`localhost` inside Collector refers to the Collector itself. Docker Desktop
provides `host.docker.internal`; the Compose host-gateway mapping also supports
Linux hosts. On Linux, a host Service bound only to 127.0.0.1 may not be reachable
through that gateway. Use an approved reachable interface with firewall controls,
or an existing private container network; do not expose an unauthenticated
Service publicly to make this example work.

### Start a demonstration Service

The optional `demo` profile builds the real Service using the checkout's locked
dependencies. Do not enable this profile when monitoring an existing Service.

```bash
export MONITORING_SERVICE_TARGET=attribution-service:8000
docker compose -p attribution-monitoring -f blueprint/deploy/monitoring/compose.yaml config --quiet
docker compose -p attribution-monitoring -f blueprint/deploy/monitoring/compose.yaml --profile demo up --build -d
python3 blueprint/deploy/monitoring/smoke.py
```

### View the metrics

The smoke check queries the actual Service version through Grafana's provisioned
Prometheus datasource and checks both scrape hops. It exits nonzero on missing,
stale or failed samples. It makes read-only requests and creates no workloads.
It verifies the monitoring path, not successful attribution.

Open <http://127.0.0.1:13000>, then Explore, select **Attribution Prometheus**,
choose Code mode and query:

```promql
nvidia_attribution_service_version_info{job="attribution-service"}
```

The `version` label identifies the Service build. The Service's existing HTTP
metrics are also available. No operational dashboard is provisioned in this slice.
Grafana provides anonymous Viewer access on localhost; there is no configured
administrator account or reusable password. The pinned Grafana version enables
`viewers_can_edit` for Explore and temporary edits, not saved changes. Optional
plugin preinstallation and update checks are disabled. Any local user able to reach the
port can read these metrics. This is not a remotely exposed production setup.

## Understand failures

| Query | Meaning |
| --- | --- |
| `up{job="attribution-collector"}` | Prometheus could scrape the Collector's exporter. |
| `up{job="attribution-service"}` | The Collector could scrape the Service. |
| `nvidia_attribution_service_version_info` | The Service version, not processing progress. |

A value of zero means the corresponding scrape failed. An absent series means
unknown, not healthy. The Collector expires retained metrics after 30 seconds;
Prometheus keeps historical data. Do not infer current Service health from a
version metric alone. No alert rules or external outage detector are included.

If startup or the smoke check fails, use `docker compose -p attribution-monitoring
-f blueprint/deploy/monitoring/compose.yaml ps` and the equivalent `logs` command.
Check Service startup, scrape targets, datasource provisioning and port conflicts
before retrying. Do not post raw logs or rendered configuration containing your
own credentials. Set `MONITORING_SERVICE_PORT`, `MONITORING_PROMETHEUS_PORT` or
`MONITORING_GRAFANA_PORT` to change host ports; pass the new Grafana URL to
`smoke.py --grafana-url`. Do not run multiple copies against the same ports.

## Existing infrastructure and security boundary

The files are starting points, not a universal production configuration:

- `collector.yaml` scrapes `MONITORING_SERVICE_TARGET` and exposes collected
  metrics on port 8889 inside the private Compose network only.
- `prometheus.yaml` scrapes the Collector. Grafana's datasource uses the
  Prometheus container address, not your browser's localhost address.
- For an existing stack, replace those internal targets and datasource URL
  with reachable operator-owned endpoints. Use your existing Collector rather
  than scraping the same source with duplicate collectors.
- Before crossing hosts, configure verified TLS and your organization's
  authentication on every affected connection. Supply credentials through
  secret mounts or your secret manager, not committed files or URLs. This
  localhost example does not validate authenticated remote connections.
- Only localhost ports are published. Do not change them to wildcard binds or
  put the anonymous Grafana instance behind a public tunnel. Use authenticated
  deployment patterns for shared access.

Refer to the [Collector configuration documentation](https://opentelemetry.io/docs/collector/configuration/)
and [Grafana datasource provisioning](https://grafana.com/docs/grafana/latest/administration/provisioning/)
when adapting the files. Monitoring image versions are fixed in Compose;
Service code and locked Python dependencies come from the checkout. This is
reproducible configuration, not a claim of immutable base-image digests.

## Stop, retain and remove

```bash
docker compose -p attribution-monitoring -f blueprint/deploy/monitoring/compose.yaml --profile demo down
```

This stops only this Compose project (including its optional demo Service) and
preserves its named data volumes. It does not stop an external Service.
Prometheus retention is bounded by 24 hours or 512 MB of samples, whichever
limit is reached first; that is not a total filesystem quota. Grafana stores
local settings in its own volume. The Collector has no durable queue.
For a disposable reset only, `down --volumes` deletes this project's monitoring
history and Grafana settings irreversibly. Do not use it when preserving data.
Back up relevant volumes before changing monitoring image versions; validate
the new configuration and rerun the smoke check after upgrading. Full backup
and restore procedures, logs, operational dashboards and alerts are follow-ups.

Run the small offline test suite with:

```bash
uv run --project blueprint --frozen --extra dev pytest blueprint/deploy/monitoring -q
```

CI also validates both Compose profiles and the Collector/Prometheus files
using the actual pinned tools. Run the same validation locally with Docker:

```bash
bash blueprint/deploy/monitoring/validate.sh
```

## Local integration acceptance test

With an existing **local test** Service already running, run:

```bash
python3 blueprint/deploy/monitoring/integration.py --target host.docker.internal:18000
```

This starts a separate monitoring-only project on ports 13001/19091. It checks
that no second Service starts, stops and restores only that project's Collector,
then recreates the monitoring stack without deleting volumes. It verifies the
same historical sample at a fixed evaluation time before and after recreation,
plus fresh successful scrapes. It finally stops its monitoring containers and
retains test volumes. The supplied Service remains untouched. Use a fresh
`--project attribution-monitoring-test-NAME` if that test project has containers;
the script refuses to operate on an already-running project. Port flags allow
testing alongside another local stack. Do not use this test with production
targets. This validates local HTTP connectivity, not remote TLS or authentication.
