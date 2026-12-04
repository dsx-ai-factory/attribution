# Operational Status Records

An operational status record is one timestamped fact about how attribution
runs: a pass started, an evidence connector failed, an output acknowledged a
write, or monitoring checked a component. Records are plain JSON objects. A
record states a fact: it holds no health assessment and no attribution
verdict. It does not say which pass, workload attempt, connector or output the
fact is about.

This page defines the record format. Its values and code are in
`attribution_blueprint.operations`:

- `Kind`, `Component` and `SignalSource` name the kinds, components and
  sources.
- `STATUSES_BY_KIND` gives the statuses of each kind.
- `OperationalRecord` is the type of a record.
- `new_record` builds a record and validates it, and raises
  `InvalidRecordError` with the record's problems when it breaks the format.
  It generates `schema_version` and `record_id`, and uses the current time
  for `observed_at` and `report` for `source` unless it is given them.
  `path` has no default.
- `validate_record` returns the problems of a record, and an empty list for a
  valid one. A value that is not an object, or a record of an undocumented
  kind, gets that one problem only. Problems never quote a value, and quote a
  field name only when it has at most 64 printable ASCII characters and no
  credential-like text.
- `utc_timestamp` formats a moment as a record timestamp.

## Record fields

Every record has `schema_version`, `record_id`, `kind`, `installation_id`,
`component`, `source`, `status` and `observed_at`. Any record can also have
`path`.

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

Value formats:

- Labels (`installation_id`, `path`) use ASCII letters, digits, `.`, `_` and
  `-`, start with a letter or digit, and have at most 64 characters.
- `record_id` is printable ASCII without spaces, at most 512 characters.
- Labels and `record_id` must not contain credential-like text, and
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
- Timestamps (`observed_at`) are UTC with exactly millisecond precision, in
  the form `YYYY-MM-DDTHH:MM:SS.mmmZ`, such as `2026-11-10T08:00:00.000Z`, so
  they sort correctly as text.
  `utc_timestamp` formats a moment this way, cutting any finer fraction of a
  second. It raises `InvalidTimestampError` for a moment without a UTC offset,
  or one outside the years 1 to 9999 in UTC.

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

## Example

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
