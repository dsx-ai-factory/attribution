# Operational Status Records

An operational status record is one timestamped fact about how attribution
runs: a pass started, an evidence connector failed, an output acknowledged a
write, or monitoring checked a component. Records are plain JSON objects. A
record states a fact: it holds no health assessment and no attribution
verdict. Only a `pass_started` record identifies its pass, and no record says
which workload attempt, connector or output the fact is about.

This page defines the record format. Its values and code are in
`attribution_blueprint.operations`:

- `Kind`, `Component` and `SignalSource` name the kinds, components and
  sources.
- `STATUSES_BY_KIND` gives the statuses of each kind.
- `OperationalRecord` is the type of a record.
- `new_record` builds a record and validates it, and raises
  `InvalidRecordError` with the record's problems when it breaks the format.
  It takes the fields of the record's kind as keyword arguments: `pass_id`,
  `seq` and `config` for `pass_started`. It generates `schema_version` and
  `record_id`, and raises `InvalidRecordError` when it is given either. It
  uses the current time for `observed_at` and `report` for `source` unless it
  is given them. `path` has no default.
- `validate_record` returns the problems of a record, and an empty list for a
  valid one. A value that is not an object, or a record of an undocumented
  kind, gets that one problem only. Problems never quote a value, and quote a
  field name only when it has at most 64 printable ASCII characters and no
  credential-like text.
- `is_label` returns whether records accept a value as a label, and
  `LABEL_RULE` states that rule in words, for messages that reject a value.
- `utc_timestamp` formats a moment as a record timestamp.

Blueprint writes a `pass_started` record at the start of each pass when
`[reporting] installation_id` is set, as
[`[reporting]`](./CONFIGURATION.md#reporting) describes. It writes no other
kind of record.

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

Value formats:

- Labels (`installation_id`, `path`, `config`) use ASCII letters, digits,
  `.`, `_` and `-`, start with a letter or digit, and have at most 64
  characters.
- Identifiers (`record_id`, `pass_id`) are printable ASCII without spaces, at
  most 512 characters.
- Labels and identifiers must not contain credential-like text, and
  `validate_record` rejects one that does with a problem that names the field,
  not the value. Credential-like text is:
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
- `seq` is an integer from 0 to 9007199254740991 (2^53 - 1), the top of the
  integer range that RFC 8259 calls interoperable: a reader that reads
  numbers as doubles holds every integer up to it exactly. `true` and
  `false` are not integers.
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
| `pass_finished` | None | None |
| `probe` | None | None |

## How a record identifies what it describes

- `record_id` identifies the record, which is one event. It does not
  identify the pass or anything else that the event is about.
- `installation_id`, `component` and `path` say which deployment, component
  and processing path the record describes.
- A `pass_started` record also identifies its pass. A pass is one
  configuration processed once by one invocation of Blueprint, so an
  invocation with several configurations runs several passes.
  - `pass_id` is new for each pass. Blueprint makes it from a random UUID, as
    32 lowercase hexadecimal digits.
  - `seq` is the position of the record among the records of its pass, from
    `0`. It orders the records of one pass only, never the records of
    different passes. A gap in `seq` means that a record of the pass is
    missing. Blueprint writes one record for each pass, its `pass_started`
    record, with `seq` `0`.
  - `config` is the configuration's TOML file name without `.toml`, such as
    `hourly` for `hourly.toml`. It is absent when the pass runs without a
    configuration file, or when the name is not a label or contains
    credential-like text.
- Records of the other kinds have only the fields of every kind, so they do
  not say which pass, workload attempt, connector or output they are about.

A record whose `record_id` a consumer already has is a duplicate of it; keep
one. Records can arrive out of order: order the records of a pass by `seq`,
not by `observed_at`, which comes from each producer's own clock and does not
order records from different machines.

## Record kinds

| Kind | Describes | Statuses |
| --- | --- | --- |
| `pass_started` | A pass started. | `started` |
| `heartbeat` | A pass is still running. | `running` |
| `context_started` | Processing of a workload attempt began. | `started` |
| `context_finished` | Processing of a workload attempt ended. | `attributed`, `failed`, `conflicted` |
| `evidence` | An evidence connector finished. | `ok`, `partial`, `empty`, `truncated`, `collection_failed`, `not_sent`, `rejected`, `unavailable` |
| `delivery` | An output finished a write, or monitoring checked a stored result. | `acknowledged`, `verified`, `failed`, `uncertain` |
| `pass_finished` | A pass ended, including when it failed, or a configuration never ran. | `succeeded`, `partial`, `failed`, `no_work`, `skipped` |
| `probe` | Monitoring checked a component. | `ok`, `failed`, `unreachable` |

The statuses mean:

- `pass_started`:
  - `started`: a pass started.
- `heartbeat`:
  - `running`: a pass is still running.
- `context_started`:
  - `started`: processing of a workload attempt began.
- `context_finished`:
  - `attributed`: a verdict reached at least one output.
  - `failed`: no verdict reached an output, and no other session already
    existed for the workload attempt.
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
- `pass_finished`: a pass that raised an error is `failed`, whatever else fits.
  - `succeeded`: discovery completed, at least one workload attempt was
    attributed, and none failed.
  - `partial`: discovery completed and at least one workload attempt was
    attributed, but others failed.
  - `failed`: the pass raised an error, discovery did not complete, or it
    processed workload attempts and attributed none of them.
  - `no_work`: discovery completed and found nothing to attribute.
  - `skipped`: the configuration never ran.
- `probe`:
  - `ok`: the component answered and reported itself healthy.
  - `failed`: the component answered and reported itself unhealthy.
  - `unreachable`: monitoring could not reach the component.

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

## Versioning and compatibility

The format is version `"1"`. A record with another `schema_version`, or with
a field, kind, status, source or component that this page does not document,
is not in this format, and `validate_record` rejects it.

[SUPPORT.md](../../SUPPORT.md#interface-compatibility) says that Blueprint
offers no stable external interfaces, and that includes this format.
