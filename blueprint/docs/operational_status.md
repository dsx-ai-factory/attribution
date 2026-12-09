# Operational Status Records

An operational status record is one timestamped fact about how attribution
runs: a pass started, an evidence connector failed, an output acknowledged a
write, or monitoring checked a component. Records are plain JSON objects. A
record states a fact: it holds no health assessment and no attribution
verdict. `pass_started` and `pass_finished` records identify their pass, and
no record says which workload attempt, connector or output the fact is about.

This page defines the record format. Its values and code are in
`attribution_blueprint.operations`:

- `Kind`, `Component` and `SignalSource` name the kinds, components and
  sources.
- `Stage`, `Count` and `ReasonCode` name the stages, counts and reason codes,
  and `Reason` is the type of a reason.
- `STATUSES_BY_KIND` gives the statuses of each kind.
- `OperationalRecord` is the type of a record.
- `new_record` builds a record and validates it, and raises
  `InvalidRecordError` with the record's problems when it breaks the format.
  It generates `schema_version` and `record_id`, and takes every other field
  as a keyword argument. It raises `TypeError` when it is given
  `schema_version`, `record_id` or a keyword argument that is not a field. It
  uses the current time for `observed_at` and `report` for `source` unless it
  is given them, and leaves out an optional field that is `None`; a `None`
  count in `counts` is kept, as `null`. `path` has no default.
- `validate_record` returns the problems of a record, and an empty list for a
  valid one. A value that is not an object, or a record of an undocumented
  kind, gets that one problem only. Problems never quote a value, and quote a
  field name only when it has at most 64 printable ASCII characters and no
  credential-like text.
- `is_label` returns whether records accept a value as a label, and
  `LABEL_RULE` states that rule in words, for messages that reject a value.
- `utc_timestamp` formats a moment as a record timestamp.
- `error_reason` builds a reason with a code and an error's class name, never
  its message. It leaves the class name out when records do not accept it.

