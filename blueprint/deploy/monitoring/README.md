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
The Service's existing version metric works without new readiness endpoints.

## Choose a setup

| Your starting point | What to use |
| --- | --- |
| Existing Service and monitoring stack | Add the direct scrape job below, or adapt the Collector configuration to your existing Collector. No new monitoring stack is required. |
| Existing Service, no monitoring stack | Start the optional reference monitoring stack. It does not start or change the Service. |
| No Service; trying the example locally | Enable the optional `demo` profile to build a Service alongside the monitoring stack. |

These are source-checkout configuration assets, not tools installed by the
Blueprint Python package. Prometheus is the reference backend, not a requirement
for Attribution. The Collector is optional when your existing scraper can collect
Service metrics directly. Operational dashboards, alert rules, logs, Kubernetes
packaging and production monitoring infrastructure are not included in this slice.

## Connect an existing monitoring stack

Do not run the Compose commands below when you want to keep your current stack.
The Service already exposes `/metrics`; no Service configuration or code change
is needed for this example.

Prefer **Service → Prometheus-compatible scraper → Grafana** when your existing
stack supports direct scraping. Use a Collector when you need its processing,
routing or integration with an existing OpenTelemetry deployment. The optional
Compose stack below demonstrates that Collector path; it is not a requirement
or a replacement for your monitoring architecture.

1. Merge the job in [`scrape-service.yaml`](scrape-service.yaml) into your existing
   Prometheus-compatible scraper configuration. Replace `127.0.0.1:8000` with
   the Service address reachable **from the scraper**, and use a distinct job
   name if that name is already used. Do not replace your other scrape jobs.
2. Apply your normal configuration-validation and reload procedure. If you use
   a Collector, merge the receiver and pipeline settings from `collector.yaml`
   into that deployment instead; do not start a duplicate collector.
3. Use the existing metrics datasource in Grafana. If adding a datasource,
   adapt [`grafana/datasources.yaml`](grafana/datasources.yaml): use your backend's
   reachable URL, a unique name/UID, and `isDefault: false` unless intentionally
   changing the default. Do not copy the reference container address unchanged.
4. Query the Service version and `up` for your job and target. Confirm recent
   stored samples with `timestamp(...)`, not just a successful query response.
   A version label identifies the build; it does not prove attribution progress.

For a single direct target with the example job name:

```promql
up{job="attribution-service"}
nvidia_attribution_service_version_info{job="attribution-service"}
time() - timestamp(nvidia_attribution_service_version_info{job="attribution-service"})
```

Interpret sample age against your configured collection interval and deadline;
missing or stale data is not healthy. The automated `smoke.py` below checks the
specific reference topology, datasource UID and 5-second scrape intervals. It is
not a general acceptance test for an existing stack.

VictoriaMetrics users can reuse their existing compatible collection and Grafana
setup rather than install Prometheus. The file is a Prometheus scrape example;
this change does not validate VictoriaMetrics-specific query or alert semantics.
Follow the same network, TLS and credential guidance below before adapting any
example beyond localhost.

## Start and verify the optional reference stack

Prerequisites: Docker with Compose v2, permission to run local containers,
Python 3.11+ for the smoke check, network access to pull the pinned monitoring
images, and free localhost monitoring ports: 19091/13001 for an existing Service,
or 19090/13000 for the demo. Only the demo needs port 18000 and a Service build.
Use a dedicated checkout and run from the repository root.

### Monitor an existing Service (no Service build or second instance)

Set the Service's **host:port as reachable from the Collector container**, not
from the browser. This reference path scrapes `/metrics` over HTTP. For a Service
on the Docker host, for example the demo below on port 18000:

```bash
export MONITORING_SERVICE_TARGET=host.docker.internal:18000
export MONITORING_GRAFANA_PORT=13001
export MONITORING_PROMETHEUS_PORT=19091
export COMPOSE_PROFILES=
docker compose -p attribution-monitoring-existing -f blueprint/deploy/monitoring/compose.yaml config --quiet
docker compose -p attribution-monitoring-existing -f blueprint/deploy/monitoring/compose.yaml up -d
python3 blueprint/deploy/monitoring/smoke.py --grafana-url http://127.0.0.1:13001
```

