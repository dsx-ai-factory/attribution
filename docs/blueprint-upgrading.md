{/*
SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
SPDX-License-Identifier: Apache-2.0
*/}

# Blueprint upgrade guide

## Local file APPLOG missing input reporting

This change affects callers upgrading from versions where `LocalFileLogConnector`
skipped a missing APPLOG path silently and returned what it found as a normal list.

### Direct connector callers

For APPLOG, `LocalFileLogConnector.collect()` raises when a configured path does
not exist:

- `MCAError`, naming the missing paths, when no other configured path exists and
  can be inspected and listed. Before, it returned an empty list.
- `PartialCollectionError` when another configured path exists and can be
  inspected and listed. The exception carries the observations read from that
  path, which may be an empty list, and a reason naming the missing paths. Retain
  both, as shown for VictoriaLogs below.

A path that cannot be inspected, such as one below a parent directory that denies
access or a symlink loop, still warns and is skipped. SYSLOG and HEALTH_CHECK
collection is unchanged. The Blueprint orchestrator handles both exceptions and
records the result automatically.

### Report consumers

For missing APPLOG input, the `LocalFileLogConnector` connector report now has
status `"error"` or `"partial"` instead of `"ok"`. For the conditions, refer to
[Local File APPLOG configuration](https://github.com/dsx-ai-factory/attribution/blob/main/blueprint/docs/CONFIGURATION.md#local-file-applog).

## VictoriaLogs partial collection reporting

This change affects callers upgrading from versions where VictoriaLogs returned
potentially incomplete observations as a normal list.

### Direct connector callers

`VictoriaLogsConnector.collect()` raises `PartialCollectionError` when collection
is incomplete. The exception carries the available `observations` and a reason.
Retain both, including when the observation list is empty:

```python
from attribution_blueprint.exceptions import PartialCollectionError

try:
    observations = connector.collect(context)
    collection_status, collection_reason = "ok", ""
except PartialCollectionError as error:
    observations = error.observations
    collection_status, collection_reason = "partial", str(error)
```

Submit the retained observations through your normal ingestion path and preserve
the partial status and reason in your coverage reporting. The Blueprint
orchestrator handles this exception and records the partial result automatically.
Complete collection still returns a list, including an empty list when no logs match.

### Report consumers

Consumers of `connector_reports` must accept `"partial"` alongside `"ok"` and
`"error"`. Available evidence does not establish complete coverage. For the
conditions that produce partial collection, refer to
[VictoriaLogs configuration](https://github.com/dsx-ai-factory/attribution/blob/main/blueprint/docs/CONFIGURATION.md#victorialogs-syslog-or-applog).

### Multiple queries and request failures

The connector attempts all configured queries after an HTTP error or timeout.
If another query returns a response, or earlier pages supplied evidence, collection
is partial and retains the available observations. A successful but empty query
counts as a response; a failure in another query still reports partial coverage.
If every attempted query fails without returning a response, the first request
exception propagates as an error. Reordering queries does not turn retained
evidence into a complete collection or prevent later queries from running.

A missing template argument while another query returns a response, malformed
response records, and rows with invalid `_time` or non-string `_msg` also
report partial coverage. Blank response lines are ignored. When no valid
entries remain, partial collection carries no observations.

## Loki and PromQL partial collection reporting

This change affects callers upgrading from versions where a Loki or PromQL
query skipped for a missing template argument, a PromQL error status in an HTTP
2xx response, and a Loki query that stopped at its page limit or window start
left the collection looking complete; where a failed request in one query
failed the whole collection and dropped what the other queries returned; and
where Loki paging skipped the remaining entries at the oldest timestamp of a
full page.

### Direct connector callers

`LokiConnector.collect()` and `PromQLMetricsConnector.collect()` now raise
`PartialCollectionError` when one configured query fails or a template
argument is missing while another query returns, and keep the observations of
the queries that returned. Only request failures count: a transport, HTTP or
JSON error (`RequestException`), which for Loki includes a response without a
result list (`InvalidJSONError`), and for PromQL an HTTP 2xx response without
usable success (`PromQLStatusError`): a status other than `success`, a body
that is not a JSON object, or a success without a result list. Prometheus
sends its `error` status with an HTTP 4xx or 5xx code, so such a response is an
HTTP error (`RequestException`). Any other exception propagates.

`LokiConnector.collect()` also raises `PartialCollectionError`, with the
reason in its message, when a query may have left entries unread:

- it reached the page limit;
- a full page shared one timestamp, so more entries at that timestamp may
  exist;
- a request after the first page failed. The pages already read are kept.

Loki's `end` is exclusive. The first request ends at the window end plus 1 ns,
so an entry at exactly the window end is read. Each next page ends at the
oldest timestamp read plus 1 ns, so entries that share that timestamp,
including entries at the window start, are read again instead of skipped, and
the repeated ones are merged. When a full page holds only entries at the newest
timestamp it could return, the query reports a tie, and the next page ends at
that timestamp; at the window start, the query stops. Handle the error as the
VictoriaLogs section above shows.

If every attempted query fails, the first error propagates. For a transport,
HTTP or JSON error that is as before. A Loki response without a result list
used to give no entries or raise `AttributeError` or `TypeError`; it now fails
its request as a JSON error does. A PromQL error status or a success without a
result list used to give no series; a body, or a `data` field of a success,
that was not a JSON object could instead raise `AttributeError`. It now raises
`PromQLStatusError` when every query fails that way.
`PromQLStatusError` derives from `BlueprintComponentError`, so
`except BlueprintComponentError` catches it and `except RuntimeError` does not.

`PrometheusClient.query_range()` gains `raise_on_status`. It defaults to
`False`, which keeps the previous behavior of logging an API error status and
returning no series. With `False`, and in `query()`, a body, or a `data` field
of a success, that is not a JSON object is now also logged and gives no series
instead of possibly raising `AttributeError`.

### Report consumers

The Blueprint orchestrator records these collections as `partial` in
`connector_reports`. Loki no longer counts a `window_start` truncation in the
`attribution.connector.query.truncations` metric.
Loki now also counts `timestamp_tie`, which includes a full page that holds
only entries at the window start, and `request_error`.

## Kueue, KAI and Slurm incomplete discovery

When the live Kubernetes API cannot be read and the Kueue or KAI adapter falls
back to retained history from the Kubernetes daemon, the adapter now sets
`discovery_incomplete`, as the Kafka adapter does. The KAI adapter also sets it
when the API forbids (HTTP 403) the lookup of a PodGroup's owner, or the Job
list for a JobSet owner; as before, that PodGroup is skipped or taken only from
retained history. A time-range pass reads every PodGroup in the namespace,
including PodGroups outside the window, so grant `get` access to each
supported owner kind used there, not only to the kinds you attribute. The command still
attributes what it found, then logs that execution-context discovery did not
complete cleanly and exits with code 1. Retained history can miss workloads
that were never recorded, so such a pass is not complete. A later pass without such a failure clears the flag. A
lookup by ID that the API answers with its NotFound status for the deleted
Workload or PodGroup is not a failure: when retained history has that
object, the pass uses it and stays complete.

A 404 that does not name the object, or a KAI PodGroup or owner kind matched
at more than one cached version, can come from Kubernetes API discovery that
the Blueprint cached before a CRD upgrade removed an API version. The Blueprint
now refreshes that discovery from the server and, if that succeeds, retries the
read once; a successful refresh happens at most once per configuration. KAI
PodGroups, and KAI owners whose `apiVersion` is no longer served, are then read
at a version that their API group serves. When a lookup by ID of a Workload or
PodGroup, or a KAI owner lookup, still gets such a 404, that Workload or
PodGroup is skipped or taken only from retained history, as before; the adapter
logs a warning that names the lookup and now marks discovery incomplete. If
discovery, even after a refresh, lists the kind at no version or at several, or
does not list `eca.kueue.workload_api_version`, the read fails with
`Kubernetes resource discovery failed for '<Kind>'`. Retained history is then
used where it exists and discovery is marked incomplete; the run fails when the
read has no retained history to fall back on, and for a KAI owner lookup. In
each of these cases, the command exits with code 1, and later configurations do
not run. For Kueue, set `eca.kueue.workload_api_version` to a version the
server serves.

When `sacct` exits with a non-zero code, the Slurm adapter now sets
`discovery_incomplete` too. It still logs a warning with the exit code and the
`sacct` error output and returns no execution contexts. The command then logs
that execution-context discovery did not complete cleanly and exits with
code 1. Before, it exited 0, as for a query that found no jobs. `sacct` exits
0 with no rows when nothing matches, so a non-zero exit means that `sacct`
could not run the accounting query, such as when `slurmdbd` cannot be reached,
or that the command line is not valid. A later discovery whose `sacct` query
succeeds and returns no rows that the adapter cannot read, as the next
paragraph describes, or a call to `discover()`, clears the flag. When discovery
is incomplete and found no execution contexts, the command no longer logs
`Attribution complete: 0 execution contexts discovered.` for any adapter.
When the command runs more than one configuration,
from a repeated `--config` or from `--configs`, the configurations after the
one whose `sacct` query failed do not run, as after any configuration that
exits 1.

When `sacct` returns rows that the Slurm adapter cannot read, such as a row
with an empty `SLUID` (Slurm before 25.11) or a time that is not ISO 8601,
discovery is now marked incomplete: the command attributes the rows it can
read, then exits with code 1. Before, these rows were skipped without changing
the exit code. One warning,
`sacct: skipped <n> row(s) that could not be read: ...`, replaces their
per-row warnings, and the warning for a row with no `Start` or `End` now says
`no Start or End`. The adapter now joins back a row that a newline in
`StdOut`, `StdErr` or the job name splits across lines, unless a `|` in those
fields keeps the lines from fitting. For each reason and what to do, refer to
[Some sacct rows cannot be read](https://github.com/dsx-ai-factory/attribution/blob/main/blueprint/docs/SCHEDULER_REQUIREMENTS.md#some-sacct-rows-cannot-be-read).

## Service rejections and ingestion report counts

This change affects callers upgrading from versions where a Service error on
an observation POST, other than a duplicate 409, raised `RuntimeError` with up
to 300 characters of the response body, and where `ingestion_reports` counted
Service rejections, transport errors and observations that failed validation
only in `failed`, with no separate counts.

### Direct connector callers

`AttributionConnector.ingest_observation()` raises `ObservationRejectedError`
when the Service answers with an HTTP 4xx status other than a duplicate 409.
Its `status` attribute holds that status, and its message names only the
status, for example `Service rejected the observation with HTTP 422`. It
derives from `BlueprintComponentError` and `RuntimeError`, so an existing
`except RuntimeError` still catches it, and it chains the original
`ApiException`, which holds the response body, as `__cause__`. Import it from
`attribution_blueprint.connectors.attribution`.

Any other Service error, such as an HTTP 5xx, still raises `RuntimeError`. Its
message is now `HTTP <status> <reason phrase>`, for example
`HTTP 500 Internal Server Error`. Neither message includes the response body,
which can echo the observation's content. A duplicate 409 still raises
`ObservationConflictError`.

### Report consumers

Each `ingestion_reports` entry has three more integer fields:

- `rejected`: observations the Service rejected with an HTTP 4xx status other
  than a duplicate 409;
- `duplicates`: observations the Service already held (HTTP 409);
- `invalid`: observations that failed validation in Blueprint and were never
  sent.

`rejected` and `invalid` are also counted in `failed`, so `failed` keeps its
value; `duplicates` is not. `status`, `attempted`, `failed`, `empty`,
`accepted`, `dropped` and `evidence_status` are computed as before. Results
stored by earlier versions lack the three fields, so read a missing field as
unknown, not as 0.

`reason` changes in three cases:

- A Service rejection gives `Service rejected the observation with HTTP <status>`,
  and any other HTTP error gives `HTTP <status> <reason phrase>`. Neither
  includes the response body.
- An invalid observation gives `observation failed validation and was not sent:`
  followed by each failed field and its error type, for example
  `body (string_type)`, instead of the validation message, which echoed the
  observation's content.
- `service accepted 0 entries` appears only when observations were sent. A
  connector that had no observations to send, including one whose collector
  failed, keeps `status` `empty` and now has an empty `reason`.

A warning is logged for every observation counted in `failed` and ends with
that observation's own failure text. `reason` keeps only the first failure's
text, truncated to 500 characters. When the Service answers an attributor
create, verdict read or delete with an HTTP error, the warning names only the
error class, status and reason phrase, for example
`get_attribution failed for ctx <id>: ServiceException HTTP 500 Internal Server Error`,
instead of including the response headers and body. Other errors, such as
transport errors, keep their text. For what each field means, refer to
[Missing signals and data gaps](https://github.com/dsx-ai-factory/attribution/blob/main/blueprint/ATTRIBUTION_GUIDE.md#missing-signals-and-data-gaps).

## Loki, PromQL and VictoriaLogs query sets where no template renders

This change affects callers upgrading from versions where a Loki, PromQL or
VictoriaLogs query set in which every template was skipped for a missing
argument was not reported as an error. VictoriaLogs raised
`PartialCollectionError` with no observations. Loki and PromQL did the same
after the
[partial collection reporting](#loki-and-promql-partial-collection-reporting)
change above, and returned an empty list before it. No query ran, so the cause
is the configuration, not partial evidence.

### Direct connector callers

`LokiConnector.collect()`, `PromQLMetricsConnector.collect()` and
`VictoriaLogsConnector.collect()` raise `MCAError` from
`attribution_blueprint.exceptions` when the template set is not empty and
every template is skipped because it has a named placeholder with no value,
such as a key missing from `query_kwargs`. For VictoriaLogs with
`cluster_from_context`, this includes a `{cluster}` placeholder when neither
`query_kwargs` nor the execution context has a cluster. No request is sent.
The message names the connector and each skipped template with its missing
argument, for example
`no loki query template rendered: query 0 is missing 'service_name'`.
`MCAError` is not a `PartialCollectionError`, so handle it where you handle
other collection errors.

This change leaves these cases as they are:

- A skipped template while another query returns a response still raises
  `PartialCollectionError` with the observations of the queries that returned.
- When a template is skipped and every query that rendered fails, the first
  request error still propagates.
- An empty template set, such as `queries = []` for a Loki or VictoriaLogs
  source with bundled templates, still runs no query and returns an empty
  list, so its report stays `"ok"`. That set asks for no query, so nothing is
  missing; a skipped template is a query that was asked for but could not run.
- `PromQLMetricsConnector.collect()` still returns an empty list for a
  context without nodes, before it renders any template.

### Report consumers

The Blueprint orchestrator records such a collection in `connector_reports`
with `status: "error"` and the `MCAError` message as the `reason`. It was
`"partial"`, or `"ok"` for Loki and PromQL before the partial collection
reporting change. The orchestrator logs a warning that the collector failed,
with the same message. `observation_count` stays `0`, and `evidence_status`,
`ingestion_reports` and the verdict do not change.

## VictoriaLogs window start reread

This change affects callers upgrading from versions where a VictoriaLogs query
whose full page reached the start of its window stopped there, and the
collection was `partial` because entries at that timestamp might not have fit
on the page.

VictoriaLogs' `end` is exclusive, so the next page now ends at the window start
plus 1 ns and reads the entries at that timestamp again; the repeated rows are
deduplicated. When nothing else is missing, `VictoriaLogsConnector.collect()`
returns the observations instead of raising `PartialCollectionError`, and the
Blueprint orchestrator records the collection as `ok` instead of `partial`.

When that next page is also full, it holds only entries at the window start, so
the query stops with a timestamp tie and the collection stays `partial`. When
the `max_pages` budget leaves no page for that reread, the query stops at the
page limit and the collection also stays `partial`. The
`attribution.connector.query.truncations` metric counts these as
`timestamp_tie` and `page_limit`, and no longer has a `window_start` reason.
`QueryTruncation` in `attribution_blueprint.telemetry` no longer has
`WINDOW_START`.

## Pod log cap validation in kubectl_logs

This change affects callers upgrading from versions where the `kubectl_logs`
log connector accepted a `max_bytes_per_pod` value that is not a positive
size:

- `0`, a TOML `false`, or a size string that rounds down to 0 bytes, such as
  `"0.5"`, kept each pod's whole log;
- a negative TOML integer `-N` dropped the first `N` bytes of each pod log;
- a TOML `true` kept only the last byte.

Any other value that is not a size, such as the TOML float `1.5`, the string
`16XB`, or `-1` set from the CLI or environment, stopped the command with a
Python traceback.

Each of these values is now a configuration error. The command exits with
code 2 and names the setting and the value, for example:

```text
nvidia-attribution-blueprint: error: log.applog.kubectl_logs.max_bytes_per_pod must be a positive byte count or size string such as 16MB, got 0
```

Set a positive cap, or remove the setting to keep the 16 MiB default.
Configuration cannot disable the cap.

### Python callers of build_config

`None` for `max_bytes_per_pod` in a settings mapping passed to `build_config`
disabled the cap. `build_config` now raises `MCAError` for it, as for the
values above, with a message that names the setting and the value. Remove the
key to keep the 16 MiB default, or set a positive cap.

### Direct connector callers

`KubectlLogsConnector` raises `ValueError` when `max_bytes_per_pod` is 0,
negative, or a size string that rounds down to 0 bytes, and `TypeError` when
it is a boolean. `None` still disables the cap.

## SQLite output failed writes

The SQLite output now rolls back a write that fails, then raises the error as
before. Before this change, a failed write could stay open in the output's
database transaction, and the next write to the same output then committed it
together with its own rows. A reader of the database could then find changes
from a write that had failed: the failed write's `execution_context` row,
inserted or updated, and also its `attribution_run` row when a failed commit
left the transaction open. Now the next write stores only its own rows. While a
failed write stayed open, it also held the database write lock until the
output's next successful write or close, so another writer to the same file,
such as another Blueprint process, could fail with `database is locked`. Now
the write releases the lock when it fails. The orchestrator still logs the failed write
and goes on to the next output, in the same order, and does not retry the
write.

## Kafka output uncertain delivery

Kafka output now raises `KafkaDeliveryUncertainError` when a delivery outcome
is unknown: no delivery report arrived within `delivery_timeout_seconds`, the
delivery report is the client's message timeout (`_MSG_TIMED_OUT`), or closing
the output left records pending. These cases used to raise `KafkaOutputError`,
and the message for a `_MSG_TIMED_OUT` report said that the delivery failed; it
now says that the delivery is uncertain. The new error is a subclass of
`KafkaOutputError`, so code that catches `KafkaOutputError` still catches it.
Code that compares the exact type, such as `type(error) is KafkaOutputError`,
no longer matches these cases. Other delivery report errors still raise
`KafkaOutputError`.

The `attribution.connector.errors` metric, and the
`attribution.connector.request.duration` samples of failed requests, for
connector `kafka` and operation `produce` now use `error.type`
`KafkaDeliveryUncertainError` instead of `KafkaOutputError` for a write that
gets no delivery report or a `_MSG_TIMED_OUT` report. Update queries and
alerts that match `KafkaOutputError` to include the new value. For details,
refer to
[Kafka delivery behavior](https://github.com/dsx-ai-factory/attribution/blob/main/blueprint/docs/output_schema.md#delivery-behavior).

## kubectl pod log read failures and capped output

This change affects callers upgrading from versions where
`KubectlLogsConnector.collect()` skipped a pod whose `kubectl logs` command
failed or timed out, including a pod already deleted, kept only the tail of a
pod's output over `max_bytes_per_pod`, and returned the logs it read as a
complete collection, or an empty list when no pod could be read.

### Direct connector callers

`KubectlLogsConnector.collect()` now raises `PartialCollectionError` when a
pod's output exceeds `max_bytes_per_pod`, or when a pod's command fails or
times out and another pod is read. The exception carries the observations of
the pods read; handle it as the VictoriaLogs section above shows. Import it
from `attribution_blueprint.exceptions`.

When every pod's command fails or times out, `collect()` raises one of the
exceptions below: the one that matches the cause of every pod, or
`KubectlLogsRuntimeError` when the pods' causes match different ones.

- `KubectlLogsPermissionError`: the Kubernetes API forbids the read, kubectl is
  not logged in to the server, or kubectl's credential plugin fails;
- `KubectlLogsConnectionError`: kubectl reports that it cannot connect to the
  API server, or the server answers `ServiceUnavailable` or `TooManyRequests`;
- `KubectlLogsTimeoutError`: the command times out;
- `KubectlLogsRuntimeError`: any other failure, such as `NotFound` for a
  deleted pod.

Each derives from `BlueprintComponentError` and from the Python built-in
exception at the end of its name, so `except BlueprintComponentError` catches
all four, and `except PermissionError`, for example, catches
`KubectlLogsPermissionError`. Import them from
`attribution_blueprint.connectors.logs.kubectl_logs`.

`PartialCollectionError` derives from `RuntimeError`, not from
`BlueprintComponentError`, so `except BlueprintComponentError` does not catch
it, and `except RuntimeError` does; catch it first. A `kubectl` program that is
missing or cannot be run still raises its `FileNotFoundError` or
`PermissionError` at the first pod, as before; neither is a
`BlueprintComponentError`. The messages count the pods for each cause and keep
at most the Kubernetes reason from kubectl's error text.

Every non-zero exit counts as a failed command, including `NotFound` for a
deleted pod, with one exception. With `previous = true`, a pod with a container
that has no previous terminated instance (without `container`, any of its
containers, including init and sidecar containers) counts as read with no logs,
so it adds no observation and no failure. It now logs an info line instead of a
warning. A context with no `pod_names` or no `namespace` still returns an empty
list without running a command. The warning that each failed command logs names
the pod and its cause, without the rest of kubectl's error text.

### Report consumers

The Blueprint orchestrator records these collections as `partial` or `error` in
`connector_reports`, with the message as `reason`. When the collection is
`partial`, a verdict whose `evidence_status` was `complete` before is now
`partial`. When it is `error`, `evidence_status` is the same as before. For the
causes the reason names, refer to
[Kubectl Pod Logs](https://github.com/dsx-ai-factory/attribution/blob/main/blueprint/docs/CONFIGURATION.md#kubectl-pod-logs).

## Execution context adapters declare discovery_incomplete

An execution context adapter registered outside Blueprint must set
`discovery_incomplete`: `True` when its last discovery did not complete
cleanly, otherwise `False`. Without it, `AttributionOrchestrator.analyze`
raises `AttributeError` as soon as discovery returns, before it processes any
execution, so no verdict is written. The command logs the error and exits
with code 1, and the configurations after it do not run. Before, such an
adapter counted as complete.

## Run statistics

`AttributionOrchestrator.last_run_stats` has three more keys: `started`,
`attributed` and `failed`, next to `attempted`, `succeeded` and
`conflicted`. Code that compares the whole dictionary must add them; code
that reads single keys is unaffected. `analyze` now sets every key to `0`,
and `last_run_summaries` to an empty list, when a pass starts. After a pass
that raised before discovery returned, they used to keep the values of the
pass before; now they are `0` and empty.

## Pass end metrics

`attribution.contexts.discovered` is now `-1` after a pass whose discovery did
not complete, where it had no value before. Queries that read it as a count,
such as a sum or a threshold, must leave out `-1`.

`attribution.pass.last_finished.timestamp` now also has the `reason` and
`stage` labels of the pass, as `attribution.passes` has. A configuration has
one series for each status, reason and stage that occurred, so a query that
expects one series per status must aggregate them, such as with
`max by (job, installation, config, status)`.

## Pass observers

An observer passed to `AttributionOrchestrator` must implement the three
methods of `PassObserver` in `attribution_blueprint.observer`:
`pass_started()`, `entered(stage: Stage)`, with `Stage` from
`attribution_blueprint.operations`, and
`pass_finished(stats: Mapping[str, int], *, discovery_complete: bool, error: BaseException | None = None)`.

## --connector errors that quoted a value

This change affects scripts and log searches that match the text of these
`--connector` errors. Each error still stops the command with exit code 2.

- A `--connector` key with no value or more than one value gives the number of
  values instead of quoting them:

  ```text
  nvidia-attribution-blueprint: error: --connector log.applog.loki.endpoint expects exactly one value; got 2
  ```

- A `--connector` token written as `key=value`, also in the place of an instance
  name, is shown without its value:
  `unknown --connector key 'installation_id=...' at reporting; give the value as the next token`.

A token that is not a key and has no `=` is still quoted, so that a mistyped key
shows in the error.

## PromQL link-state metrics

The two built-in link-down checks read raw samples using `/api/v1/query`.
The connector reports the counter increase as `metric_value` and
uses the scrape time for the 13-minute end-of-job cutoff. It does not carry
older changes forward to a later query tick. Emitted timestamps still use
whole seconds. Set `exclude_devices` in cluster configuration to skip
interfaces such as SR-IOV virtual functions by `device` label.

Existing `queries` overrides still use `/api/v1/query_range`. Remove the
link-down overrides to use the new checks. In Python, the two `TEMPLATES`
entries now pair a raw query with its processor. Pass the entries intact;
do not copy their query text into `queries`.