When `[reporting] installation_id` is set, as
[`[reporting]`](./CONFIGURATION.md#reporting) describes, Blueprint writes a
`pass_started` record at the start of each pass and a `pass_finished` record
when the pass ends. It writes no other kind of record.
[How Blueprint ends a pass](#how-blueprint-ends-a-pass) gives the
`pass_finished` record of each way that a pass ends.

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
| `stage` | A stage of a pass. Refer to [Stages](#stages), and to [How a pass ends](#how-a-pass-ends) for the stage of a `pass_finished` record. |
| `counts` | Counts of the executions of the pass, by name, each `null` when the producer could not measure it. Refer to [Counts](#counts). |
| `duration_ms` | Milliseconds from the start of the pass, which its `pass_started` record marks, to the fact that the record states. Measured with a monotonic clock, so a change of the wall clock does not change it. |
| `reason` | Why the record has its status: `code`, a [reason code](#reason-codes), and, for an error, `details`, whose `error_type` is the error's class name. A reason has no field for the error's message. |

Value formats:

- Labels (`installation_id`, `path`, `config`) use ASCII letters, digits,
  `.`, `_` and `-`, start with a letter or digit, and have at most 64
  characters.
- Identifiers (`record_id`, `pass_id`) are printable ASCII without spaces, at
  most 512 characters.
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
- `seq`, `duration_ms` and each measured count in `counts` are integers from
  0 to 9007199254740991 (2^53 - 1), the top of the integer range that
  RFC 8259 calls interoperable: a reader that reads numbers as doubles holds
  every integer up to it exactly. `true` and `false` are not integers.
- `counts` is an object that gives every [count](#counts), as an integer or
  `null`. `reason` has `code` and, optionally, `details`, and `details` has
  `error_type` only.
- Timestamps (`observed_at`) are UTC with exactly millisecond precision, in
  the form `YYYY-MM-DDTHH:MM:SS.mmmZ`, such as `2026-11-10T08:00:00.000Z`, so
  they sort correctly as text.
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
| `heartbeat` | None | None |
| `context_started` | None | None |
| `context_finished` | None | None |
| `evidence` | None | None |
| `delivery` | None | None |
| `pass_finished` | `pass_id`, `seq` | `config`, `stage`, `counts`, `duration_ms`, `reason` |
| `probe` | None | None |

## How a record identifies what it describes

- `record_id` identifies the record, which is one event. It does not
  identify the pass or anything else that the event is about.
- `installation_id` and `component` identify the producer: the deployment
  and the component that the record describes. `path` is optional metadata on
  the scope of the processing, such as `production` or `test`, and is not part
  of that identity.
- `pass_started` and `pass_finished` records also identify their pass. A pass
  is one configuration processed once by one invocation of Blueprint, so an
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
    `0` and its `pass_finished` record with `seq` `1`.
  - `config` is the configuration's TOML file name without `.toml`, such as
    `hourly` for `hourly.toml`. It is absent when the pass runs without a
    configuration file, or when the name is not a label or contains
    credential-like text.
- Records of the other kinds have only the fields of every kind, so they do
  not say which pass, workload attempt, connector or output they are about.

A record whose `record_id` a consumer already has is a duplicate of it; keep
one. Records can arrive out of order: order the records of a pass by `seq`,
not by `observed_at`.

## Record kinds

| Kind | Describes | Statuses |
| --- | --- | --- |
| `pass_started` | A pass started. | `started` |
| `heartbeat` | A pass is still running. | `running` |
| `context_started` | Processing of a workload attempt began. | `started` |
| `context_finished` | Processing of a workload attempt ended. | `attributed`, `failed`, `conflicted` |
| `evidence` | An evidence connector finished. | `ok`, `partial`, `empty`, `truncated`, `collection_failed`, `not_sent`, `rejected`, `unavailable` |
| `delivery` | An output finished a write, or monitoring checked a stored result. | `acknowledged`, `verified`, `failed`, `uncertain` |
| `pass_finished` | A pass ended, including when it failed, or a configuration never ran. | `succeeded`, `partial`, `failed`, `interrupted`, `no_work`, `skipped` |
| `probe` | Monitoring checked a component. | `ok`, `failed`, `unreachable` |

The statuses mean:

- `pass_started`:
  - `started`: a pass started.
- `heartbeat`:
  - `running`: a pass is still running.
- `context_started`:
  - `started`: processing of a workload attempt began.
- `context_finished`:
  - `attributed`: a valid result was obtained for the workload attempt,
    whether or not an output accepted it.
  - `failed`: processing ended without a valid result, and no other session
    already existed for the workload attempt.
  - `conflicted`: another session already existed for the workload attempt.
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

## Counts

Counts count executions only: the execution contexts that discovery returns.

| Count | Meaning |
| --- | --- |
| `discovered` | Executions that the pass's discovery returned. |
| `started` | Executions whose processing began. Each counts once. |
| `attributed` | Executions for which a valid result was obtained, whether or not an output accepted it. A failed training job can be attributed: counts describe attribution processing, not the job. |
| `succeeded` | Attributed executions whose result at least one output accepted. |
| `failed` | Executions whose processing ended without a valid result, other than conflicted ones. |
| `conflicted` | Executions whose processing stopped because another Attribution Service session already existed for the workload attempt. |

An execution counts in at most one of `attributed`, `failed` and
`conflicted`, once its processing ends. An execution still in processing when
the record is written, such as one that an interrupt stopped, counts in
`started` only. There is no `attempted` count.

## Unmeasured counts

A count that the producer could not measure is `null`, never `0`. For example,
when discovery failed or did not complete, the number of executions is
unknown, so `discovered` is `null`.

A record with `counts` gives every count, and `validate_record` rejects one
that leaves a count out. A `pass_finished` record without `counts`, such as
that of a `skipped` pass, has no counts.

## Reason codes

| Code | Meaning |
| --- | --- |
| `exception` | The pass raised an error that no other code names, or an exception other than an interrupt, such as `SystemExit`. |
| `missing_file` | A file that the pass needed does not exist, such as the `sacct` program. |
| `permission_denied` | The pass was not allowed to read or run something that it needed. |
| `timeout` | An operation that the pass waited on timed out. |
| `discovery_incomplete` | An execution context adapter reported that discovery did not complete. |
| `contexts_failed` | At least one execution counts in `failed`. |
| `no_output_accepted` | At least one valid result reached no output. |
| `session_conflict` | Every execution that the pass started conflicted with an existing session. |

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
It does not mean that the pass succeeded.

## How Blueprint ends a pass

Blueprint takes the counts of a `pass_finished` record from the run
statistics of the pass, the same statistics that decide the exit code of the
command. Discovery is complete unless an execution context adapter reports
that it did not complete, which the command also checks for its exit code.

| The pass | Status | Stage | Reason code | Counts | Exit code |
| --- | --- | --- | --- | --- | --- |
| Discovery completed and returned no executions, such as when no job matches the job IDs or time window, or, for Slurm, Kueue or KAI, when neither is set | `no_work` | None | None | Every count, all `0` | `0` |
| At least one result reached an output, every result reached an output, and no execution failed | `succeeded` | None | None | Every count | `0` |
| At least one result reached an output, and an execution failed or a result reached no output | `partial` | None | `contexts_failed` or `no_output_accepted` | Every count | `0` |
| Executions started, and no result reached an output | `failed` | None | `contexts_failed`, `no_output_accepted` or `session_conflict` | Every count | `1` |
| An execution context adapter reported that discovery did not complete | `failed` | `discover` | `discovery_incomplete` | `discovered` is unavailable | `1` |
| The pass raised an error, such as when discovery failed | `failed` | The stage reached: `discover` when discovery raised it | `missing_file`, `permission_denied`, `timeout` or `exception`, with the error's class name | `discovered` is unavailable when discovery raised the error or did not complete | `1` |
| `SystemExit`, or another exception that is neither an error nor an interrupt, ended the pass | `failed` | The stage reached | `exception`, with the exception's class name | `discovered` is unavailable when discovery had not returned or did not complete | The exception ends the command, as it does with reporting off |
| An interrupt that Python raises as `KeyboardInterrupt`, such as Ctrl-C, stopped the pass | `interrupted` | The stage reached | None | `discovered` is unavailable when discovery had not returned or did not complete | The interrupt ends the command, as it does with reporting off |
| SIGTERM or SIGKILL ended the process during the pass | No `pass_finished` record | | | | |

When more than one row fits, the row is chosen as
[How a pass ends](#how-a-pass-ends) says.

The status and the exit code are separate: a `partial` pass exits with `0`,
and with `--strict` the command also exits with `1` when a verdict has
incomplete evidence, even after every pass `succeeded`. In the
`Attribution complete: N/M execution contexts succeeded.` line that the
command logs after a pass whose discovery returned executions, `M` is the
number of executions that discovery returned, which is `discovered` when
discovery completed. With more than one configuration, when none fails and
their discovery returned executions, the command then logs one more such line
with the totals of its passes, which maps to no single pass.

Without job IDs or a time window, the Slurm, Kueue and KAI execution context
adapters run no `sacct` command and no Kubernetes API query: discovery returns
no executions, and the pass is `no_work`. That `no_work` says nothing about
the jobs of the cluster.

An interrupt stops the execution in processing, and so does any other
exception that the pass does not handle for each execution on its own, such
as an error raised while it builds the summary of a result, or `SystemExit`.
Its processing did not end, so it counts in `started` only, never in
`attributed` or `failed`.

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

An interrupt, such as Ctrl-C, stops the same pass while it attributes its
sixth execution. Discovery returned 10 executions: 4 results reached an
output, 1 execution failed, 1 was in processing and 4 were waiting:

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
  "seq": 1,
  "config": "hourly",
  "stage": "attribute",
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

## Versioning and compatibility

The format is version `"1"`. A record with another `schema_version`, or with
a field, kind, status, source or component that this page does not document,
is not in this format, and `validate_record` rejects it.

[SUPPORT.md](../../SUPPORT.md#interface-compatibility) says that Blueprint
offers no stable external interfaces, and that includes this format.
