# Operational Status Records

Blueprint and the installation owner's monitoring stack use one record format
for operational status: whether attribution runs, where processing fails, and
whether results reach their outputs. Records are structured log events.
Blueprint reports records, and monitoring reports what it observes when it
probes or scrapes the Attribution Service and the Kubernetes daemon. A
collector, such as an OpenTelemetry Collector, forwards records to a log
platform, such as Loki, where the supplied health rules, alert rules,
dashboards and runbooks use them. This page defines the record fields, the
statuses each record can carry, and how the supplied health rules turn records
into health.

Records describe operation, not workloads. They never carry attribution
verdicts, and they do not measure attribution accuracy.

This page defines the format and its rules. The code validates records and
derives health. With reporting turned on (refer to
[`[reporting]`](CONFIGURATION.md#reporting)), Blueprint writes each record of a
pass as one JSON line, to a file or to standard error, for the deployment's log
collector to pick up, and a `heartbeat` record every
`[reporting] heartbeat_seconds` while a pass runs. The
[reference monitoring setup](../deploy/observability/reference/README.md)
tails the `*.jsonl` record files in its records directory with an
OpenTelemetry Collector and sends the records to Loki. A deployment that does
not use the reference setup must supply its own collector. Where this page
says what the collector, the log platform or the supplied rules do, it states
what any collector and log platform must do.

The code is in `attribution_blueprint.operations`:

- `new_record` builds and validates a record.
- `validate_record` lists every way a record breaks the format.
- `safe_reason` builds a reason from a code and an exception, without the
  exception's message.
- `redact_text` masks credentials in text for a producer's own logs.
- `derive_health` assesses one check from its latest record.

## Facts and health

Producers report facts: a pass started, an evidence connector failed for one
workload attempt, an output acknowledged a write. The supplied health rules
derive health from those facts and the installation owner's expectations.
Producers never report health. Deadlines are part of each check's expectation.
The installation owner sets them in the expectations file of the monitoring
configuration (refer to
[Installation expectations](observability.md#installation-expectations)):
each check's reporting `deadline`, its stall threshold `stall_after` and its
`catch_up_after`, and the outputs and evidence sources that are required.
`nvidia-attribution-monitoring` renders that file into Prometheus and Loki
rules, so changing a deadline, the stall threshold or whether an output is
required needs no Blueprint release. `derive_health` is the reference
implementation of the supplied health rules and the oracle for their tests.
It ships in this package as `attribution_blueprint.operations.derive_health`.
Blueprint itself never calls it: deployed monitoring uses the rendered
Prometheus and Loki rules. `blueprint/tests/fixtures/operations/health_reference_cases.json` holds
reference cases: a latest record, an expectation, options and a time, with the
assessment that `derive_health` gives for them. A test of the supplied rules
replays each case and expects that assessment.

## Record fields

Every record has `schema_version`, `record_id`, `kind`, `installation_id`,
`component`, `source`, `status` and `observed_at`. Any record can also have
`path`, `environment`, `producer_id`, `collected_at`, `component_instance` and
`component_version`. Which other fields a record needs depends on its kind;
refer to [Fields by kind](#fields-by-kind).

| Field | Meaning |
| --- | --- |
| `schema_version` | Format version. Currently `"1"`. Refer to [Versioning and compatibility](#versioning-and-compatibility). |
| `record_id` | Unique record ID, set once when the record is built. A resend keeps it, so consumers drop duplicates. |
| `kind` | What was observed. Refer to [Record kinds](#record-kinds). |
| `installation_id` | Stable ID of one independently operated Attribution deployment, such as `example-slurm`. |
| `component` | The component the record describes: `blueprint`, `attribution_service` or `kubernetes_daemon` (the Pod placement recorder used with Kueue and KAI). The list is closed: `validate_record` rejects any other value. |
| `component_instance` | Operator-chosen name for one instance of the component, such as `service-a`. Never a URL. |
| `component_version` | Version the component reports. |
| `path` | Optional processing-path label from the deployment's configuration, such as `production` or `test`. It is metadata: Blueprint has no processing modes behind it. Records without a label are assessed together as unlabeled. There is no default, so an unlabeled pass is never reported as production. |
| `environment` | Optional deployment environment label from `[reporting] environment`, such as `production` or `staging`. It names where the installation runs, while `path` names a processing path within it. |
| `producer_id` | Optional ID of the producer instance that built the record, such as an ID the reporting process generates when it starts. A restart gets a new one. Blueprint generates one for each invocation and puts it on every record of that invocation's passes and Service probes. Read-back records do not carry it. `validate_record` accepts a record without it. |
| `source` | How the observation was made: `report` (Blueprint reported it), `probe` (monitoring checked something itself, such as with an HTTP availability check, a blackbox check or a read-back of a stored result) or `scrape` (monitoring read the component's metrics). `validate_record` accepts only `report` for every kind except two: a `delivery` is `report` or `probe`, and a `probe` record is `probe` or `scrape`. The records of a pass are `report`. Blueprint's read-back `delivery` records and its Service readiness `probe` records are `probe`. Blueprint writes no `scrape` records. |
| `config` | Name of the Blueprint configuration, normally the configuration file name without `.toml`. |
| `config_fingerprint` | On `pass_started`: a 12-character hash of the configuration's effective settings, without credentials. A new value marks a configuration change. |
| `pass_id` | Identifies one pass: Blueprint's processing of one configuration, from discovery to output. This format says pass, not run, because Blueprint already uses run for other things, such as a stored attribution result. `pass_id` is the only run ID that records carry: they do not name the ID of a stored attribution result, and a read-back finds a stored result by the record's `execution`. Every record of a pass carries the same `path` and `config`. |
| `seq` | Order of the record within its pass, starting at 0. A gap means records were lost. |
| `stage` | `discover`, `collect`, `attribute` or `output`: the current stage, or the stage that failed. |
| `execution` | The existing workload-attempt identity: `context_id`, and when known `scheduler`, `job_id`, `attempt_id` and `cluster`. Blueprint takes `cluster` from the context, or from `[reporting] cluster` when the context does not name one. No other execution-context field is allowed. |
| `connector` | The evidence connector, named by its configuration section: `log.<source>` or `metrics.<source>`, such as `log.applog`. |
| `evidence_source` | Evidence source the connector reads, such as `applog`, `syslog` or `node_metrics`. |
| `destination` | Name of the configured output: the `<name>` in `[output.<name>]`. |
| `window` | Discovery window the pass was asked to cover: `start` and `end`. |
| `timezone` | Time zone in which the launcher chose the window, as an Internet Assigned Numbers Authority (IANA) time zone name, such as `America/Los_Angeles`. The launcher is whatever starts Blueprint passes, such as a cron job, a systemd timer or a Kubernetes CronJob. |
| `selectors` | Explicit job selection the pass was given instead of, or with, a window: `ids`, a list of job IDs, and `nodelist`. |
| `status` | The observed outcome. Allowed values depend on `kind`. |
| `reason` | Why the record has its status: a documented `code` and optional allowlisted `details`. Never free text. Refer to [Reasons](#reasons). |
| `counts` | Named non-negative integers. Refer to [Counts](#counts). |
| `stage_ms` | Time spent in each stage, in milliseconds. |
| `duration_ms` | Time the observed operation took, in milliseconds. On `pass_finished`, it also tells the health rules when the pass started. |
| `observed_at` | When the fact happened, set by the producer. |
| `collected_at` | Set by the collector or the log platform: when it received the record, or, for a record that monitoring made itself, when it collected the observation. A value that a producer sends is ignored or overwritten, so it never counts as the collection time. |

Value formats:

- Labels (`installation_id`, `path`, `environment`, `config`,
  `config_fingerprint`, `connector`, `destination`, `component_instance`) use letters, digits, `.`, `_` and `-`, start with a
  letter or digit, and have at most 64 characters.
- `component_version` uses letters, digits, `.`, `+`, `_` and `-`, starts with
  a letter or digit, and has at most 64 characters, such as `1.2.3` or
  `1.2.3+build.7`.
- Identifiers copied from schedulers and producers (`record_id`,
  `producer_id`, `pass_id`, every `execution` field, each of `selectors.ids`
  and `selectors.nodelist`) are printable ASCII without spaces, at most 512
  characters. `selectors.ids` has 1 to 100 entries.
- Timestamps are UTC with exactly millisecond precision, such as
  `2026-11-10T08:00:00.000Z`, so they sort correctly as text.
- `timezone` has the form of an IANA time zone name, such as `UTC` or
  `America/Argentina/Buenos_Aires`, as listed in the
  [IANA time zone database](https://www.iana.org/time-zones). Records are not
  checked against a time zone database, so a producer with newer time zone
  data is never rejected.
- `evidence_source` and count names use lowercase letters, digits and `_`,
  start with a letter, and have at most 64 characters, such as `node_metrics`
  or `entries_dropped_unknown_node`.
- `reason.details.error_type` uses letters, digits, `_` and `.`, starts with a
  letter or `_`, and has at most 128 characters, such as `ServiceException`.
- Integers are between 0 and 2^53 - 1. `counts` and `stage_ms` have at most 32
  entries.
- No string is longer than 512 characters.
- A record is a plain JSON object that holds only objects, arrays, strings,
  numbers, booleans and null. Objects and arrays nest at most four deep,
  counting the record itself.

`validate_record` enforces every limit in this list, and `new_record` calls
it. Blueprint drops a record that breaks a limit and counts it in
`attribution.reporting.dropped`.

## Fields by kind

| Kind | Required | Optional |
| --- | --- | --- |
| `pass_started` | `pass_id`, `seq` | `config`, `config_fingerprint`, `window`, `timezone`, `selectors` |
| `heartbeat` | `pass_id`, `seq` | `config`, `stage`, `execution`, `counts` |
| `context_started` | `pass_id`, `seq`, `execution` | `config`, `stage` |
| `context_finished` | `pass_id`, `seq`, `execution` | `config`, `stage`, `stage_ms`, `duration_ms`, `reason` |
| `evidence` | `pass_id`, `seq`, `connector` | `config`, `execution`, `evidence_source`, `counts`, `duration_ms`, `reason` |
| `delivery` | `destination` | `config`, `pass_id`, `seq`, `execution`, `counts`, `duration_ms`, `reason` |
| `pass_finished` | `pass_id`, `seq` | `config`, `window`, `timezone`, `selectors`, `counts`, `stage`, `stage_ms`, `duration_ms`, `reason` |
| `probe` | None | `config`, `counts`, `duration_ms`, `reason` |

Two kinds have extra rules:

- A `delivery` that Blueprint reports (`source` `report`) also needs `pass_id`
  and `seq`. A monitoring read-back (`source` `probe`) needs `execution`.
- An `evidence` or reported `delivery` record without `execution` is a
  [pass summary](#pass-summaries) and needs `counts`.

## Record kinds

| Kind | Emitted when | Statuses |
| --- | --- | --- |
| `pass_started` | Before discovery starts. | `started` |
| `heartbeat` | Regularly during a pass. | `running` |
| `context_started` | Processing of one workload attempt begins. | `started` |
| `context_finished` | Processing of one workload attempt ends. | `attributed`, `failed`, `conflicted` |
| `evidence` | One evidence connector finished for one attempt, or as a pass summary. | `ok`, `partial`, `empty`, `truncated`, `collection_failed`, `not_sent`, `rejected`, `unavailable` |
| `delivery` | One output finished for one attempt, as a pass summary, or when monitoring read a result back. | `acknowledged`, `verified`, `failed`, `uncertain` |
| `pass_finished` | A pass ends, including when it fails, or a configuration never ran. | `succeeded`, `partial`, `failed`, `no_work`, `skipped` |
| `probe` | Monitoring checked a component, such as with an HTTP availability check or a metrics scrape. | `ok`, `failed`, `unreachable` |

The statuses mean:

- `context_finished`: `attributed` means a verdict reached at least one output,
  which is what Blueprint counts as a success. `failed` means it did not: with
  `stage` `attribute`, the session could not be created or the verdict
  request failed; with `stage` `output`, a verdict was obtained but no output
  accepted it. `conflicted` means another session already holds the attempt.
  An `attributed` record can carry `reason.code` `cleanup_failed`: the
  verdict stands, but the attempt's Attribution Service session could not be
  deleted.
- `pass_finished`: `succeeded` means discovery completed, at least one
  context was attributed, with its verdict accepted by at least one output,
  and none failed. Other contexts may have been held by another session
  already (a conflict); a pass in which every context conflicted is `failed`,
  as described below. A failure of one output shows in that output's
  delivery records, not in the pass status. `partial` means discovery
  completed and at least one context was attributed, but others failed
  (`reason.code` `contexts_failed`). `failed` means the pass raised an error,
  discovery did not complete (`stage` `discover`, `reason.code`
  `discovery_incomplete`), no context was attributed and at least one failed
  (`reason.code` `contexts_failed`), or a pass of a Slurm, Kueue or KAI
  configuration was given neither job IDs nor a time window, so it could not
  discover anything (`stage` `discover`, `reason.code` `not_configured`). A
  pass in which every attempted context conflicted is also `failed`, with
  `reason.code` `session_conflict`, because the command exits 1 for it.
  `no_work` means discovery completed
  and found nothing to attribute. For Slurm, `no_work` can also mean that
  `sacct` exited with a non-zero code, because the Slurm adapter then logs a
  warning and returns no execution contexts. It can also mean that the
  adapter skipped every row that `sacct` returned, such as rows without a
  `SLUID`. A `sacct` query that is still running after 60 seconds, or that
  cannot be started, makes the pass raise an error instead, so the pass is
  `failed`. `skipped` means the configuration never ran, because an earlier
  configuration in the same invocation failed. Only a `failed` pass makes the
  Blueprint command exit 1. A `partial` pass never does, although health
  rule 8 assesses it as `failed`. Neither
  does a `failed` pass with `reason.code` `not_configured`, because a pass
  given neither job IDs nor a time window is how a configuration is
  smoke-tested (refer to [Config Checks](CONFIGURATION.md#config-checks)).
  Nor does a pass interrupted with Ctrl-C, which is `failed` with
  `reason.code` `interrupted`: the command ends on the interrupt signal
  instead, which a shell reports as status 130. `--strict` checks the
  evidence of every verdict after every pass has finished, so with it the
  command can exit 1 after every pass has `succeeded`.
- `evidence`: what became of one connector's evidence for one attempt. An
  observation failed when it could not be validated or sent to the
  Attribution Service, and came back empty when the Service accepted none of
  its entries; `observations_failed` and `observations_empty` count them. A
  duplicate, an observation that the Service already held (HTTP 409), did
  neither: as in Blueprint, it counts as delivered, but none of its entries
  counts as accepted. When more than one status fits, the record has the most
  severe, in the order under [Pass summaries](#pass-summaries).
  - `ok`: the connector collected without an error, at least one entry was
    accepted, and no observation failed or came back empty. Dropped entries,
    whatever their reason, do not change this; `counts` give them by reason,
    so an alert rule that must catch heavy drops reads them.
  - `partial`: the connector reported that its collection was incomplete
    (`PartialCollectionError`), or some entries were accepted but some
    observations failed or came back empty.
  - `empty`: the connector returned no observations.
  - `truncated`: a query may have left entries of its window unread
    (`TruncatedCollectionError`), and `reason.code` is `truncated`. Loki
    reports it when a query reaches its page limit, or when a full page
    reaches the start of the window, even if another of its queries failed
    or could not run. `local_file` and `kubectl_logs` stop at their size
    limits without raising an error, so their records do not show the limit.
  - `collection_failed`: the connector raised an error other than an
    unreachable backend, so it returned no observations. `reason.code` gives
    the error's code, such as `missing_file`, `permission_denied` or
    `exception`.
  - `not_sent`: no entry was accepted, and at least one observation failed.
  - `rejected`: observations were sent, but none failed and no entry was
    accepted, such as when the Service dropped every entry or every
    observation was a duplicate. `counts` give any drop reasons.
  - `unavailable`: the connector raised an error because its backend could
    not be reached, timed out, or returned an HTTP 5xx or 429 status.
    `reason.code` gives the error's code, such as `timeout`,
    `connection_failed` or `http_error`. `local_file` returns no observations
    for a missing or unreadable file, which shows as `empty`.
- `delivery`: `acknowledged` means the output accepted the write, such as a
  Kafka broker acknowledgement. `verified` means the stored result was read
  back. `uncertain` means the outcome is unknown, such as after a timeout.
  Neither `acknowledged` nor `verified` means that a downstream consumer
  used the result: they say only that the output accepted it, or that a
  read-back found it stored.
- `probe`: `ok` and `failed` mean the component answered and reported itself
  healthy or unhealthy. `unreachable` means monitoring could not reach it,
  which is a collection error rather than a component failure.

A killed pass leaves a `pass_started` record without a `pass_finished` record,
and a killed attempt leaves a `context_started` record without a
`context_finished` record. That is how a log query lists unfinished work. A
pass cannot report its own end after it is killed, so the supplied rules never
wait for one.

## Reasons

A reason is a documented code and, optionally, details from a fixed list. No
part of a reason is free text, so it can never carry an exception message, a
log excerpt or a file path.

### Reason codes

`validate_record` accepts only the codes in this table. The name
`not_configured` is also a health state; the reason code and the state are
separate values.

| Code | Meaning |
| --- | --- |
| `exception` | An unexpected error. `details.error_type` names it. |
| `timeout` | An operation did not finish in time. |
| `connection_failed` | A connection could not be made or was lost. |
| `http_error` | A server answered with an HTTP error. `details.http_status` gives the status. |
| `invalid_response` | A response could not be read or did not have the expected form. |
| `not_configured` | A setting the operation needs is missing. |
| `interrupted` | The operation was stopped, such as by a signal or a shutdown. |
| `missing_file` | A configured file or directory does not exist. |
| `permission_denied` | The producer may not read a configured source. |
| `backend_unavailable` | An evidence backend, such as a log store or a metrics server, is not available. |
| `truncated` | A source returned only part of the data. |
| `no_observations` | A connector returned no observations. |
| `entries_dropped` | The Attribution Service accepted none of the entries. `counts` give the drop reasons. |
| `ingest_failed` | Observations could not be sent to the Attribution Service. |
| `discovery_incomplete` | Discovery did not complete, so the pass's set of jobs is unknown. |
| `contexts_failed` | At least one workload attempt failed. `counts` give the numbers. |
| `earlier_config_failed` | The configuration never ran because an earlier configuration in the same invocation failed. |
| `verdict_failed` | The Attribution Service did not return a verdict. |
| `no_output_accepted` | A verdict was obtained, but no output accepted it. |
| `session_conflict` | Another session already holds the workload attempt. |
| `cleanup_failed` | The attempt's Attribution Service session could not be deleted, so it stays on the Service until it expires. |
| `write_failed` | An output rejected or failed a write. |
| `flush_failed` | Buffered writes could not be flushed. |
| `close_failed` | An output could not be closed cleanly, so buffered writes may be lost. |
| `ack_timeout` | No acknowledgement arrived in time, so the outcome is uncertain. |
| `not_found` | A read-back did not find the result. |
| `mismatch` | A read-back found a different result. |
| `unhealthy` | A component answered and reported itself unhealthy. |
| `unreachable` | Monitoring could not reach a component. |

### Reason details

| Detail | Meaning |
| --- | --- |
| `error_type` | Exception class name, such as `HTTPError`. |
| `http_status` | HTTP status, from 100 to 599. |
| `errno` | Operating-system error number, from 1 to 65535, such as 2 for a missing file. |
| `operation` | What was being done: `discover`, `collect`, `ingest`, `attribute`, `write`, `flush`, `close`, `probe`, `read_back` or `report`. |
| `endpoint` | The remote endpoint as `scheme://host[:port]`, with no user information, path or query. |
| `attempts` | How many attempts were made. |

## Counts

Counts in `heartbeat` and `pass_finished` records are cumulative for the pass,
so a duplicate or late record never inflates them. Use these names:

| Records | Count names |
| --- | --- |
| `heartbeat`, `pass_finished` | `discovered`, `attempted`, `succeeded` (attempts that ended `attributed`), `failed`, `conflicted`, `finished` (all attempts that ended so far) |
| `evidence` for one attempt | `observations`, `observations_failed`, `observations_empty`, `entries_accepted`, `entries_dropped_<reason>` |
| `evidence` pass summary | `contexts_<status>`, such as `contexts_ok` and `contexts_collection_failed` |
| `delivery` pass summary | `acknowledged`, `failed`, `uncertain`: the number of attempts with each status |
| `delivery` monitoring read-back | `checked`: how many results were read back |

## Pass summaries

At the end of a pass, Blueprint reports one `evidence` record per connector and
one `delivery` record per output without `execution`. Each carries the most
severe status among the pass's attempts and the counts behind it:

- For an output: `failed`, then `uncertain`, then `acknowledged`.
- For a connector: `collection_failed`, `not_sent`, `unavailable`, `rejected`,
  `truncated`, `partial`, `empty`, then `ok`.

The supplied health rules assess an output or connector from its pass
summaries, not from single attempts, so a later success never hides an earlier
failure in the same pass.

## Health

The supplied health rules assess each check, such as "passes of the hourly
configuration on the `production` path" or "delivery to `db`", as one of six
states. Stalled is not one of them: it is a progress label, which
[Progress](#progress) describes. The check's expectation says what the installation
owner expects from it: whether it applies, whether it is enabled and required,
and its reporting deadline. Refer to [Expectations](#expectations).

| State | Meaning |
| --- | --- |
| `healthy` | A recent record shows success. |
| `failed` | A recent record shows failure, or a required check is not configured (rule 2). |
| `unknown` | No reliable information: the latest record cannot establish health, the check's records could not be collected, or the latest record's time is more than five minutes ahead of the time of the assessment (refer to rule 3). |
| `not_reporting` | The check missed its reporting deadline, including a check that never reported. |
| `not_configured` | An optional feature is disabled. |
| `not_applicable` | The check does not apply to this installation. |

Each check uses its own records, and only some of them decide its health:

- Pass checks use `pass_finished` records of one configuration, keyed by
  `installation_id`, `path` and `config`, other than `skipped` records: a
  configuration that never ran has not reported, so its check uses its latest
  pass that did run, and the supplied rules do the same. A configuration's
  `skipped` record never replaces another configuration's failure, and the next pass's
  `pass_started` or `heartbeat` record never replaces a failed pass.
- Output and connector checks use pass summaries of one processing path. A
  monitoring read-back is a separate verification check.
- Component checks use `probe` records. When the latest probe is
  `unreachable`, the rules assess the latest `ok` or `failed` probe with the
  reason as a collection error.

The caller of `derive_health` picks these records and passes the latest one
that may decide the check, with the check's expectation.

`derive_health` applies these rules in order:

1. A check that does not apply is `not_applicable`.
2. A disabled optional check is `not_configured`. A disabled required check is
   `failed`, because a required check without evidence can never appear healthy.
   Its explanation is "a required check is not configured".
3. A record whose `schema_version`, `kind` or `reason.code` is not documented
   on this page, or whose `status` is not documented for its kind, is
   `unknown`, with a fixed explanation. A record with an invalid time, or a
   time more than five minutes in the future, is also `unknown`. So is a
   check whose latest pass that found no work has a time more than five
   minutes in the future. The tolerance is `CLOCK_SKEW_TOLERANCE` in
   `operations/health.py`, five minutes. Blueprint does not check producer
   clocks against a time server. A producer clock that runs ahead is caught only while its record's
   time is more than five minutes ahead; after that, the record decides as
   usual. A clock that runs behind is not detected: its records look older
   than they are, so a check can become `not_reporting` early. Whichever rule
   decides, an assessment shows neither the status nor the time of a record
   with undocumented values or an invalid time.
4. A check is late when its deadline has passed since the latest of its
   record, the time it became expected (`expected_since`), and the latest pass
   that found no work (`idle_at`, for connector and output checks). With the
   expectation's `timezone`, the whole days of the deadline are calendar days
   on that zone's clocks, so a daylight-saving change moves the deadline with
   a launcher that starts passes at the same local time every day, or every
   few days. When the deadline counts from a `pass_finished` record whose
   `duration_ms` is at most the deadline, those days count from when the pass
   started, and `derive_health` then adds the pass's duration back as elapsed
   time, so a pass that runs while the clocks change keeps its schedule. The
   rest of the deadline, and every deadline shorter than a day, is elapsed
   time. So is the whole deadline without a `timezone`, or with a zone name
   that this system's time zone database does not know. A record's own
   `timezone` field never affects deadlines. A maintenance window pauses a
   check that is not yet late and restarts its deadline when the window ends;
   a check that was already late stays late. A window never makes a check due
   sooner than it would be without the window, as calendar days counted from
   the window's end could otherwise do near a daylight-saving change. Each
   window counts on its own, so an overlapping window never shortens the pause
   that another window gives.
5. With no record yet, a check is `unknown` if its records could not be
   collected, if it has no reporting deadline (such as an on-demand
   installation), or while it is not late: it is waiting for the first record.
   Once late, it is `not_reporting`. A check with a deadline but no
   `expected_since` and no pass that found no work has no time to count from,
   so it is late at once.
6. A late check with a record is `not_reporting`. The assessment keeps the last
   status and its time, and names any collection error, but never shows them
   as healthy.
7. If the check's records could not be collected, a fresh record gives
   `unknown`.
8. Otherwise the latest record decides. Success statuses (`succeeded`,
   `no_work`, `attributed`, `ok`, `acknowledged`, `verified`) are `healthy`.
   Failure statuses (`failed`, `partial` for a pass, `collection_failed`,
   `not_sent`, `unavailable`) are `failed`. Every other status, such as
   `uncertain` delivery, `partial`, `truncated`, `empty` or `rejected`
   evidence, a `skipped` pass or an `unreachable` probe, is `unknown`.
   `rejected` evidence is `unknown` whatever its drop reasons.

A pass that finds no work is `healthy`, however often it happens: an
installation with no new jobs is not broken.

### Expectations

`derive_health(latest, now, expectation)` assesses one check at the time
`now`, which must be timezone-aware. `latest` is the latest record that may
decide the check, or `None` before the first one. It must be a record that
passed `validate_record`: `derive_health` does not validate it again, which
keeps each assessment fast. Rule 3 still keeps a record whose
`schema_version`, `kind`, `status` or `reason.code` is not documented from
ever reading `healthy`. The caller supplies the check's expectation as an
`Expectation`:

| Field | Meaning |
| --- | --- |
| `applicable` | Whether the check applies to this installation. |
| `enabled` | Whether the feature that the check covers is enabled. |
| `required` | Whether the installation owner requires the check. |
| `deadline_seconds` | The longest time without a record before the check is late, as a positive whole number of seconds, or `None` for no deadline, such as for an on-demand installation. |
| `timezone` | Optional IANA time zone name of a launcher that starts passes at the same local time every day or every few days. Refer to rule 4. |
| `expected_since` | Optional time at which the check became expected, as a record timestamp. The deadline counts from it until a newer record arrives. |
| `maintenance` | Optional maintenance windows that have started, each with `start` and `end` record timestamps, ending after it starts. Refer to rule 4. |
| `note` | Optional text added to the explanation, such as a maintenance window or a retirement. For a check that does not apply, it is the whole explanation. |

`derive_health` also takes two optional keyword arguments:
`collection_error`, a short, safe description of why the caller could not
collect the check's records, and `idle_at`, the time of the latest pass that
found no work, for a connector or output check that such a pass keeps fresh.
Any `collection_error` string, even an empty one, means that the caller could
not collect; `None` means that it could.

`derive_health` raises `InvalidTimestampError` when `now` has no UTC offset.
It raises `InvalidExpectationError` when `applicable`, `enabled` or
`required` is missing or is not `True` or `False`, when `deadline_seconds` is
missing or is not `None` or a positive integer, when `expected_since` is
present and is not a record timestamp, when `maintenance` is present and is
not a list, or when a maintenance window is not an object with `start` and
`end` record timestamps that ends after it starts. An explicit `None` for
`expected_since` or `maintenance` is an error; leave the field out instead.
It raises them whichever rule would decide, so those mistakes are reported
rather than skipped. An unknown `timezone` is not an error: whole days then count as
elapsed time, as rule 4 says. An `idle_at` that is not a record timestamp is
ignored.

### Assessments

`derive_health` returns the check's assessment as an `Assessment`:

| Field | Meaning |
| --- | --- |
| `state` | The health state, one of the six under [Health](#health). |
| `explanation` | Why the check has its state, in words, such as `latest pass_finished is failed (contexts_failed)`. It names the reason code of a failure or an unreachable probe and any collection error, and ends with the expectation's `note`. For a check that does not apply, a `note` is the whole explanation. |
| `last_status` | The `status` of `latest`, or `None` without a record. It is also `None` for a record that rule 3 cannot read or whose time is not a valid timestamp. |
| `last_observed_at` | The `observed_at` time of `latest`, or `None` in the same cases as `last_status`. |

### Progress

Idle, catching up, current, stalled and recovering describe progress, not
health. `derive_health` does not derive them. The rules that
`nvidia-attribution-monitoring` renders from the expectations file record them
as `attribution:progress_state` series with a `state` label, each 1 while its
state holds, and dashboards show them beside health, never instead of it. The
rules read Blueprint's pass metrics, not records (refer to
[Observability](observability.md)):

- Idle (`idle`): the latest finished pass of the check found no work
  (`no_work`).
- Current or catching up (`current`, `catching_up`): from the discovery
  watermark, `attribution.discovery.watermark.timestamp`, the end of the last
  window that a pass discovered completely. A pass that fails discovery or
  raises an error, or that has no window, such as one given only job IDs,
  leaves the watermark unchanged. While the time since the watermark is at most the check's
  `catch_up_after`, which defaults to its `deadline`, the check is current;
  beyond it, the check is catching up and `AttributionDiscoveryBehind` fires.
  While a check is catching up, `AttributionFallingBehind` fires when the
  lowest discovery lag in the latest alert window is higher than in the
  window before it. An `on_demand` check has no `catch_up_after`, so it is
  neither.
- Stalled (`stalled`): the running pass has executions pending
  (`attribution.contexts.pending` above 0), and none has finished for longer
  than the check's `stall_after`, which defaults to 30 minutes. The time
  counts from the later of the last finished execution and the start of the
  pass, so a pass whose first execution never finishes is also stalled.
  `AttributionStalled` fires. A heartbeat shows that the process is alive, not
  that it makes progress, so heartbeats never clear this state.
- Hung: a pass that has run for longer than `stall_after`, has no pending
  executions and has finished none within `stall_after`, such as one that
  waits in discovery, fires `AttributionPassHung`. Hung is an alert, not a
  progress state.
- Recovering (`recovering`): the latest pass succeeded, or found no work,
  after a pass that failed or was partial, while the check is catching up or
  has executions pending.
- A killed pass sends nothing more. Its start is later than its last finish,
  so it can fire `AttributionPassHung`, and its pass check becomes
  `not_reporting` once the deadline passes without a `pass_finished` record.

The watermark says what discovery covered, not what was attributed: windows
that meet are not proof that every eligible job was attributed. With
`min_completeness` set, `AttributionCompletenessDrop` compares the executions
that were started with those that were attributed.

### Transitions

These examples assume a configuration that runs every hour, with a two-hour
reporting deadline, unless they say otherwise.

The table lists health states only. A stalled or hung pass, or a check that is
catching up, shows in the progress states and alerts under
[Progress](#progress), beside the health that this table gives.

| Situation | Latest record | Health |
| --- | --- | --- |
| The installation became active an hour ago and has not reported yet. | None | `unknown`: waiting for the first record |
| The installation has never reported, more than two hours after it became active. | None | `not_reporting` |
| The first pass finishes. | `pass_finished` `succeeded` | `healthy` |
| No pass finishes for more than two hours, such as when a pass hangs or is killed, or its records stop arriving. Heartbeats never decide a pass check. | The same record, now too old | `not_reporting`, last status `succeeded` |
| The next pass fails. | `pass_finished` `failed` | `failed`, with the reason code |
| The following pass succeeds. | `pass_finished` `succeeded` | `healthy`; the failed pass stays in history |
| An on-demand installation is idle for a week. | `pass_finished` `succeeded`, no deadline | `healthy` |
| Monitoring cannot reach the Service. | The latest `ok` probe, with a collection error | `unknown`, last status kept |
| A Kafka write times out. | `delivery` pass summary `uncertain` | `unknown` |
| One write to `db` fails and a later write in the same pass succeeds. | `delivery` pass summary `failed` | `failed` |
| Kafka acknowledges every write but `db` fails one. | One pass summary per output | `healthy` for Kafka, `failed` for `db` |
| An optional output is disabled. | None | `not_configured` |
| A required output is not configured. | None | `failed` |
| A Kubernetes check on a Slurm-only installation. | Any | `not_applicable` |
| A producer clock runs ten minutes ahead. | A record from the future | `unknown` for five minutes after the record is made; then the record decides as usual |
| Two Blueprint configurations in one installation label their passes `production` and `test`. The `test` pass succeeds while the `production` pass fails. | One `pass_finished` per path | `healthy` for `test`, `failed` for `production` |
| A planned maintenance window starts while the check is current. | The last pass, from before the window | Not late during the window; a full deadline after it ends |
| The installation is idle and its passes find no work. | `pass_finished` `no_work` | `healthy`; output and connector checks stay fresh |
| A daily pass at 03:30 Pacific time has the expectation `timezone` `America/Los_Angeles` and a deadline of one day plus a 10-minute grace period. Clocks go back overnight, so the next pass arrives 25 hours after the previous one. | The previous day's `pass_finished` | `healthy`: the deadline is one calendar day on Pacific clocks plus the grace period. In elapsed time, the check would be `not_reporting` for 50 minutes. |

## Identity and ordering

- `record_id` identifies a record. A producer sets it once, when the record is
  built, and keeps it when it resends the record, so consumers keep each
  record once however often it arrives.
- `producer_id` identifies the producer instance. A restarted producer gets a
  new one, which shows the restart.
- `pass_id` belongs to one producer instance. A restarted producer starts a new
  pass, so `seq` never goes backwards within a pass.
- `observed_at` comes from the producer's clock, so keep producer clocks
  synchronized.

Blueprint ships no query that applies the order below. `derive_health`
assesses whichever record its caller passes as the latest. The order relies on
producer clocks, and Blueprint does not check them.

A log query that picks the latest record of one check keeps one record per
`record_id`, then orders the check's records by `observed_at` capped at five
minutes after `collected_at`, the time the collector or log platform received
them, then, for records of the same pass (`pass_id`), by `seq`, then by
`record_id`. The latest record is the last in that order. `seq` counts within
one pass only, so it does not order records of different passes. Two records
of different passes with the same capped time have no defined order:
`record_id` is random, so it picks one of them consistently, but not
necessarily the newer one. While a producer's clock is at most five minutes
ahead of the clock that sets `collected_at`, a record from it that arrives
late or is resent never replaces a newer record from the same clock that has a
later capped time. With an equal capped time, a late record of the same pass
still never replaces a newer one, because `seq` orders them, but a late record
of another pass can, because `record_id` picks between them. A clock further
ahead cannot pin a check's state, because its records are ranked by when they
were received, and health shows `unknown` while the latest record's time is
more than five minutes in the future.

Ordering is only as good as producer clocks:

- Records from a clock more than five minutes ahead are ranked by arrival, so
  a late or resent older record from it can replace a newer one.
- A record from a clock that runs ahead by less than five minutes can replace
  a newer record from a correct clock.
- A producer whose clock runs behind ranks its newer records lower until its
  clock passes the older ones, for example after a restart on a host whose
  clock is wrong.

`producer_id` does not change the order.

## Mapping existing Blueprint results

Blueprint's existing results already hold most of these facts. The table below
is the mapping from those results to the records that Blueprint reports with
reporting turned on.

| Existing Blueprint result | Record |
| --- | --- |
| A pass starts, before discovery | `pass_started`, with the requested window, selectors and time zone. A pass given more than 100 job IDs leaves `selectors.ids` out of its records; `selectors` then holds only a single node list, or is left out. |
| At least one context succeeded and none failed; others may have conflicted | `pass_finished` `succeeded` |
| Some contexts succeeded and others failed | `pass_finished` `partial`, `reason.code` `contexts_failed` |
| No context succeeded and at least one failed | `pass_finished` `failed`, `reason.code` `contexts_failed` |
| Every attempted context conflicted | `pass_finished` `failed`, `reason.code` `session_conflict` |
| Discovery found nothing | `pass_finished` `no_work` |
| A pass of a Slurm, Kueue or KAI configuration given neither job IDs nor a time window | `pass_finished` `failed`, `stage` `discover`, `reason.code` `not_configured` |
| The pass raised an error | `pass_finished` `failed`, `reason.code` `exception`, or `missing_file` for a missing file |
| The pass was interrupted with Ctrl-C | `pass_finished` `failed`, `reason.code` `interrupted` |
| An execution was interrupted with Ctrl-C or SIGTERM | `context_finished` `failed` at the stage where it stopped, `reason.code` `interrupted`, before the `pass_finished` record |
| A configuration not run after an earlier one failed | `pass_finished` `skipped`, `reason.code` `earlier_config_failed` |
| A context whose verdict reached at least one output | `context_finished` `attributed` |
| A verdict that no output accepted | `context_finished` `failed`, `stage` `output`, `reason.code` `no_output_accepted` |
| A verdict request that raised, or a session that could not be created for a reason other than a conflict | `context_finished` `failed`, `stage` `attribute`, `reason.code` `verdict_failed` or the transport's code |
| An existing session for the attempt | `context_finished` `conflicted` |
| A session that could not be deleted after its verdict request | `context_finished` with its usual status and `reason.code` `cleanup_failed`, unless the attempt has a reason of its own, such as `verdict_failed`. The metric `attribution.connector.errors` with `connector` `attribution_service` and `operation` `delete_attributor` counts every such failure. |
| `ConnectorReport.status` `error` because the backend could not be reached, timed out, or returned an HTTP 5xx or 429 status | `evidence` `unavailable`, with the error's `reason.code` |
| `ConnectorReport.status` `error` for any other error | `evidence` `collection_failed`, with the error's `reason.code` |
| `ConnectorReport.status` `partial` (`PartialCollectionError`) | `evidence` `partial`, without a reason code. Of the connectors included with Blueprint, VictoriaLogs raises it when paging may have missed entries, when some of its queries or pages fail, when a query needs a template value that is not configured, or when rows cannot be read. Loki and PromQL raise it when at least one query answered and another query failed or needs a template value that is not configured; Loki raises `TruncatedCollectionError` instead when a query may also have left entries unread. The error does not say which. |
| `ConnectorReport.status` `partial` (`TruncatedCollectionError`) | `evidence` `truncated`, `reason.code` `truncated`. Loki raises it in place of `PartialCollectionError` when a query reaches its page limit or a full page reaches the start of the window, even if another query failed. |
| A collector that returned no observations | `evidence` `empty` |
| `IngestionReport.status` `ok`, `partial` | `evidence` `ok`, `partial` |
| `IngestionReport.status` `error`: no entry was accepted, and at least one observation could not be validated or sent | `evidence` `not_sent` |
| `IngestionReport.status` `empty` with `attempted` above 0: observations were sent, but none failed and no entry was accepted | `evidence` `rejected` |
| `IngestionReport` `attempted`, `failed`, `empty`, `accepted`, `dropped` | `counts` `observations`, `observations_failed`, `observations_empty`, `entries_accepted`, `entries_dropped_<reason>`. A duplicate counts only in `observations`. |
| A connector's `ConnectorReport` and `IngestionReport` for one attempt | One `evidence` record, with the most severe status that the rows above give it |
| An attempt that ends after collection but before its observations are sent, such as one that another session holds or whose session could not be created | No `evidence` record, and the evidence pass summaries do not count it. Its `context_finished` record says how it ended. |
| A write that returned or raised, per output | `delivery` `acknowledged` or `failed`; a Kafka timeout is `uncertain` |
| Kafka discovery that did not complete | `pass_finished` `failed`, `stage` `discover` |
| The command's exit code | No record of its own. [Record kinds](#record-kinds) says which `pass_finished` statuses go with which exit codes. |

## What records contain

`validate_record` enforces the format:

- Only the fields on this page are allowed, for the kinds listed in
  [Fields by kind](#fields-by-kind). There is no field for log lines,
  observation entries, verdicts, symptoms, job names, user names or file paths,
  and `execution` accepts only the identity fields.
- A reason is a documented code with details from a fixed list, each with a
  fixed format. No field holds an exception message, so a length limit is never
  what keeps log text out.
- No value or field name may contain credential-like text:
  - URLs with user information, and `user:password@` before a domain, an IPv4
    address, `localhost` or a `host:port`.
  - `Authorization` headers, and bearer and basic tokens.
  - `password=`-style pairs, including names such as `DB_PASSWORD`, `pass`
    and `auth`, and JSON keys, escaped or not. After `pass` or `auth`, a colon
    counts only before a space or a quote, so a name such as `team/auth:v2` is
    not taken for a pair.
  - Command-line arguments such as `--password X` and `-u user:password`.
  - Common token formats, and private keys, plain or base64-encoded.

  Text with URL-encoded characters is checked again once decoded. A Kubernetes
  job name, which is lowercase, is not mistaken for a key that starts the same
  way, such as `sk-`, `nvapi-` or `glpat-`, unless it has the form of a key:
  `sk-` or `sk-or-v1-` followed by exactly 32 or 64 hexadecimal digits, or a
  Slack prefix such as `xoxb-` followed by a number and a hyphen.

A producer must build each record with `new_record`, which validates it, before
it buffers, logs or sends the record. `safe_reason` builds a reason from an
exception without its message: it keeps the exception's class name and an
operating-system error number. For an error raised by the `requests` library,
it also keeps the HTTP status and the endpoint reduced to scheme, host and
port. For an error from another HTTP library, the producer passes the status
itself, and the reason names no endpoint. Blueprint calls the Attribution
Service through the generated API client, which uses another library: for an
error response it raises `ApiException` or a subclass, such as
`ServiceException` for a 5xx status, and the producer passes that exception's
`status` as `http_status`. The failed verdict request in the examples has such
a reason. `safe_reason` leaves out any detail that does not fit its format.
`redact_text` is for a producer's own logs: it masks credentials and query
strings and flattens text to one printable line of at most 200 characters. If
credential-like text survives masking, such as the rest of a value after a
mask, it replaces the whole message. Records never carry its output.

Redaction covers operational records, which `validate_record` keeps free of
credential-like text, and the warning that Blueprint logs when it drops
records, whose error text passes through `redact_text`. When operational
metrics, tracing or a read-back fail, their log lines name only the
exception's class. Redaction does not change attribution results, including
the reasons they carry, or Blueprint's other log lines, such as configuration
errors, which are the same as without reporting.

Some identifying information can still appear. `reason.details.endpoint` names
a host and a port. `execution.job_id` is the scheduler's own job ID: for Slurm,
the job ID that `sacct` reports, such as `4242`, `4242_7` for an array task or
`4242.0` for a job step; for Kueue and KAI, `namespace/name`, where the user
chooses the name. A Kafka context copies its `execution` fields, including
`cluster`, from its event, so they can hold any text that the event's producer
chose. `selectors.ids` lists job IDs, and `selectors.nodelist` names nodes.

## Example

An evidence connector cannot reach its backend for one workload attempt:

```json
{
  "schema_version": "1",
  "record_id": "0b4f1c3e9a6d4e0f8c2b5a7d1e3f9a04",
  "kind": "evidence",
  "installation_id": "example-slurm",
  "component": "blueprint",
  "path": "production",
  "source": "report",
  "status": "unavailable",
  "observed_at": "2026-11-10T08:01:10.250Z",
  "config": "hourly",
  "pass_id": "pass-20261110T080000Z-7d1e0c52-3a9f5c21",
  "seq": 42,
  "execution": {
    "context_id": "sluid-aaaa-4242",
    "scheduler": "slurm",
    "job_id": "4242",
    "attempt_id": "sluid-aaaa-4242",
    "cluster": "cluster-a"
  },
  "connector": "log.applog",
  "evidence_source": "applog",
  "duration_ms": 1240,
  "counts": {"observations": 0},
  "reason": {
    "code": "http_error",
    "details": {
      "error_type": "HTTPError",
      "http_status": 503,
      "operation": "collect",
      "endpoint": "https://logs.example.com"
    }
  }
}
```

More examples are in `blueprint/tests/fixtures/operations/example_records.json`
and `blueprint/tests/fixtures/operations/example_outcomes.json`. Together they
have an example of every status of every kind.
`example_outcomes.json` also follows four passes of one configuration: one
succeeds, one fails, one is interrupted and one is killed.

## Versioning and compatibility

The format is version `"1"`. This is how the current code treats a record
that it does not fully know:

- `validate_record` accepts only `schema_version` `"1"`. It rejects a record
  with a field, kind, status, source, component, stage, reason code or detail
  that this page does not document. That is what keeps free text and secrets
  out of records.
- Blueprint validates every record it builds, so it never writes such a
  record. The reference collector does not validate records: it forwards every
  JSON line it reads.
- `derive_health` gives `unknown` for a latest record whose `schema_version`,
  `kind`, `status` or `reason.code` is not documented, with a fixed
  explanation and none of the record's values. It does not skip the record:
  the check stays `unknown`, even past its deadline, until the caller passes
  a record that rule 3 can read.
- The supplied Loki alert rules select records by exact values of `kind`,
  `status`, `source` and other fields. A record with an unknown kind or status
  matches none of them, so it never fires an alert. They do not read
  `schema_version`.
- The read-back selects only `delivery` records with `source` `report` and
  `status` `acknowledged`, and ignores every other record. It does not read
  `schema_version`.

[SUPPORT.md](../../SUPPORT.md#interface-compatibility) says that Blueprint
offers no stable external interfaces, and that includes this format. A later
Blueprint release can add, remove or redefine fields and values.

- Because validators reject unknown fields and values, upgrade the supplied
  rules and dashboards, and anything else that validates records, before
  Blueprint whenever a release adds a field, kind, status, stage, reason code
  or detail, or a value of `component`, `source` or the `operation` detail.
- `evidence_source` is an open label, so a new evidence source needs no
  consumer change.
- A Blueprint release without reporting, or with reporting turned off, sends
  nothing, so the pass, connector and output checks of an installation that
  runs one are never `healthy`: checks with a reporting deadline become
  `not_reporting` once it passes, and checks without one, such as on-demand
  configurations, stay `unknown`.
- Reporting is optional: Blueprint never needs a monitoring stack to run, and
  a configuration without `[reporting]` works as it did before.

### Design choices

- `validate_record` is the authority on the record format. There is no
  separate JSON Schema: a schema could not state every rule that
  `validate_record` applies, such as the scan for credential-like text, and a
  second definition could drift from the code. Tests check the tables on this
  page against the code.
- One `schema_version` covers every kind; kinds have no versions of their
  own. `validate_record` accepts only version `"1"` and rejects unknown
  fields and values, and `derive_health` assesses a record whose
  `schema_version`, `kind`, `status` or `reason.code` it does not know as
  `unknown`.
- No code reads a version other than `"1"`: `validate_record` rejects it and
  `derive_health` assesses it as `unknown`.
- Records are plain JSON lines and do not depend on a transport: Blueprint
  writes them to a file or to standard error, and the deployment's collector
  forwards them. Blueprint does not wrap them in an envelope.
