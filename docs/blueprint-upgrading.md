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

Missing template arguments, malformed response records, and rows with invalid
`_time` or non-string `_msg` also report partial coverage. Blank response lines
are ignored. When no valid entries remain, partial collection carries no observations.

## Loki and PromQL partial collection reporting

This change affects callers upgrading from versions where a Loki or PromQL
query skipped for a missing template argument, a PromQL error status, and a Loki
query that stopped at its page limit or window start left the collection
looking complete; where a failed request in one query failed the whole
collection and dropped what the other queries returned; and where Loki paging
skipped the remaining entries at the oldest timestamp of a full page.

### Direct connector callers

`LokiConnector.collect()` and `PromQLMetricsConnector.collect()` now raise
`PartialCollectionError` when one configured query fails while another
returns, or when a template argument is missing, and keep the observations of
the queries that returned. Only request failures count: a transport, HTTP or
JSON error (`RequestException`), and for PromQL a response without usable
success (`PromQLStatusError`): a status other than `success`, a body that is
not a JSON object, or a success without a result list. Any other exception
propagates.

`LokiConnector.collect()` also raises `PartialCollectionError`, with the
reason in its message, when a query may have left entries unread:

- it reached the page limit;
- a full page reached the start of its window, even below the page limit,
  because entries with the oldest timestamp can be cut there;
- a full page shared one timestamp, so more entries at that timestamp may
  exist;
- a request after the first page failed. The pages already read are kept.

Loki's `end` is exclusive, so Loki paging now works as VictoriaLogs paging
does. The first request ends at the window end plus 1 ns, so an entry at
exactly the window end is read. Each next page ends at the oldest timestamp
read plus 1 ns, so entries that share that timestamp are read again instead of
skipped, and the repeated ones are merged. When a full page holds only entries
at the newest timestamp it could return, the next page ends at that timestamp
and the query reports a tie. Handle the error as the VictoriaLogs section above shows.

If every attempted query fails, the first error propagates. For a transport,
HTTP or JSON error that is as before. A PromQL error status or a success
without a result list used to be logged and give no series; it now raises
`PromQLStatusError` when every query fails that way.

`PrometheusClient.query_range()` gains `raise_on_status`. It defaults to
`False`, which keeps the previous behavior of logging an API error status and
returning no series.

### Report consumers

The Blueprint orchestrator records these collections as `partial` in
`connector_reports`.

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
