# Operational Status Records

An operational status record is one timestamped fact about how attribution
runs: a pass started, an evidence connector failed, an output acknowledged a
write, or monitoring checked a component. Records are plain JSON objects. A
record states a fact: it holds no health assessment and no attribution
verdict. The records that Blueprint writes identify their pass, and
`context_started` and `context_finished` records also the execution that they
describe. No record says which connector or output the fact is about.

This page defines the record format. Its values and code are in
`attribution_blueprint.operations`:

- `Kind`, `Component` and `SignalSource` name the kinds, components and
  sources.
- `Stage`, `Count` and `ReasonCode` name the stages, counts and reason codes,
  and `Reason` is the type of a reason. `SkippedEventReason` names the reasons
  in `skipped_events`.
- `STATUSES_BY_KIND` gives the statuses of each kind.
- `OperationalRecord` is the type of a record, and `ExecutionIdentity` the
  type of its `execution`.
- `new_record` builds a record and validates it, and raises
  `InvalidRecordError` with the record's problems when it breaks the format.
  It generates `schema_version` and `record_id`, and takes every other field
  as a keyword argument. It raises `TypeError` when it is given
  `schema_version`, `record_id` or a keyword argument that is not a field. It
  uses the current time for `observed_at` and `report` for `source` unless it
  is given them, and leaves out an optional field that is `None`; a `None`
  count in `counts` or `skipped_events` is kept, as `null`. `path` has no
  default.
- `validate_record` returns the problems of a record, and an empty list for a
  valid one. A value that is not an object, or a record of an undocumented
  kind, gets that one problem only. Problems never quote a value, and quote a
  field name only when it has at most 64 printable ASCII characters and no
  credential-like text.
- `is_label` and `is_identifier` return whether records accept a value as a
  label or as an identifier. `LABEL_RULE` states the label rule in words, for
  messages that reject a value.
- `utc_timestamp` formats a moment as a record timestamp.
- `error_reason` builds a reason with a code and an error's class name, never
  its message. It leaves the class name out when records do not accept it.

