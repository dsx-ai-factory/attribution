{/*
SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
SPDX-License-Identifier: Apache-2.0
*/}

# Blueprint upgrade guide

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
`attribution.connector.query.truncations` metric; VictoriaLogs still does.
Loki now also counts `timestamp_tie`, which includes a full page that holds
only entries at the window start, and `request_error`.

## Kueue and KAI incomplete discovery

When the live Kubernetes API cannot be read and the Kueue or KAI adapter falls
back to retained history from the Kubernetes daemon, the adapter now sets
`discovery_incomplete`, as the Kafka adapter does. The command still
attributes what it found, then logs that execution-context discovery did not
complete cleanly and exits with code 1. Retained history can miss workloads
that were never recorded, so such a pass is not complete. A later pass that reads the live API clears the flag. A
lookup by ID that the API answers with its NotFound status for the deleted
Workload or PodGroup is not a failure: when retained history has that
object, the pass uses it and stays complete. A 404 that does not name the
object, such as for an API removed after discovery, still marks discovery
incomplete.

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
