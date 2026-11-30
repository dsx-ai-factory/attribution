# Observability Signals

This page lists the operational signals that Blueprint and the Attribution
Service export, the conventions that new signals follow, and the vocabulary
that the supplied dashboards and alert rules use. The catalog in
`attribution_blueprint.operations.catalog` holds the same list; tests check it
against the code, so this page and the code cannot drift apart unnoticed.

Signals report facts. Your monitoring stack collects them, and the supplied
dashboards and rules turn them into health. Blueprint does not depend on a
hosted service to report.

## How signals leave a process

| Signal | Path | Notes |
| --- | --- | --- |
| Blueprint metrics | Prometheus scrape endpoint at `ATTRIBUTION_METRICS_ADDR` (requires the `metrics` extra) | The endpoint exists only while the process runs. A short run can end before a scrape; refer to [Short runs](#short-runs). |
| Blueprint metrics, pushed | OTLP/HTTP to `ATTRIBUTION_METRICS_OTLP_ENDPOINT` (requires the `metrics` extra) | Pushed periodically and once more at exit, so short runs report. |
| Kubernetes daemon metrics | The same settings as Blueprint metrics; `metrics.enabled` in its chart | Readiness, disabled watches and unrecovered history gaps. |
| Attribution Service readiness | A `probe` record at the start of each pass with `[reporting]` set, and `/readyz` and `nvidia_attribution_service_ready` on the Service | Blueprint asks the Service's `/readyz` (or `/v2/healthz` on an older Service) for at most five seconds and records `ok`, `failed` with reason `unhealthy`, or `unreachable`; the pass runs either way. |
| Attribution Service metrics | `/metrics` on the Service | Always on. |
| Operational records | JSON lines to standard error or `[reporting] log_file` | Collected by your log collector. Refer to [Operational Status Records](operational_status.md). |
| Attribution Service logs | Standard output, or OTLP when `OTEL_EXPORTER_OTLP_ENDPOINT` is set | |

### Short runs

A run that ends before the next scrape leaves no metrics on the scrape
endpoint. Push metrics to an OTLP receiver instead, or as well: Blueprint
pushes once more as it exits, waiting at most five seconds. Counters and
histograms are pushed as deltas, which the collector sums across runs, so
rates and increases see every run; refer to
[Push to an OTLP Receiver](CONFIGURATION.md#push-to-an-otlp-receiver). The
collector must keep each running sum for longer than the longest gap between
runs, or a run after the gap restarts the sum and its increase is lost; the
reference collector sets `max_stale` of its `deltatocumulative` processor to
8 days. The
`pass_finished` record also carries the outcome of every run.

A run stopped with `SIGTERM` ends its pass as `failed` with reason
`interrupted`, writes its records and pushes its metrics, and exits with code
143. A run killed with `SIGKILL` writes nothing more: its `pass_started`
record without a `pass_finished` record shows it as unfinished, and its
`attribution.pass.last_finished.timestamp` stops advancing.

The executions it left unfinished show the same way: each execution attempt
with a `context_started` record and no `context_finished` record. The
Installation dashboard lists those started in the last day, by installation
and configuration, with this query (here for one installation):

```logql
(count by (installation_id, config, execution_context_id, execution_attempt_id)
  (count_over_time({service_name="attribution-records"} | json | installation_id="<installation>"
    | kind="context_started" [1d]))
 unless count by (installation_id, config, execution_context_id, execution_attempt_id)
  (count_over_time({service_name="attribution-records"} | json | installation_id="<installation>"
    | kind="context_finished" [1d])))
```

An attempt that still runs is listed too, until it finishes. A retry is its
own attempt, so it stays listed after the attempt before it finished. An
attempt that started before the window is not listed, even if it never
finished.

## Traces

Traces are optional. Set `ATTRIBUTION_TRACES_OTLP_ENDPOINT` to the base URL of
an OTLP/HTTP receiver, and each pass sends one `attribution.pass` span, a child
`attribution.execution` span for each execution, and a child
`attribution.stage <stage>` span for each stage of both. Unlike metric labels,
span attributes carry the job, attempt and context IDs, so you can follow one
job through its stages. A failed pass or execution has an error status, and a
pass that raises records the exception. Remaining spans are sent at exit
within five seconds. Without the variable, Blueprint creates no spans.

## Pass and execution metrics

Every pass records its outcome, duration and progress as metrics, whether or
not `[reporting]` is set. The metrics carry the same outcomes as the
operational records, so a dashboard and a log query agree:

- `attribution.passes` counts finished passes by `status` (`succeeded`,
  `partial`, `failed`, `no_work`, `skipped`) and `reason`, the record's reason
  code or `none`.
- `attribution.contexts` counts finished executions by `outcome`: `ok`,
  `output_failed` (no output accepted the verdict), `no_result` (no verdict),
  `conflicted` or `error`.
- `attribution.last_progress.timestamp` advances only when an execution
  finishes, so a process that is alive but stuck does not look current.
- `attribution.pass.last_started.timestamp` marks when each pass starts, so a
  pass that is running, hung or killed shows before it would finish.
- `attribution.contexts.in_stage` shows where the running pass's work waits:
  `1` in `discover` while discovery runs, then its unfinished executions by
  stage. Every stage returns to `0` when the pass ends.
- `attribution.output.last_success.timestamp` is the last time each output
  accepted a result.
- `attribution.discovery.watermark.timestamp` is the end of the last window
  that a pass discovered completely. A pass that fails discovery, or that has
  no window, leaves it unchanged.
- `attribution.build.info` names the installed build. Set
  `ATTRIBUTION_BUILD_COMMIT` to the source commit, such as in a container
  image, to add a `commit` label.
- `attribution.config.info` carries a 12-character fingerprint of each
  configuration's effective settings, without credentials. A new fingerprint
  marks a configuration change.

## Evidence outcomes

`attribution.source.collections` and the `evidence` records share one
`result`, from best to worst: `ok`, `empty` (the source had nothing for the
job, which is not a failure), `partial` (a query failed while another
returned), `truncated` (a query stopped at a limit before reading its whole
window), `rejected` (the Attribution Service accepted no entries), `not_sent`
(no observation reached the Service), `unavailable` (the backend could not be
reached, timed out, or returned an HTTP 5xx or 429 status) and
`collection_failed` (any other error that the connector raised, with its
reason, such as `missing_file`, `permission_denied` or `exception`).

The `local_file` connector raises no error for a missing or unreadable file:
it returns no observations, so the evidence is `empty`, not
`collection_failed`, and a required source that reads a missing file raises
no `AttributionRequiredEvidenceFailing`. A run of `empty` results for such a
source on the evidence panels is the only sign until
[pull request #355](https://github.com/dsx-ai-factory/attribution/pull/355)
reports it as a collection error; refer to
[Operational status](operational_status.md).

Which sources are required is a property of the deployment, so it is set in
the alert rules, not in Blueprint.

## Read-back

An acknowledgement shows that an output accepted a write. To check that the
result can be found there afterwards, run Blueprint in read-back mode with the
operational records of earlier passes:

```bash
nvidia-attribution-blueprint --config ./attribution-blueprint.toml --read-back /var/log/attribution/records.jsonl
```

For each `acknowledged` delivery of this installation to an output that
supports read-back, Blueprint looks the result up without writing to the
output. It writes a `delivery` record with `source` `probe`: `verified`, or
`failed` with reason `not_found` (no result for the attempt) or `mismatch`
(only results older than the acknowledgement). When the output's file is
missing or cannot be read, such as a deleted SQLite database, the record is
`failed` with reason `missing_file` or `permission_denied`, and the file is
not created. It counts each lookup in `attribution.output.read_backs` and
exits with code 1 when any result is not verified. Run it from a schedule
after the passes, such as every hour. A line of the records file that is not a
JSON object, such as one cut short when a process was killed, is skipped
without a warning.

Each configuration checks only the deliveries whose `config` label is its
own name, the configuration file name without `.toml`, as its passes label
them. Several configurations that share an installation, records file and
output name, but write to different databases, are therefore each checked
against their own output. A delivery without a `config` label is checked
only by a configuration whose passes leave the label out, such as one
without a configuration file.

The SQLite and Kafka outputs support read-back; it needs no setting. The
stdout output is a stream that cannot be read again, so it is skipped.

- SQLite: Blueprint opens the database read-only and looks up the latest
  result for the attempt.
- Kafka: each lookup opens a new consumer on the output's
  `bootstrap_servers`, with the output's security settings and credentials,
  in a consumer group of its own. It never produces, never commits offsets
  and is closed after the lookup. It finds, in every partition of the
  output's `topic`, the first message written at or after the
  acknowledgement less the output's `delivery_timeout_seconds` and a minute
  for clock differences, and reads from there to the end of the partition.
  A result event of the output's `event_type` whose `data.job_id`,
  `data.attempt_id` and `data.scheduler` name the attempt is `verified` when
  its `time` falls in that window, and `mismatch` when only older ones are
  read. The consumer needs permission to describe and read the topic; it
  does not join or store the group.

The Kafka read-back has these limits:

- Retention: a message deleted by the topic's retention before the
  read-back runs is reported as `not_found`. Run the read-back well within
  the topic's `retention.ms`.
- Compaction: on a compacted topic, a later message with the same key, such
  as a result for another attempt of the run, replaces an earlier one. A
  result replaced before the read-back runs is `not_found`.
- Scan bound: one lookup reads at most 10,000 messages and takes at most 30
  seconds. A lookup that reaches either limit before the end of the topic
  does not report `not_found`; it counts as `error`, writes no record and
  makes the run exit with code 1. On a busy topic, run the read-back soon
  after the passes, so less is written after each acknowledgement.

## Installation expectations

Whether a fact is a problem depends on what the installation owner expects.
Write the expectations in a YAML file, starting from
[`deploy/observability/expectations.example.yaml`](../deploy/observability/expectations.example.yaml),
and render them into rule files for Prometheus and for the Loki ruler:

```bash
nvidia-attribution-monitoring expectations.yaml --out-dir rules --runbook-url https://<your-host>/runbooks
```

For each installation, the file names its owner, maturity tier, components and
target versions, and for each configuration its schedule (`scheduled`,
`continuous` or `on_demand`), reporting deadline and stall threshold. It also
lists the required outputs and evidence sources and the planned maintenance
windows. The renderer turns them into `attribution:` series, so an installation
that never reports still raises an alert, and into alerts timed by the tier.
The package needs no canary or synthetic job for this.
A `scheduled` check's deadline counts from its last finished pass, so a
schedule is an interval. Weekday, calendar or cron schedules are not
supported: for a pass that runs only on weekdays, set the deadline to the
longest gap, such as `3d`, or declare the quiet days as `maintenance`
windows.
`--check` validates the file without writing. Every problem in the file is
reported at once, and an invalid file exits with code 1. A repeated key, a
check listed twice for the same path are errors.

The Kafka alerts select an installation's series by its installation and its
consumer group, so two installations may use the same consumer group name.
The Kafka consumer metrics carry the `installation` label only when
`[reporting] installation_id` is set, so an installation with a `kafka` entry
must have reporting on. A pass reads its Kafka batch, records each partition's
offsets and closes the consumer; the lag it leaves stays reported until the
process exits, so the pass's final export carries it. When the installation's
checks are scheduled, `AttributionKafkaLagHigh` reads the latest lag of each
partition within the longest deadline of those checks, so the lag that each
pass leaves keeps counting between passes. When a check runs continuously, the
alert reads only fresh samples. A single poll or commit
error raises `AttributionKafkaErrors`, which reads the time of the last error.

| Tier | Window | Interval | Failing checks before an alert |
| --- | --- | --- | --- |
| `M5` | 30 minutes | 1 minute | 3 |
| `M4` | 30 minutes | 5 minutes | 3 |
| `M3` (default) | 1 hour | 5 minutes | 4 |
| `M2`, `M1` | 3 hours | 5 minutes | 5 |
| `M0` | 3 days | 5 minutes | 5 |

The expectation and state series are recorded every minute, or as often as
the fastest tier in the file evaluates its alerts when that is sooner, so an
alert never waits on a stale series.

The rules also record the progress labels as `attribution:progress_state`
series with a `state` label, each 1 while its state holds: `idle`,
`catching_up` and `current` (from the discovery watermark and the check's
`catch_up_after`, which defaults to its deadline), `stalled`, and `recovering`
(the latest pass succeeded after a failure while discovery is behind or work
is pending). `AttributionDiscoveryBehind` fires while a check is catching up.
With `min_completeness` set, `AttributionCompletenessDrop` fires when the
share of executions started in the window that were attributed falls below
it. The share counts distinct executions from the `context_started` and
`context_finished` records, so a retried or re-attributed execution counts
once; the denominator is the jobs the configuration discovered within the
scope it queries, such as the Slurm accounts and window that `sacct` reads.
With no started execution the share is unknown, not 100%. A pass killed
before it finishes stops reporting; its check becomes
`AttributionNotReporting` when its deadline passes, and
`attribution:oldest_pending_age_seconds` shows how long the oldest job it
discovered has waited since it ended. A `skipped` pass is not a report either:
the configuration never ran, so a check whose passes are all skipped becomes
`AttributionNotReporting` when its deadline passes.

`latency_slo` judges the delay from job end to result beyond
`evidence_delay`, the time the installation waits on purpose for evidence to
settle; without `evidence_delay` it judges the whole delay. Discovery lag is
measured apart.

### Shared Attribution Service

Several installations can call one Attribution Service. Its readiness then
says nothing about any one installation, so name the Service in each
installation's `service` field and give its scrape a `service` label instead
of an `installation` label. `AttributionServiceNotReady` then fires for every
installation that names a Service that is not ready, with the `service`
label. The same scrape counts for each of those installations in
`AttributionComponentDown`, `AttributionComponentNotMonitored` and
`AttributionVersionMismatch`, so a Service scraped by its name alone is
monitored, its loss alerts every installation that names it, and its version
meets their `attribution_service` targets. Whether each installation's own
passes reach a ready Service comes from the `probe` record at the start of
each pass, which
`AttributionServiceProbeFailing` reads per installation.

The Prometheus client of the Service exports the standard process metric
`process_start_time_seconds` on Linux, which is not in the catalog below
because the client library adds it. The rules record
`attribution:service_restarts_last_hour`, the number of new start times of each
Service scrape (`component="attribution_service"`) in the last hour, by
`installation` and `service`. `AttributionServiceRestarting` raises a ticket
at three or more, a crash loop that readiness can miss between scrapes. A pod
rescheduled under a new address is a new series, so it counts no restart.

### Configured, not configured and not applicable

The renderer records `attribution:feature_state` for each installation and
feature, with a `state` label: `configured`; `not_configured` for an optional
feature the installation leaves off, such as Kafka input, a latency objective
or required outputs, whose panels stay empty without meaning a failure; and
`not_applicable` for a component the installation does not run
(`attribution_service`, `kubernetes_daemon`) and for everything of a retired
installation. Required functionality stays visibly unmet: an expected
component that is not scraped raises `AttributionComponentNotMonitored`, and
a required output or source that fails raises its alert.

### Checks whose alerts reach no one

`attribution:muted_check` lists each check whose alerts reach no one now,
with its `reason`: `alerts_none`, `maintenance` or `retired`. The Overview
dashboard shows them beside Alertmanager's active silences and the alerts that
silences or inhibitions suppress. Alertmanager does not expose which route an
alert takes as a metric, so validate routing when you change it, and after
each change to the expectations:

```bash
amtool silence query --alertmanager.url=http://<alertmanager>:9093
amtool config routes test --config.file=alertmanager.yml owner=<owner> severity=page
amtool config routes test --config.file=alertmanager.yml owner=<owner> severity=ticket
```

Each owner's page and ticket alerts must reach that owner's receivers, not a
default receiver that nobody reads.

### Host and certificate monitoring

The package does not watch hosts or certificates. Keep the host resource
monitoring (CPU, memory, disk, such as node_exporter) and certificate expiry
monitoring that your platform already runs, for the Blueprint, Attribution
Service and monitoring hosts and for the TLS certificates of the collector,
the Service and the evidence backends.

A check's `alerts` field sets how its own alerts reach people: `page` (the
default), `ticket` or `none`, such as for a test configuration whose jobs
inject errors on purpose. The Loki rules that page render a second rule over
the records of `ticket` checks, labelled `alerts="ticket"`, so those checks'
failed outputs, evidence and completeness raise tickets as well.
`AttributionAlertNoise` raises a ticket when an
installation pages for more than three different problems in 24 hours. `AttributionUnexpectedReporter` raises a ticket for passes in the last 24
hours of an installation, path and configuration that no check lists, which
no other alert watches. With
`log_flood` set, the Loki ruler raises `AttributionEvidenceLogFlood` for a
host that writes more log lines a minute than the limit, counting in Loki so
that Blueprint adds no series per host. Its `host_label` cannot be
`installation`, `owner` or `severity`, which the alert sets itself, and its
`selector` must be one LogQL stream selector whose regex values Loki can
compile, without lookaround or backreferences. `attribution.evidence.settle` shows
how long after a job's end its evidence was collected from each source, and
whether it was complete, worth collecting again later (`retryable`), or
`incomplete`.

A retired installation never alerts. During a maintenance window, the
`AttributionMaintenance` alert fires for the installation, so your
Alertmanager can inhibit its other alerts, those from Loki included. An
`on_demand` configuration has no deadline: an idle installation is not a
failure. Liveness, freshness, progress and availability alerts read the
metric gauges, which keep their last value however short a run is. Evidence,
delivery and read-back alerts read the operational records, which hold every
pass exactly.

## Dashboards

Import the Grafana dashboards in
[`deploy/observability/dashboards`](../deploy/observability/dashboards). Each
asks for a Prometheus-compatible data source (`prometheus`) and a Loki data
source (`loki`), and filters by `installation`, whose values come from the
rendered expectation series.

| Dashboard | Shows |
| --- | --- |
| Overview | Firing alerts, time since each check reported, reporting state, progress state, the monitoring path, scrapeable components, Service readiness per installation or shared Service, the Service probe from each installation, running versions, configured features, checks whose alerts reach no one, the oldest job waiting in a running pass, executions attributed (each counted once), time since the last finished execution, delay from job end to result and beyond the evidence delay, output failures. |
| Installation details and timeline | One installation: firing alerts, reporting and progress state, the running pass and its stage, unfinished executions started in the last day, a timeline of states and alerts, pending work, discovery lag and its trend, executions by outcome, work in each stage, evidence failures, deliveries, the last successful delivery per output, versions and recent pass outcomes. Markers on the time axis show version and configuration changes, failed passes, alert starts and the start of recovery. |
| Processing and evidence | Pass outcomes and durations, executions by outcome, running passes and their stage, pending work, time per stage, discovery lag and estimated drain time, evidence by source and result, connector errors and truncated queries. |
| Delivery | Deliveries by destination and result, time since each output last accepted a result, read-back results, close failures, write time per output, delay from job end to result. |
| Versions and configuration | Running and target versions, Attribution Service restarts in the last hour, configuration fingerprints. |
| Kafka input | Whether each installation reads Kafka input (configured or not configured), lag, unacknowledged work, commits and errors. |

Time per stage, write time per output, connector errors and truncated
queries come from metrics without an installation label, so those panels show
every installation that reports to the same Prometheus.

Every dashboard links to the others, and to your results UI and deployment
tool, such as Argo CD or Kargo, through the `results_url` and `deploy_url`
dashboard variables. Set them once in each dashboard's settings, or open the
dashboard with `?var-results_url=<url>&var-deploy_url=<url>`.

`python -m attribution_blueprint.monitoring.dashboards <directory>`
regenerates the dashboards; a test keeps the committed files equal to the
generator. Size thresholds and time ranges for your load: an installation
that attributes tens of thousands of jobs in five minutes needs the 1-hour
rate windows that the latency and stage panels use.

## Conventions

### Names and units

- Blueprint metric names start with `attribution.`. An exporter for Prometheus
  replaces dots with underscores, adds `_total` to counters, and adds the unit,
  such as `_seconds` or `_bytes`.
- Units follow the Unified Code for Units of Measure: `s` for durations, `By`
  for bytes, `1` for a value that is always 1. A count uses an annotation such
  as `{request}`.
- A time of day is a gauge of Unix seconds whose name ends in `.timestamp`.
- An information metric, such as `attribution.build.info`, is a gauge that is
  always 1 and carries its facts as labels.
- A metric shared with another NVIDIA Attribution component uses the same
  label names and outcome values as that component, so one dashboard reads
  both.

### Labels

Every label has a fixed or small value set. The catalog records the most
values each label can take in one process.

- Never label a metric with an execution, job, attempt, run, pass or record
  identifier, a URL or endpoint, a host, node or Pod name, a user, or an
  exception message. These belong in operational records and logs.
- `error.type` holds an HTTP status code or an exception class name, never a
  message.
- `installation`, `path` and `config` come from the `[reporting]` settings and
  the configuration name. Each configuration runs on one path.
- `cluster` is the cluster whose executions are attributed. Name the cluster
  that hosts a component, and the deployment environment, as labels that your
  collector adds to every series, such as `runtime_cluster` and
  `environment`, rather than in Blueprint configuration.

### Series budget

One scrape of one Blueprint process returns at most 10,000 samples, the
default sample limit of a Prometheus scrape job. A histogram series counts one
sample per bucket boundary, plus the `+Inf` bucket, a sum and a count. A test
fails when the catalog exceeds the budget.

## Health and progress

The supplied rules assess each check as one health state:
`healthy`, `failed`, `unknown`, `not_reporting`, `not_configured` or
`not_applicable`. Refer to [Health](operational_status.md#health) for the
rules.

Progress labels appear beside the health state. They describe progress, not
health, and never replace a failure:

| Label | Meaning |
| --- | --- |
| `idle` | The latest pass found no work. |
| `stalled` | Work is known to be pending, and progress has not advanced for longer than the configured threshold. A heartbeat is not progress. |
| `catching_up` | Processing advances, but the discovery watermark lags behind its deadline. |
| `current` | The discovery watermark is within its deadline. |
| `recovering` | Processing resumed after a failure, and pending work or unresolved failures remain. |

Two more alerts watch progress. `AttributionPassHung` fires when a pass has
run past the stall threshold without discovering its work or finishing an
execution, and no work is known to be pending: it covers a pass that waits in
discovery, one that does not end after its last execution, and one killed
with `SIGKILL`, which stays running in the rules until the next pass finishes.
`AttributionFallingBehind` pages when a check is `catching_up` and the lowest
discovery lag of the last window is higher than that of the window before,
so discovery falls further behind rather than catching up. The rules record
`attribution:pass_running_seconds` and `attribution:current_stage` for the
running pass.

### Reporting state and the monitoring path

The rules record each check's reporting state as `attribution:report_state`
with a `state` label: `current`, `not_reporting` (past its deadline, or never
reported) or `unknown`. A check is `unknown` while the monitoring path fails:
the collector cannot be scraped, or it failed to export metrics in the last
15 minutes (`attribution:monitoring_path_failing`). The last report is kept,
but not judged, and the per-check metric alerts are held, so a collector
outage raises `AttributionCollectorDown` or `AttributionExportFailing`
instead of a false alert for every check.

An unknown check is not only marked unknown. `attribution:unknown_check` has
one series for each unknown check, valued by the seconds since its last report
(`+Inf` when it never reported), with these labels:

| Label | Values | Meaning |
| --- | --- | --- |
| `reason` | `collector_down`, `metric_export_failing` | Why the check cannot be judged. When both apply, `collector_down`. |
| `last_known` | `current`, `not_reporting`, `none` | The state the check had before the monitoring path failed, kept for the whole outage; `none` when it was never judged. |
| `last_result` | a pass status, such as `succeeded` or `failed`, or `none` | The status of the check's latest finished pass, read from the lookback, so it stays readable during the outage; `none` when no pass finished. |
| `deadline` | `passed`, `not_passed`, `none` | Whether its last report is already past its reporting deadline. A `passed` check shows as not reporting as soon as metrics arrive again, unless newer reports come with them. `none`: the check has no deadline. |

`attribution:unknown_check_deadline_in_seconds` gives, for each unknown check
that has reported, the seconds left before its reporting deadline, negative
once the deadline has passed. It carries `last_result` too.

`attribution:monitoring_path_unknown_seconds` is how long the checks have been
unknown. The descriptions of `AttributionCollectorDown`, and of
`AttributionExportFailing` for metrics, say how many checks are unknown and
how many of them are already past their deadline. They name up to ten late
checks, with the result of the last pass and how long ago it reported, and up
to ten checks still on time, soonest due first, with the time left. They end
with the first step to take, and say that nothing is known to be wrong with
the checks themselves. The Overview dashboard lists
the unknown checks, and the installation dashboard marks the moment the
monitoring path failed on its timeline.

The monitoring stack is watched as well. The reference Prometheus
configuration scrapes Prometheus, Loki, Tempo, Alertmanager and Grafana in the
`attribution-monitoring` job: `AttributionMonitoringDown` pages for Loki and
Alertmanager and raises a ticket for the others.
`AttributionMonitoringConfigFailing` fires when Prometheus or the Loki ruler
fails to evaluate a rule, or a program fails to reload its rules or
configuration, and `AttributionNotificationsFailing` when Alertmanager fails
to deliver notifications. `AttributionWatchdog` always fires; route it to a
dead man's switch, which pages when its heartbeats stop, so that a stopped
Prometheus or Alertmanager is reported too.

## Alert rules

The supplied alert rules follow these rules:

- Evaluate windows on the time a signal was observed or ingested, not on the
  start time of a job, so a long job cannot make an alert flap.
- Give every alert a stable deduplication key built from the check and its
  scope, such as the installation and cluster. Changing routing must not change
  the key.
- Size each window, interval and number of consecutive failing checks by the
  maturity tier of the installation, and allow an override per installation.
- Do not page for an installation in planned maintenance, an idle installation
  that is expected to be idle, a retired installation, or a test job that
  injects errors on purpose.
- Aim for at most three false pages in 24 hours per installation.
- Link every alert to a runbook that states what the alert means, its
  parameters (source, window, threshold, interval, pending period, no-data
  behavior and deduplication key), the checks to run in order, and how
  maintenance affects it.

## Catalog

Each table lists the metrics that serve one coverage area. `existing` metrics
are exported today; `planned` metrics are being added.

### Availability

| Metric | Type | Unit | Labels | Component | Status | Meaning |
| --- | --- | --- | --- | --- | --- | --- |
| `http_requests_total` | counter | `{request}` | `handler`, `method`, `status` | attribution_service | existing | HTTP requests by handler, method and status class (instrumentation library default). |
| `http_request_duration_seconds` | histogram | `s` | `handler`, `method` | attribution_service | existing | HTTP request latency by handler and method (instrumentation library default). |
| `nvidia_attribution_service_ready` | gauge | `1` | none | attribution_service | existing | 1 while every readiness check passes, otherwise 0; /readyz answers the same. |
| `nvidia_attribution_service_readiness_check` | gauge | `1` | `check` | attribution_service | existing | 1 while one readiness check passes, otherwise 0. |
| `nvidia_attribution_service_pending_cleanups` | gauge | `{attributor}` | none | attribution_service | existing | Attributors whose resources wait to be released after a failed cleanup. |
| `attribution.reporting.dropped` | counter | `{record}` | none | blueprint | existing | Operational records that could not be written. |
| `attribution.reporting.last_dropped.timestamp` | gauge | `s` | none | blueprint | existing | Unix time an operational record was last dropped; absent until the first drop. |
| `attribution.daemon.ready` | gauge | `1` | `cluster`, `namespace` | blueprint | existing | 1 while the Kubernetes daemon is ready. |
| `attribution.daemon.watches.disabled` | gauge | `{watch}` | `cluster`, `namespace` | blueprint | existing | Watches the Kubernetes daemon has disabled. |

Records: `probe`.

### Execution

| Metric | Type | Unit | Labels | Component | Status | Meaning |
| --- | --- | --- | --- | --- | --- | --- |
| `attribution.passes` | counter | `{pass}` | `installation`, `path`, `config`, `status`, `reason` | blueprint | existing | Passes that finished, by outcome and reason. |
| `attribution.pass.duration` | histogram | `s` | `installation`, `path`, `config`, `status` | blueprint | existing | Time from a pass's start to its end. |
| `attribution.pass.last_started.timestamp` | gauge | `s` | `installation`, `path`, `config` | blueprint | existing | Unix time each configuration last started a pass; later than its last finish while a pass runs. |

Records: `pass_started`, `pass_finished`.

### Progress

| Metric | Type | Unit | Labels | Component | Status | Meaning |
| --- | --- | --- | --- | --- | --- | --- |
| `attribution.last_progress.timestamp` | gauge | `s` | `installation`, `path`, `config` | blueprint | existing | Unix time an execution last finished; a heartbeat never advances it. |
| `attribution.contexts` | counter | `{context}` | `installation`, `outcome`, `cluster` | blueprint | existing | Executions that finished, by outcome. |
| `attribution.context.duration` | histogram | `s` | `outcome`, `cluster` | blueprint | existing | Time spent on each execution. |
| `attribution.stage.duration` | histogram | `s` | `stage` | blueprint | existing | Time spent in each stage of an execution or pass. |
| `attribution.contexts.in_stage` | gauge | `{context}` | `installation`, `path`, `config`, `stage` | blueprint | existing | Work of the running pass in each stage: 1 in discover while discovery runs, then executions not yet finished by the stage they are in; 0 once the pass ends. |

Records: `context_started`, `context_finished`, `heartbeat`.

### Backlog

| Metric | Type | Unit | Labels | Component | Status | Meaning |
| --- | --- | --- | --- | --- | --- | --- |
| `nvidia_attribution_service_attributors` | gauge | `{attributor}` | none | attribution_service | existing | Attributors the Service holds. |
| `attribution.contexts.pending` | gauge | `{context}` | `installation`, `path`, `config` | blueprint | existing | Executions discovered by the running pass and not yet finished. |
| `attribution.contexts.oldest_pending.end.timestamp` | gauge | `s` | `installation`, `path`, `config` | blueprint | existing | Unix end time of the oldest job that the running pass discovered and has not finished; 0 when none waits. |

### Evidence

| Metric | Type | Unit | Labels | Component | Status | Meaning |
| --- | --- | --- | --- | --- | --- | --- |
| `attribution.connector.requests` | counter | `{request}` | `connector`, `operation` | blueprint | existing | Connector requests started. |
| `attribution.connector.successes` | counter | `{request}` | `connector`, `operation` | blueprint | existing | Connector requests that succeeded. |
| `attribution.connector.errors` | counter | `{request}` | `connector`, `operation`, `error.type` | blueprint | existing | Connector requests that failed, by HTTP status or exception class. |
| `attribution.connector.response.size` | counter | `By` | `connector`, `operation` | blueprint | existing | Decoded response bytes received. |
| `attribution.connector.request.duration` | histogram | `s` | `connector`, `operation`, `error.type` | blueprint | existing | Time spent on each connector request; failed requests carry error.type. |
| `attribution.connector.query.entries` | histogram | `{entry}` | `connector`, `operation` | blueprint | existing | Log entries returned by each paginated query, across all of its pages. |
| `attribution.connector.query.pages` | histogram | `{page}` | `connector`, `operation` | blueprint | existing | Pages fetched by each paginated query. |
| `attribution.connector.query.truncations` | counter | `{query}` | `connector`, `operation`, `reason` | blueprint | existing | Paginated queries that may have left entries unread, by reason. |
| `attribution.connector.query.series` | histogram | `{series}` | `connector`, `operation` | blueprint | existing | Series returned by each PromQL query. |
| `attribution.source.collections` | counter | `{context}` | `source`, `framework`, `result`, `cluster` | blueprint | existing | Evidence collections per configured source, by result; each source belongs to one framework. |
| `attribution.evidence.ingest_failures` | counter | `{observation}` | `source`, `cluster` | blueprint | existing | Observations that failed to reach the Attribution Service. |

Records: `evidence`.

### Delivery

| Metric | Type | Unit | Labels | Component | Status | Meaning |
| --- | --- | --- | --- | --- | --- | --- |
| `attribution.output.writes` | counter | `{write}` | `output`, `result` | blueprint | existing | Writes to each output, by result; flush_failed counts failures when an output is closed. |
| `attribution.output.last_success.timestamp` | gauge | `s` | `installation`, `output` | blueprint | existing | Unix time each output last accepted a result: the last successful delivery. |
| `attribution.output.write.duration` | histogram | `s` | `output`, `result` | blueprint | existing | Time spent on each output write. |
| `attribution.output.read_backs` | counter | `{result}` | `output`, `result` | blueprint | existing | Acknowledged results looked up in their output, by result. |

Records: `delivery`.

### Freshness

| Metric | Type | Unit | Labels | Component | Status | Meaning |
| --- | --- | --- | --- | --- | --- | --- |
| `attribution.pass.last_finished.timestamp` | gauge | `s` | `installation`, `path`, `config`, `status` | blueprint | existing | Unix time each configuration last finished a pass with this outcome. |
| `attribution.evidence.settle` | histogram | `s` | `installation`, `source`, `outcome` | blueprint | existing | Time from a job's end to the collection of its evidence from one source: complete, retryable (the source failed or could not be reached) or incomplete (partial, truncated or rejected). |
| `attribution.latency` | histogram | `s` | `installation`, `cluster` | blueprint | existing | Time from a job's end to its result being written. |
| `attribution.latency.skew` | counter | `{context}` | `installation`, `cluster` | blueprint | existing | Jobs whose end time is later than their attribution time, so no latency was recorded. |

Records: `pass_finished`.

### Versions

| Metric | Type | Unit | Labels | Component | Status | Meaning |
| --- | --- | --- | --- | --- | --- | --- |
| `nvidia_attribution_service_version_info` | gauge | `1` | `version` | attribution_service | existing | Always 1; the version label is the installed Service build. |
| `attribution.build.info` | gauge | `1` | `installation`, `component`, `version`, `commit` | blueprint | existing | Always 1; labels name the installed build. |
| `attribution.config.info` | gauge | `1` | `installation`, `path`, `config`, `fingerprint` | blueprint | existing | Always 1; the fingerprint is a hash of each configuration's effective settings. |

### Kafka

| Metric | Type | Unit | Labels | Component | Status | Meaning |
| --- | --- | --- | --- | --- | --- | --- |
| `attribution.kafka.consumer.consumed` | counter | `{record}` | `topic`, `partition`, `consumer_group`, `installation` | blueprint | existing | Records read from the broker. |
| `attribution.kafka.consumer.accepted` | counter | `{record}` | `topic`, `partition`, `consumer_group`, `installation` | blueprint | existing | Records accepted as execution contexts. |
| `attribution.kafka.consumer.raw.delivered` | counter | `{record}` | `topic`, `partition`, `consumer_group`, `installation` | blueprint | existing | Records delivered unparsed to a raw reader. |
| `attribution.kafka.consumer.skipped` | counter | `{record}` | `topic`, `partition`, `consumer_group`, `installation`, `reason` | blueprint | existing | Records skipped as filtered or malformed. |
| `attribution.kafka.consumer.acknowledged` | counter | `{record}` | `topic`, `partition`, `consumer_group`, `installation` | blueprint | existing | Receipts acknowledged for the first time. |
| `attribution.kafka.consumer.commits` | counter | `{commit}` | `topic`, `partition`, `consumer_group`, `installation` | blueprint | existing | Partition offset commits the broker confirmed. |
| `attribution.kafka.consumer.commit.errors` | counter | `{commit}` | `topic`, `partition`, `consumer_group`, `installation`, `error.type` | blueprint | existing | Partition offset commits that failed. |
| `attribution.kafka.consumer.errors` | counter | `{error}` | `topic`, `consumer_group`, `installation`, `error.type` | blueprint | existing | Errors returned or raised by consumer polls. |
| `attribution.kafka.consumer.last_error.timestamp` | gauge | `s` | `topic`, `consumer_group`, `installation` | blueprint | existing | Unix time of the last poll or commit error on a topic; absent until the first error. |
| `attribution.kafka.consumer.rebalances` | counter | `{partition}` | `topic`, `partition`, `consumer_group`, `installation`, `change` | blueprint | existing | Partitions assigned, revoked, or lost in rebalance callbacks. |
| `attribution.kafka.consumer.lag` | gauge | `{record}` | `topic`, `partition`, `consumer_group`, `installation` | blueprint | existing | High watermark minus the committed offset for each owned partition. |
| `attribution.kafka.consumer.position.lag` | gauge | `{record}` | `topic`, `partition`, `consumer_group`, `installation` | blueprint | existing | High watermark minus the consumer's fetch position. |
| `attribution.kafka.consumer.unacknowledged` | gauge | `{record}` | `topic`, `partition`, `consumer_group`, `installation` | blueprint | existing | Delivered records the caller has not acknowledged. |
| `attribution.kafka.consumer.oldest_unacknowledged.age` | gauge | `s` | `topic`, `partition`, `consumer_group`, `installation` | blueprint | existing | Time since the earliest unacknowledged record was delivered. |

### Recovery

| Metric | Type | Unit | Labels | Component | Status | Meaning |
| --- | --- | --- | --- | --- | --- | --- |
| `attribution.discovery.watermark.timestamp` | gauge | `s` | `installation`, `path`, `config` | blueprint | existing | End of the last window that every adapter discovered completely. |
| `attribution.daemon.coverage.gaps` | gauge | `{gap}` | `cluster`, `namespace` | blueprint | existing | History gaps the Kubernetes daemon has detected and not yet recovered. |

Records: `pass_finished`.
