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

This change affects callers upgrading from versions where Loki and PromQL
returned observations as complete when a query failed or a Loki query stopped at
its page limit.

### Direct connector callers

`LokiConnector.collect()` and `PromQLMetricsConnector.collect()` now raise
`PartialCollectionError` when one configured query fails while another
returns, or when a template argument is missing, and keep the observations of
the queries that returned. A PromQL response whose API status is not `success`
counts as a failed query. `LokiConnector.collect()` raises
`TruncatedCollectionError`, a subclass of `PartialCollectionError`, when a
query reaches the page limit before the start of its window. Handle both as
the VictoriaLogs section above shows. If every attempted query fails, the
first error propagates, as before.

`PrometheusClient.query_range()` gains `raise_on_status`. It defaults to
`False`, which keeps the previous behavior of logging an API error status and
returning no series.

### Report consumers

The Blueprint orchestrator records these collections as `partial` in
`connector_reports`. Operational records and metrics show a page-limit stop as
`truncated`, and a backend that cannot be reached as `unavailable`.

## Kueue and KAI incomplete discovery

When the live Kubernetes API cannot be read and the Kueue or KAI adapter falls
back to retained history from the Kubernetes daemon, the adapter now sets
`discovery_incomplete`, as the Kafka adapter does. The pass still attributes
what it found, then ends as `failed` with reason `discovery_incomplete`, the
command exits with code 1, and the discovery watermark does not advance.
Retained history can miss workloads that were never recorded, so such a pass
is not complete. A later pass that reads the live API clears the flag. A
lookup by ID that returns 404 because the Workload or PodGroup was deleted is
not a failure: when retained history has that object, the pass uses it and
stays complete.

## Operational reporting

This version adds optional operational reporting: with it on, each pass
writes [operational status records](../blueprint/docs/operational_status.md)
for the deployment's log collector. It is off unless you turn it on. For its
settings, refer to
[`[reporting]`](../blueprint/docs/CONFIGURATION.md#reporting).

### Versions without reporting

A Blueprint version that predates reporting does not know its settings:

- A `[reporting]` section in a TOML configuration stops the command before
  any pass starts, with the message `unknown TOML key 'reporting'` and exit
  code 2.
- `NVAB_REPORTING_*` environment variables are ignored. Blueprint logs the
  warning `ignoring unknown env var <name>: no schema match` for each one, and
  the pass runs without reporting.

So upgrade Blueprint on every host that runs a configuration before you add
`[reporting]` to it, and remove the section before you roll back to such a
version. While hosts run different versions, setting reporting through the
environment variables keeps the older hosts running.

### Turn reporting on

1. Upgrade Blueprint on every host that runs the configuration.
2. Set `[reporting] installation_id`, or `NVAB_REPORTING_INSTALLATION_ID`, to
   the stable ID of the deployment, such as `example-slurm`. Reporting is on
   only with `installation_id` set. Any other reporting setting without it,
   or a value that is not valid, stops the command before the pass starts,
   with exit code 2.
3. Optionally set `path`, `environment`, `cluster`, `log_file` and
   `heartbeat_seconds`. Without `log_file`, records go to standard error.
4. Run a pass and confirm that the records file, or standard error, has a
   `pass_started` record and a `pass_finished` record for it.

### Turn reporting off

Remove the `[reporting]` section and the `NVAB_REPORTING_*` environment
variables. Blueprint then writes no records, does not probe the Attribution
Service for them, and leaves the `installation` label off its metrics.
Reporting never changes a pass: job selection, verdicts, outputs and exit
codes are the same with it on or off, so turning it off changes none of them.
Turning reporting off does not undo the other changes in this guide, which do
not depend on reporting.

Monitoring that expects records from the installation shows its checks as not
healthy while reporting is off. For the states they show, refer to
[Versioning and compatibility](../blueprint/docs/operational_status.md#versioning-and-compatibility).