When `[reporting] installation_id` is set, as
[`[reporting]`](./CONFIGURATION.md#reporting) describes, Blueprint writes a
`pass_started` record at the start of each pass, `heartbeat` records while the
pass runs, a `context_started` record when processing of an execution begins
and a `context_finished` record when it ends, and a `pass_finished` record
when the pass ends. It writes no other kind of record.
[How Blueprint ends a pass](#how-blueprint-ends-a-pass) gives the
`pass_finished` record of each way that a pass ends,
[What execution records cover](#what-execution-records-cover) what the
execution records say, and [Liveness and progress](#liveness-and-progress)
what the heartbeats tell. With metrics on, Blueprint also counts each
`pass_finished` record in `attribution.passes`, labelled with its status,
reason code and stage, as [Pass metrics](./CONFIGURATION.md#pass-metrics)
describes.

## Record fields

The fields that a record requires and allows depend on its kind. Refer to
[Fields by kind](#fields-by-kind).

| Field | Meaning |
| --- | --- |
| `schema_version` | Format version. Currently `"1"`. Refer to [Versioning and compatibility](#versioning-and-compatibility). |
| `record_id` | Unique record ID. |
| `kind` | What was observed. Refer to [Record kinds](#record-kinds). |
| `installation_id` | Stable ID of one independently operated Attribution deployment, such as `example-slurm`. |
| `component` | The component the record describes: `blueprint`, `attribution_service` or `kubernetes_daemon` (the Pod placement recorder used with Kueue and KAI). |
| `path` | Optional processing-path label, such as `production` or `test`. It is metadata: Blueprint has no processing modes behind it. A record without it has no label, which does not mean `production`. |
| `source` | How the observation was made: `report` (the producer reported it), `probe` (monitoring checked something itself, such as with an HTTP availability check) or `scrape` (monitoring read the component's metrics). Every kind allows only `report`, except two: a `delivery` record is `report` or `probe`, and a `probe` record is `probe` or `scrape`. |
| `status` | The observed outcome. Allowed values depend on `kind`. |
| `observed_at` | When the fact happened, by the producer's clock. |
| `pass_id` | ID of the pass that the record describes. Refer to [How a record identifies what it describes](#how-a-record-identifies-what-it-describes). |
| `seq` | Position of the record among the records of its pass, from `0`. |
| `config` | Name of the configuration that the pass runs: its TOML file name without `.toml`. |
| `execution` | The identity of the execution that the record describes, as its execution context gives it. Refer to [How a record identifies what it describes](#how-a-record-identifies-what-it-describes). |
| `stage` | A stage of a pass. Refer to [Stages](#stages), to [Liveness and progress](#liveness-and-progress) for the stage of a `heartbeat` record, to [How a pass ends](#how-a-pass-ends) for the stage of a `pass_finished` record, and to [What execution records cover](#what-execution-records-cover) for the stage of a `context_finished` record. |
| `stage_ms` | Milliseconds spent in each stage, by name. Refer to [Stage durations](#stage-durations). |
| `progress_at` | When the pass last progressed, by the producer's clock. Refer to [Liveness and progress](#liveness-and-progress). |
| `counts` | Counts of the executions of the pass, by name, each `null` when the producer could not measure it. Refer to [Counts](#counts). |
| `skipped_events` | Counts of the events that the discovery of the pass read and did not return on purpose, by reason, each `null` when the producer could not measure it. Refer to [Skipped events](#skipped-events). |
| `duration_ms` | In a `pass_finished` record, milliseconds from the start of the pass, which its `pass_started` record marks, to its end. In a `context_finished` record, milliseconds from the start of processing of the execution, which its `context_started` record marks, to its end. Measured with a monotonic clock, so a change of the wall clock does not change it. |
| `reason` | Why the record has its status: `code`, a [reason code](#reason-codes), and, for an error, `details`, whose `error_type` is the error's class name. A reason has no field for the error's message. |

Value formats:

- Labels (`installation_id`, `path`, `config`) use ASCII letters, digits,
  `.`, `_` and `-`, start with a letter or digit, and have at most 64
  characters.
- Identifiers (`record_id`, `pass_id` and the values of `execution`) are
  printable ASCII without spaces, at most 512 characters.
- `error_type` is an ASCII Python class name: letters, digits and `_`, not
  starting with a digit, at most 128 characters.
- Labels, identifiers and `error_type` must not contain credential-like text,
  and `validate_record` rejects one that does with a problem that names the
  field, not the value. Credential-like text is:
  - A URL with an `@` after its scheme, such as one with user information,
    and `user:password@` before a domain, an IPv4 address, `localhost` or a
    `host:port`. Without a scheme, a password that holds `:` or `@` counts
    only after a user that starts with a letter or `_`, so a time such as
    `08:00:00` is not taken for user information.
  - `Authorization` headers, and bearer and basic tokens.
  - `password=`-style pairs, including names such as `DB_PASSWORD`, `pass`
    and `auth`, and JSON keys, escaped or not. `pass` and `auth` count only
    when no letter comes before them, so `bypass=true` and `oauth=enabled` are
    not pairs. A colon directly after `pass` or `auth` counts only before
    whitespace, a quote or a backslash, so a name such as `team/auth:v2` is not
    taken for a pair.
  - Command-line arguments such as `--password X` and `-u user:password`.
  - Common token formats, private keys, and base64-encoded PEM blocks, such as
    a certificate.

  Text with URL-encoded characters is checked again once decoded. A key that
  starts with `glpat-` counts only if it holds an uppercase letter, and one
  that starts with `sk-` or `nvapi-` only if it holds an uppercase letter and
  a digit, or is `sk-` or `sk-or-v1-` followed by exactly 32 or 64 lowercase
  hexadecimal digits, so a lowercase name such as `sk-research-east` is not
  taken for one.
- `seq`, `duration_ms`, each measured count in `counts` and `skipped_events`,
  and each value in `stage_ms` are integers from 0 to 9007199254740991
  (2^53 - 1), the top of the integer range that RFC 8259 calls interoperable:
  a reader that reads numbers as doubles holds every integer up to it exactly.
  `true` and `false` are not integers.
- `counts` is an object that gives every [count](#counts), and
  `skipped_events` one that gives every [skip reason](#skipped-events), each
  as an integer or `null`. `stage_ms` is an object whose names are
  [stages](#stages). `reason` has `code` and, optionally, `details`, and
  `details` has `error_type` only. `execution` has `context_id` and,
  optionally, `scheduler`, `job_id`, `attempt_id` and `cluster`.
- Timestamps (`observed_at`, `progress_at`) are UTC with exactly millisecond
  precision, in the form `YYYY-MM-DDTHH:MM:SS.mmmZ`, such as
  `2026-11-10T08:00:00.000Z`, so they sort correctly as text.
  `utc_timestamp` formats a moment this way, cutting any finer fraction of a
  second. It raises `InvalidTimestampError` for a moment without a UTC offset,
  or one outside the years 1 to 9999 in UTC.

## Fields by kind

A record has the fields of every kind and the fields of its own kind.
`validate_record` rejects a field that the kind does not allow, and reports
each required field that is missing.

| Kind | Required fields | Optional fields |
| --- | --- | --- |
| Every kind | `schema_version`, `record_id`, `kind`, `installation_id`, `component`, `source`, `status`, `observed_at` | `path` |
| `pass_started` | `pass_id`, `seq` | `config` |
| `heartbeat` | `pass_id`, `seq`, `stage` | `config`, `progress_at`, `counts`, `unavailable` |
| `context_started` | `pass_id`, `seq`, `execution` | `config` |
| `context_finished` | `pass_id`, `seq`, `execution`, `stage`, `stage_ms`, `duration_ms` | `config`, `reason` |
| `evidence` | None | None |
| `delivery` | None | None |
| `pass_finished` | `pass_id`, `seq` | `config`, `stage`, `stage_ms`, `counts`, `skipped_events`, `duration_ms`, `reason` |
| `probe` | None | None |

## How a record identifies what it describes

- `record_id` identifies the record, which is one event. It does not
  identify the pass or anything else that the event is about.
- `installation_id` and `component` identify the producer: the deployment
  and the component that the record describes. `path` is optional metadata on
  the scope of the processing, such as `production` or `test`, and is not part
  of that identity.
- `pass_started`, `heartbeat`, `context_started`, `context_finished` and
  `pass_finished` records also identify their pass. A pass is one
  configuration processed once by one invocation of Blueprint, so an
  invocation with several configurations runs several passes. A run of
  attribution, in the sense of one processing cycle with a start, an end and
  an outcome, is a pass, and [How a pass ends](#how-a-pass-ends) gives how it
  ends. No field links the passes of one invocation.
  - `pass_id` is new for each pass. Blueprint makes it from a random UUID, as
    32 lowercase hexadecimal digits.
  - `seq` is the position of the record among the records of its pass, from
    `0`. It orders the records of one pass only, never the records of
    different passes. A gap in `seq` means that a record of the pass is
    missing. Blueprint writes the `pass_started` record of a pass with `seq`
    `0`, and each later record of the pass, its heartbeats and execution
    records and then its `pass_finished` record, with the next `seq`. A pass
    whose configuration never ran has only its `pass_finished` record, with
    `seq` `0`.
  - `config` is the configuration's TOML file name without `.toml`, such as
    `hourly` for `hourly.toml`. It is absent when the pass runs without a
    configuration file, or when the name is not a label or contains
    credential-like text.
- `context_started` and `context_finished` records also identify their
  execution with `execution`, whose values are copied unchanged from the
  execution context:
  - `context_id` is the context's `id`, which every context has.
  - `scheduler`, `job_id`, `attempt_id` and `cluster` are the context's
    values of the same names, such as `slurm`, a Slurm job ID and its SLUID.
    Slurm, Kueue and KAI contexts have no `cluster`.

  Outputs build the identity of a stored result from the same context
  values, so the records of an execution can be joined to its result. An
  output can fill in a value that the context lacks, such as a `job_id` from
  `id`; the records leave that value out. A value that the context lacks, or
  that is not an identifier, is absent, not `null`. A context whose `id` is
  not an identifier gets neither record: both are dropped and counted, as any
  record that cannot be built.
- Records of the other kinds have only the fields of every kind, so they do
  not say which pass, execution, connector or output they are about.

A record whose `record_id` a consumer already has is a duplicate of it; keep
one. Records can arrive out of order: order the records of a pass by `seq`,
not by `observed_at`.

## Record kinds

| Kind | Describes | Statuses |
| --- | --- | --- |
| `pass_started` | A pass started. | `started` |
| `heartbeat` | A pass is still running. | `running` |
| `context_started` | Processing of an execution began. | `started` |
| `context_finished` | Processing of an execution ended. | `attributed`, `failed`, `conflicted` |
| `evidence` | An evidence connector finished. | `ok`, `partial`, `empty`, `truncated`, `collection_failed`, `not_sent`, `rejected`, `unavailable` |
| `delivery` | An output finished a write, or monitoring checked a stored result. | `acknowledged`, `verified`, `failed`, `uncertain` |
| `pass_finished` | A pass ended, including when it failed, or a configuration never ran. | `succeeded`, `partial`, `failed`, `interrupted`, `no_work`, `skipped` |
| `probe` | Monitoring checked a component. | `ok`, `failed`, `unreachable` |

The statuses mean:

- `pass_started`:
  - `started`: a pass started.
- `heartbeat`:
  - `running`: a pass is still running. A heartbeat shows that the pass is
    alive, not that it advanced: its `progress_at` says when the pass last
    advanced.
- `context_started`:
  - `started`: processing of an execution began.
- `context_finished`:
  [What execution records cover](#what-execution-records-cover) gives the
  meaning, stage and reason code of each status.
- `evidence`: when more than one status fits, the record has the first one in
  this list.
  - `collection_failed`: the connector raised an error that does not make the
    status `unavailable`.
  - `not_sent`: no entry was accepted, and at least one observation could not
    be validated or sent.
  - `unavailable`: the connector's backend could not be reached, timed out, or
    returned an HTTP 5xx or 429 status.
  - `rejected`: at least one observation was sent, and no entry was accepted.
  - `truncated`: a query may have left data in its time window unread.
  - `partial`: collection was incomplete, or the Attribution Service accepted
    entries from only some observations.
  - `empty`: the connector returned no observations.
  - `ok`: the connector collected without an error, and the Attribution
    Service accepted entries from every observation.
- `delivery`:
  - `acknowledged`: the output accepted the write.
  - `verified`: a read-back found the result stored.
  - `failed`: the output rejected the write, the write failed, or a read-back
    did not find the result stored.
  - `uncertain`: the outcome of the write is unknown, such as after a timeout.
- `pass_finished`: [How a pass ends](#how-a-pass-ends) gives the meaning,
  stage and reason code of each status.
- `probe`:
  - `ok`: the component answered and reported itself healthy.
  - `failed`: the component answered and reported itself unhealthy.
  - `unreachable`: monitoring could not reach the component.

## Stages

A pass discovers its executions, and then collects, attributes and outputs
each one in turn.

| Stage | Meaning |
| --- | --- |
| `discover` | Execution context adapters find the executions to process. |
| `collect` | Log and metric connectors collect evidence for one execution. |
| `attribute` | Starts when Blueprint opens the Attribution Service session for an execution, and covers sending its observations, getting the verdict and closing the session. |
| `output` | Blueprint writes the execution's result to each output. |

## Stage durations

`stage_ms` gives the milliseconds spent in each stage that was entered,
measured with a monotonic clock and rounded down. A stage that was not entered
is absent, and one entered for less than a millisecond is `0`. Each value is
rounded down on its own, so the values add up to `duration_ms`, or fall short
of it by less than one millisecond for each stage given.

- In a `context_finished` record, `stage_ms` covers that execution, from its
  `context_started` record to its end: `collect`, then `attribute` and
  `output` if it reached them.
- In a `pass_finished` record, `stage_ms` covers the whole pass, each moment
  in the stage that a heartbeat would report then, as
  [Liveness and progress](#liveness-and-progress) gives it: `discover` until
  the first execution starts, then the stages of the executions, and `output`
  while the pass closes its outputs, which can flush them. The pass closes its
  outputs after its last execution, even when it had none, but not when it
  stops during discovery, because discovery raised an exception, such as an
  error or an interrupt. A `skipped` record has no `stage_ms`.

Closing the outputs does not change the `stage` of a `pass_finished` record:
it stays the stage where the pass stopped. A `heartbeat` record written while
the outputs close has the stage `output`.

## Counts

Counts count executions only: the execution contexts that discovery returns.

| Count | Meaning |
| --- | --- |
| `discovered` | Executions that the pass's discovery returned. |
| `started` | Executions whose processing began. Each counts once. |
| `attributed` | Executions for which a valid result was obtained, whether or not an output accepted it. A failed training job can be attributed: counts describe attribution processing, not the job. |
| `succeeded` | Attributed executions whose result at least one output accepted. |
| `failed` | Executions whose processing ended without a valid result, other than conflicted ones. |
| `conflicted` | Executions whose processing stopped because another Attribution Service session already existed for the execution. |

An execution counts in at most one of `attributed`, `failed` and
`conflicted`, once its processing ends. An execution still in processing when
the record is written, such as one that an interrupt stopped, counts in
`started` only. There is no `attempted` count.

With metrics on, the
[progress metrics](./CONFIGURATION.md#progress-metrics) show these counts of
the running pass as of its last progress, and those of its `pass_finished`
record once it ends.

## Skipped events

`skipped_events` counts the events that the discovery of a pass read and did
not return on purpose, by reason. They are events, not executions: they are
not in `counts`, and they change neither the status of the pass nor the exit
code. Only the Kafka execution context adapter counts them. An adapter counts
them when it has a `last_discovery_stats` attribute, as the
`attribution_blueprint.reporting.SkipCountingAdapter` protocol describes. A
reason that it does not give as a count that records accept is `null`, as
[Unmeasured counts](#unmeasured-counts) says.

| Reason | Meaning |
| --- | --- |
| `filtered` | Events whose type `event_types` does not select. Counted only when `event_types` is set. |
| `malformed` | Events that are not a valid execution event, such as one that is not JSON, has no `source` or has invalid `data`. |
| `redeliveries` | Events, neither `filtered` nor `malformed`, whose `source` and `id` an earlier such event of the same discovery had. |
| `superseded` | Earlier events of a workload attempt that a later event of the same discovery replaced. |

[Signals that reporting reuses](./CONFIGURATION.md#signals-that-reporting-reuses)
compares these counts with the
[`attribution.kafka.consumer.skipped`](./CONFIGURATION.md#kafka-input-consumer-metrics)
metric. With metrics on,
[`attribution.discovery.skipped_events`](./CONFIGURATION.md#progress-metrics)
gives all four reasons for the last pass.

Items that other execution context adapters leave out of discovery are not
counted; one that can hide work makes discovery incomplete instead.

## Unmeasured counts

A count that the producer could not measure is `null`, never `0`. For example,
when discovery failed or did not complete, the number of executions is
unknown, so `discovered` is `null`.

A record with `counts` gives every count, and one with `skipped_events` every
skip reason, and `validate_record` rejects one that leaves a name out. A
`pass_finished` record without `counts`, such as that of a `skipped` pass, has
no counts.

`skipped_events` follows `discovered` in the `pass_finished` record: the
`pass_finished` record of a pass that reads Kafka gives each skip reason as
`null` when `discovered` is `null`, such as when discovery failed or did not
complete. It also gives a reason as `null` when an adapter that counts skipped
events leaves that reason out of its `last_discovery_stats` or gives it a count
that is not an integer from 0 to 2^53 - 1, such as `-1`, `True` or `False`, and
still gives the other reasons as their counts. When that `last_discovery_stats`
is not a mapping, every reason is `null`. A pass whose execution context adapter
counts no skipped events, such as Slurm, Kueue or KAI, has no `skipped_events`.

## Reason codes

| Code | Meaning |
| --- | --- |
| `exception` | The pass raised an error that no other code names. |
| `missing_file` | A file that the pass needed does not exist, such as the `sacct` program. |
| `permission_denied` | The pass was not allowed to read or run something that it needed. |
| `timeout` | An operation that the pass waited on timed out, raising Python's `TimeoutError` or `subprocess.TimeoutExpired`. |
| `discovery_incomplete` | An execution context adapter reported that discovery did not complete. |
| `contexts_failed` | At least one execution counts in `failed`. |
| `no_output_accepted` | At least one valid result reached no output. |
| `session_conflict` | Every execution that the pass started conflicted with an existing session. |
| `verdict_failed` | The Attribution Service gave no verdict for the execution, such as when the request for it failed. |

In a `context_finished` record, `exception`, `missing_file`,
`permission_denied` and `timeout` name an error that processing of the
execution raised.

## How a pass ends

| Status | Stage | Reason code | The pass |
| --- | --- | --- | --- |
| `no_work` | None | None | Discovery completed and returned no executions. |
| `succeeded` | None | None | Discovery completed. At least one result reached an output, no execution failed, and every result reached an output. Conflicted executions do not change this. |
| `partial` | None | `contexts_failed` | At least one result reached an output, and at least one execution failed. |
| `partial` | None | `no_output_accepted` | At least one result reached an output, no execution failed, and at least one result reached no output. |
| `failed` | None | `contexts_failed`, `no_output_accepted` or `session_conflict` | The pass started executions and no result reached an output. The code is chosen in the same order as for `partial`, and is `session_conflict` when every execution conflicted. |
| `failed` | `discover` | `discovery_incomplete` | Discovery did not complete, so the number of executions is unknown, even if the pass processed what discovery returned. |
| `failed` | The stage reached | `exception`, `missing_file`, `permission_denied` or `timeout` | The pass raised an error. With `discover` and a `null` `discovered`, discovery itself failed, so the number of executions is unknown. |
| `interrupted` | The stage reached | None | An interrupt, such as Ctrl-C, stopped the pass. Its counts are those of the moment it stopped. |
| `skipped` | None | None | The configuration never ran. |

When more than one row fits, an interrupted pass or one that raised an error
comes first, then incomplete discovery, then the counts.

A `pass_started` record without a `pass_finished` record of the same pass
says only that the pass started: the pass may still be running, or may have
ended without a `pass_finished` record, such as when its process was killed.
It does not mean that the pass succeeded. The heartbeats of the pass tell
these apart, as [Liveness and progress](#liveness-and-progress) explains.

## How Blueprint ends a pass

Blueprint takes the counts of a `pass_finished` record from the run
statistics of the pass, and counts discovery as complete unless an execution
context adapter reports that it did not complete. What ends the pass gives its
row of [How a pass ends](#how-a-pass-ends):

- The pass returns: the row that discovery and the counts give.
- An error: `failed`, with the reason code of the error's kind and its class
  name.
- `SystemExit`, or another exception that is neither an error nor an
  interrupt: `failed`, with `exception` and the exception's class name.
- An interrupt that Python raises as `KeyboardInterrupt`, such as Ctrl-C:
  `interrupted`.
- SIGTERM or SIGKILL: no `pass_finished` record.
- The configuration fails before its pass starts: no record (exit code `2`, or
  `1` with a traceback).
- An earlier configuration of the command failed: `skipped`, the only record
  of its pass.

Reporting does not change how the command ends: the exception or interrupt
still reaches it, and the exit code follows the
[CLI exit rules](../../docs/ARCHITECTURE.md#end-to-end-flow-for-one-workload),
not the status. Without job IDs or a time window, the Slurm, Kueue and KAI
adapters query nothing, so their pass is `no_work` whatever the jobs of the
cluster.

[`[reporting]`](./CONFIGURATION.md#reporting) says which configurations get a
`skipped` record. Blueprint writes them right after the configuration fails,
so a process killed before then leaves none. After an interrupt, the
configurations after the interrupted one get no record.

## What execution records cover

Blueprint writes a `context_started` record when processing of an execution
begins, and a `context_finished` record when it ends. The status of a
`context_finished` record says how processing ended, and `stage` gives the
stage that the execution had reached:

| Processing of the execution | Status | Stage | Reason code |
| --- | --- | --- | --- |
| Obtained a valid result, whether or not an output accepted it, and whatever the state of the job | `attributed` | `output` | None |
| Got no verdict from the Attribution Service | `failed` | `attribute` | `verdict_failed` |
| Stopped because another session already existed for the execution | `conflicted` | `attribute` | None |
| Raised an error | `failed` | The stage reached: `collect`, `attribute` or `output` | `exception`, `missing_file`, `permission_denied` or `timeout`, with the error's class name |

A `context_finished` record does not report these, and they do not change its
status:

- A collector that fails or collects partial evidence, and observations that
  the Attribution Service does not accept.
- An output that fails to write the result. The `succeeded` count of the pass
  says how many results reached an output.
- An Attribution Service session that Blueprint cannot delete. Blueprint
  logs a warning and, with
  [connector metrics](./CONFIGURATION.md#connector-metrics) on, counts the
  error in `attribution.connector.errors` with the `operation`
  `delete_attributor`.

Execution records also do not report an output that fails to close after the
last execution; Blueprint logs a warning.

An error that the pass does not handle for each execution on its own, such as
one raised while it builds the summary of a result, an interrupt such as
Ctrl-C, and SIGTERM or SIGKILL leave the execution in processing with its
`context_started` record and no `context_finished` record;
[How Blueprint ends a pass](#how-blueprint-ends-a-pass) gives the
`pass_finished` record of each.

## Liveness and progress

While a pass runs, Blueprint writes a `heartbeat` record every
[`heartbeat_seconds`](./CONFIGURATION.md#reporting), 60 seconds by default,
from the start of the pass until its `pass_finished` record, and one more when
discovery returns. No heartbeat of a pass follows its `pass_finished` record.

| Field | In a `heartbeat` record |
| --- | --- |
| `stage` | The stage of the pass when the heartbeat is written: `discover` until its first execution starts, then the stage of the execution in processing. After an execution ends, the stage that it ended in, until the next execution starts, and `output` while the pass closes its outputs. |
| `progress_at` | When the pass last progressed: discovery returned, an execution entered a stage, or an execution finished. Writing a heartbeat does not move it. |
| `counts`, `unavailable` | The counts of the pass when it last progressed, with the meanings and the unavailable rule of a `pass_finished` record: `discovered` is in `unavailable` when discovery did not complete. A heartbeat has no `skipped` and does not list it. |

Before discovery returns, the pass has not progressed, so a heartbeat has no
`progress_at`, lists `discovered` in `unavailable`, and has 0 for the other
counts.

Read the heartbeats of a pass against its `progress_at`:

- Heartbeats arrive and `progress_at` moves: the pass is running and
  advancing.
- Heartbeats arrive and `progress_at` stays the same: the pass is running and
  not advancing.
- The counts of the latest heartbeat give the work left when the pass last
  progressed: `discovered` − (`attributed` + `failed` + `conflicted`).
- Neither a `pass_finished` record nor a heartbeat arrives for well over
  `heartbeat_seconds`, plus the delay of your log collection: the process
  stopped without reporting how the pass ended, or it cannot report the pass,
  such as when its records cannot be written. It does not mean that the pass
  succeeded.

A process that SIGTERM or SIGKILL ends, or that stops with the loss of its
host, leaves the `pass_started` record and the heartbeats of its pass without
a `pass_finished` record.

### Runs that Blueprint cannot report

Blueprint writes no record for these runs, so it cannot report them:

- A cron or scrontab entry that did not run.
- A Kubernetes CronJob run that was skipped, such as under
  `concurrencyPolicy: Forbid`.
- A batch job that was cancelled before it ran.
- A configuration whose setting is invalid, or a command with an invalid
  argument, which stops with exit code 2 before the pass starts.

Detecting these needs a check outside Blueprint that expects the records of a
pass on a schedule.

## Examples

A pass of the configuration `hourly.toml` starts:

```json
{
  "schema_version": "1",
  "record_id": "5d2a8f0c7e1b4c3a9f6e2d1b8a7c4e05",
  "kind": "pass_started",
  "installation_id": "example-slurm",
  "component": "blueprint",
  "path": "production",
  "source": "report",
  "status": "started",
  "observed_at": "2026-11-10T08:00:00.000Z",
  "pass_id": "9c41e7b2d05f4a8e8b3f6a2c1d7e0f93",
  "seq": 0,
  "config": "hourly"
}
```

An evidence connector cannot reach its backend:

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
  "observed_at": "2026-11-10T08:01:10.250Z"
}
```

The third execution of the `hourly` pass ends without a verdict, after 8.12
seconds in `collect` and 4.18 seconds in `attribute`:

```json
{
  "schema_version": "1",
  "record_id": "a62d0f9e4b1c4e7d8f3a5c2b9e0d1f76",
  "kind": "context_finished",
  "installation_id": "example-slurm",
  "component": "blueprint",
  "path": "production",
  "source": "report",
  "status": "failed",
  "observed_at": "2026-11-10T08:00:52.300Z",
  "pass_id": "9c41e7b2d05f4a8e8b3f6a2c1d7e0f93",
  "seq": 7,
  "config": "hourly",
  "execution": {
    "context_id": "sluid-7f3a9c2e",
    "scheduler": "slurm",
    "job_id": "4242",
    "attempt_id": "sluid-7f3a9c2e"
  },
  "stage": "attribute",
  "stage_ms": {
    "collect": 8120,
    "attribute": 4180
  },
  "duration_ms": 12300,
  "reason": {
    "code": "verdict_failed"
  }
}
```

Three minutes after its start, the same pass is attributing its sixth
execution, which entered the `attribute` stage at `progress_at`. Discovery
returned 10 executions: 4 results reached an output, 1 execution failed, 1 is
in processing and 4 are waiting. Its `seq` is 15: before it, the pass wrote
`pass_started`, a heartbeat when discovery returned, one each minute, 6
`context_started` records and 5 `context_finished` records:

```json
{
  "schema_version": "1",
  "record_id": "3f8a1c6e2b9d4f07a5c4e1d2b3a6f890",
  "kind": "heartbeat",
  "installation_id": "example-slurm",
  "component": "blueprint",
  "path": "production",
  "source": "report",
  "status": "running",
  "observed_at": "2026-11-10T08:03:00.000Z",
  "pass_id": "9c41e7b2d05f4a8e8b3f6a2c1d7e0f93",
  "seq": 15,
  "config": "hourly",
  "stage": "attribute",
  "progress_at": "2026-11-10T08:02:41.125Z",
  "counts": {
    "discovered": 10,
    "started": 6,
    "attributed": 4,
    "succeeded": 4,
    "failed": 1,
    "conflicted": 0
  }
}
```

An interrupt, such as Ctrl-C, then stops the pass while it attributes the same
execution. The pass closes its outputs, and the execution gets no
`context_finished` record:

```json
{
  "schema_version": "1",
  "record_id": "7e3c9b1a4f2d4e8a9c6b0d5f1a2e3c47",
  "kind": "pass_finished",
  "installation_id": "example-slurm",
  "component": "blueprint",
  "path": "production",
  "source": "report",
  "status": "interrupted",
  "observed_at": "2026-11-10T08:03:20.500Z",
  "pass_id": "9c41e7b2d05f4a8e8b3f6a2c1d7e0f93",
  "seq": 16,
  "config": "hourly",
  "stage": "attribute",
  "stage_ms": {
    "discover": 1250,
    "collect": 98000,
    "attribute": 81000,
    "output": 20250
  },
  "counts": {
    "discovered": 10,
    "started": 6,
    "attributed": 4,
    "succeeded": 4,
    "failed": 1,
    "conflicted": 0
  },
  "duration_ms": 200500
}
```

A pass of the configuration `events.toml` reads a Kafka batch of 4 events: 3
of a type that `event_types` does not select, and 1 that is not valid. Its
discovery returns no executions:

```json
{
  "schema_version": "1",
  "record_id": "c81f0e6a2b9d4f7e8a3c5b1d0e6f2a98",
  "kind": "pass_finished",
  "installation_id": "example-kafka",
  "component": "blueprint",
  "path": "production",
  "source": "report",
  "status": "no_work",
  "observed_at": "2026-11-10T09:00:01.250Z",
  "pass_id": "4e7b2c9a1d5f4b3e9c8a6d2f0b1e7c35",
  "seq": 2,
  "config": "events",
  "counts": {
    "discovered": 0,
    "started": 0,
    "attributed": 0,
    "succeeded": 0,
    "failed": 0,
    "conflicted": 0
  },
  "skipped_events": {
    "filtered": 3,
    "malformed": 1,
    "redeliveries": 0,
    "superseded": 0
  },
  "stage_ms": {
    "discover": 1238,
    "output": 12
  },
  "duration_ms": 1250
}
```

## Versioning and compatibility

The format is version `"1"`. A record with another `schema_version`, or with
a field, kind, status, source or component that this page does not document,
is not in this format, and `validate_record` rejects it.

[SUPPORT.md](../../SUPPORT.md#interface-compatibility) says that Blueprint
offers no stable external interfaces, and that includes this format.