Only Collector, Prometheus and Grafana start. No Service is built, started,
reconfigured or stopped. The target is required; missing configuration fails
before startup. Keep these environment settings for subsequent Compose commands.
Clearing `COMPOSE_PROFILES` prevents an inherited `demo` or `*` profile from
starting another Service. This project and its monitoring ports are separate
from the demonstration project below, so either example can be followed first.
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
export MONITORING_SERVICE_PORT=18000
export MONITORING_GRAFANA_PORT=13000
export MONITORING_PROMETHEUS_PORT=19090
export COMPOSE_PROFILES=
docker compose -p attribution-monitoring-demo -f blueprint/deploy/monitoring/compose.yaml config --quiet
docker compose -p attribution-monitoring-demo -f blueprint/deploy/monitoring/compose.yaml --profile demo up --build -d
python3 blueprint/deploy/monitoring/smoke.py
```

### View the metrics

The smoke check requires the configured Service instance, taken from
`MONITORING_SERVICE_TARGET` or an explicit `--target host:port`. Service queries
are scoped to that instance, so retained history from a previous target does not
create ambiguous results after retargeting. There is no need to delete history.
Bracketed IPv6 targets such as `[::1]:8000` are accepted; the address must still
be reachable from the scraper, not just from the host running the smoke check.

The smoke check queries the actual Service version through Grafana's provisioned
Prometheus datasource and checks both scrape hops. It also checks the existing
`http_requests_total` counter and `http_request_duration_seconds` histogram for
`GET /metrics`, including the handler/method/status/bucket labels and fresh,
finite, nonnegative values. Each metric is checked independently: the successful
request counter excludes errors, while the histogram includes all statuses.
Past HTTP errors must not keep a recovered Service failing verification.
Exact cross-metric conversion checks belong to the controlled integration test.
It exits nonzero on missing, stale or failed samples. It makes read-only requests
and creates no workloads. It verifies the monitoring path, not successful attribution.

Open <http://127.0.0.1:13000> for the demo or <http://127.0.0.1:13001> for the
existing-Service example. In Explore, select **Attribution Prometheus**, choose
Code mode and query:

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
unknown, not healthy. The Collector preserves source sample timestamps and
expires retained metrics after 30 seconds; downstream scrapes must not make
cached Service samples look fresh. Once the Collector expires an old series,
Prometheus staleness tracking removes it from current queries, including old
version labels after an upgrade. Historical queries retain those samples.
Sample freshness establishes collection freshness, not application progress or evidence
completeness. Do not infer current Service health from a
version metric alone. No alert rules or external outage detector are included.

If startup or the smoke check fails, use `docker compose -p attribution-monitoring-existing
-f blueprint/deploy/monitoring/compose.yaml ps` and the equivalent `logs` command.
Use `-p attribution-monitoring-demo` for the demo project instead.
Check Service startup, scrape targets, datasource provisioning and port conflicts
before retrying. Smoke failures identify the Collector scrape, Service scrape,
Service version, datasource connection or HTTP metric checks without printing
endpoints, backend responses or credentials. For example, a stopped Service
reports `Service scrape: scrape failed (up is not 1)` rather than a generic
exception class. Do not post raw logs or rendered configuration containing your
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

Stop the project you started, using its environment settings. For monitoring an
existing Service:

```bash
docker compose -p attribution-monitoring-existing -f blueprint/deploy/monitoring/compose.yaml down
```

For the separate demonstration project, including its disposable Service:

```bash
docker compose -p attribution-monitoring-demo -f blueprint/deploy/monitoring/compose.yaml --profile demo down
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

Choose exactly one mode. With an existing **local test** Service already running:

```bash
python3 blueprint/deploy/monitoring/integration.py --target host.docker.internal:18000
```

This starts a separate monitoring-only project on ports 13001/19091. It checks
that no second Service starts, stops and restores only that project's Collector,
then recreates the monitoring stack without deleting volumes. It verifies the
same historical value, labels and underlying stored timestamp at a fixed
evaluation time before and after recreation, plus fresh successful scrapes.
It finally stops its monitoring containers and
retains test volumes. The supplied Service remains untouched. Use a fresh
`--project attribution-monitoring-test-NAME` if that test project has containers;
the script refuses to operate on an already-running project. Port flags allow
testing alongside another local stack. Do not use this test with production
targets. This validates local HTTP connectivity, not remote TLS or authentication.

To include an automated Service-outage test, explicitly opt into a disposable
Service instead of supplying `--target`:

```bash
python3 blueprint/deploy/monitoring/integration.py --demo --project attribution-monitoring-test-demo
```

This builds a Service from the checkout using the existing `demo` Compose profile,
publishes it on localhost port 18001, and deliberately stops/restarts **only that
test project's Service**. It tests Service and Collector outages, recovery with
new stored samples, preservation of cached source timestamps, HTTP metric
conversion and exact history after stack recreation. It also retargets to a
different address for its own Service, preserving both target histories while
requiring the smoke check to succeed for the new instance.
It removes its dedicated containers afterward and retains monitoring volumes.
It never stops an external Service. Use `--service-port`, `--grafana-port` and
`--prometheus-port` if these localhost ports are already in use. The script rejects
`--demo` combined with `--target`, and refuses a project that already has containers.

To reproduce recovered HTTP-error and same-address version-upgrade regressions:

```bash
MONITORING_PIPELINE_TEST=1 uv run --project blueprint --frozen --extra dev pytest blueprint/deploy/monitoring/test_pipeline.py -q
```

This opt-in test uses a synthetic metrics endpoint in a disposable container,
not a real Attribution Service. It builds the demo image for its Python runtime
and uses the same pinned monitoring images. It requires free localhost ports
18003, 13003 and 19093. It injects one failed scrape, checks recovery without
resetting counters, compares all-status counts after conversion, then changes
the version label at the same address. It requires only the new version in
current queries and preserves the old sample at its historical evaluation time.
Its containers are removed and monitoring volumes retained; existing Services
are untouched. Normal offline tests skip this Docker-only case.
