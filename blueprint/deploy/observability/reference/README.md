<!--
SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
SPDX-License-Identifier: Apache-2.0
-->

# Reference monitoring setup

This folder starts a complete monitoring stack for NVIDIA Attribution with one
command, for teams without one. If you already run Prometheus, Loki,
Alertmanager and Grafana, use the same pieces in your stack instead: the
rendered rule files, the dashboards and the collector configuration.

| Part | Role |
| --- | --- |
| OpenTelemetry Collector | Receives Blueprint metrics over OTLP, scrapes the Attribution Service and the Kubernetes daemon, tails the operational records and stamps `collected_at` on each, and forwards everything. |
| Prometheus | Stores metrics, evaluates the rendered rules and sends alerts. |
| Loki | Stores the operational records; its ruler evaluates the record-based alerts. |
| Alertmanager | Routes `page` and `ticket` alerts and inhibits alerts during planned maintenance. |
| Tempo | Stores the optional traces. |
| Grafana | Shows the supplied dashboards. |

## Prerequisites

- Docker with Compose, or the same five programs installed another way.
- `nvidia-attribution-monitoring`, installed with Blueprint.
- An expectations file. Start from
  [`expectations.example.yaml`](../expectations.example.yaml).

## Start

1. Run the stack. Set `ATTRIBUTION_SERVICE_TARGET` and
   `ATTRIBUTION_DAEMON_TARGET` to the `host:port` of the Attribution Service
   and of the Kubernetes daemon metrics endpoint, if you run them; the
   collector reads them only when it starts. If several installations share
   the Attribution Service, also set `ATTRIBUTION_SERVICE_NAME` to the name
   their expectations give in `service`. The script renders the rules
   from your expectations into `rules/`, creates a Grafana administrator
   password in `grafana-admin-password` if none exists, and starts every part
   on 127.0.0.1:

   ```bash
   ATTRIBUTION_INSTALLATION=example-slurm \
   ATTRIBUTION_RECORDS_DIR=/var/log/attribution \
   ATTRIBUTION_SERVICE_TARGET=attribution-service.example:8000 \
     ./up.sh /etc/attribution/expectations.yaml
   ```

2. Point Blueprint at the collector and write its records where the collector
   reads them:

   ```bash
   ATTRIBUTION_METRICS_OTLP_ENDPOINT=http://127.0.0.1:4318 \
   ATTRIBUTION_TRACES_OTLP_ENDPOINT=http://127.0.0.1:4318 \
     nvidia-attribution-blueprint --config ./hourly.toml
   ```

   Leave out `ATTRIBUTION_TRACES_OTLP_ENDPOINT` if you do not want traces.

   ```toml
   [reporting]
   installation_id = "example-slurm"
   log_file = "/var/log/attribution/records.jsonl"
   ```

3. Open Grafana at `http://127.0.0.1:3000` and sign in as `admin` with the
   generated password. The dashboards are in the **Attribution** folder.

Run `./up.sh` again, with the same variables, after you change the
expectations or any of these variables. It restarts the parts whose settings
changed and makes Prometheus reload its rules. The Loki ruler reads its
changed rules within a minute.

## Replace before production

- **Receivers:** `alertmanager.yml` sends to placeholder webhooks. Replace them
  with your paging and ticketing integrations. Keep `group_by` and the
  inhibition rule: grouping on the alert's identity keeps one problem in one
  incident when routes change.
- **Heartbeat:** the `heartbeat` receiver gets `AttributionWatchdog` every five
  minutes. Point it at a dead man's switch, an external service that pages
  when the heartbeats stop, so a stopped Prometheus or Alertmanager is
  reported. Never route the watchdog to people.
- **Access:** every port listens on 127.0.0.1. To receive from other hosts,
  put the collector behind TLS and authentication, and set
  `OTEL_EXPORTER_OTLP_CERTIFICATE` and `OTEL_EXPORTER_OTLP_HEADERS` on the
  Blueprint side. Use read-only credentials for scrapes.
- **Retention:** Prometheus keeps 15 days of metrics, Loki 15 days of
  records and Tempo 3 days of traces. The rules read gauges over 7 days, so keep at least that.

## Running without Docker

Run the same programs with the same files, replacing the container hostnames
with your hosts. Start the collector with `TZ=UTC`: it formats `collected_at`
in its local time and marks it as UTC, so any other zone shifts every
collection time.

## Failure behavior

- Monitoring never blocks attribution. Blueprint waits at most five seconds
  at exit to push its final metrics, and drops and counts records it cannot
  write.
- The collector's queues and retries are bounded. During a long outage of
  Prometheus or Loki, data is lost once the queue fills, rather than the
  collector running out of memory. `AttributionExportFailing` and
  `AttributionCollectorDown` show it, so unavailable reporting never looks
  like complete history. Meanwhile every check's reporting state is
  `unknown` and the per-check alerts are held, rather than each check paging
  as not reporting.
- Prometheus scrapes the monitoring programs themselves in the
  `attribution-monitoring` job, so a stopped Loki, Tempo, Alertmanager or
  Grafana raises `AttributionMonitoringDown`. Failed rule evaluations and
  reloads raise `AttributionMonitoringConfigFailing`, and failed
  notifications `AttributionNotificationsFailing`.
- The collector reads the records file from the beginning after it restarts,
  so records can arrive twice. Each record keeps its `record_id`; query by it
  to drop duplicates.
- A line of the records file that is not JSON, such as one cut short when a
  process was killed, is not dropped: the collector logs the parse error and
  sends the line on unparsed (`on_error: send`), stamped with the time it read
  the line. Find such lines with
  `{service_name="attribution-records"} | json | __error__!=""`. The panels
  and alerts filter on record fields, so they do not count them.

## Alerts and noise

Prometheus evaluates the metric-based alerts and Loki the record-based ones;
both send to Alertmanager. Aim for at most three false pages in 24 hours per
installation. If an installation exceeds that, move it to a lower maturity
tier or lengthen its deadlines in the expectations, rather than silencing the
alert. Refer to the [runbooks](../runbooks/README.md).

## Larger deployments

A collector on each node that forwards over OTLP to a gateway collector
scales the same configuration: point Blueprint at the node collector and
move the exporters to the gateway. Size `sample_limit`, queue sizes and
memory limits for your load; one Blueprint process returns at most 10,000
samples per scrape. The `deltatocumulative` processor keeps each pushed
series for `max_stale` (8 days), so set it longer than the longest gap
between passes, and raise `max_streams` above the number of pushed series:
series beyond it are dropped.
