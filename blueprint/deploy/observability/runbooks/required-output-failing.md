# Alert: AttributionRequiredOutputFailing

**Severity: page**

Source: Loki records.

## What the alert means

In the tier's window, at least one pass summary of a required output of an
installation had the status `failed` or `uncertain`. A pass summary is the
`delivery` record that Blueprint writes for each output at the end of a pass,
with `source` `report` and without `execution`. It carries the most severe
status among the pass's writes, so one failed write makes the summary fail.

- `failed`: the output rejected or failed a write, or buffered writes could
  not be flushed or the output could not be closed.
- `uncertain`: the outcome is unknown, such as a Kafka write whose
  acknowledgement did not arrive in time.

What the alert does not mean:

- It does not mean that the pass failed. A pass succeeds while another output
  accepted each verdict.
- An `acknowledged` write is not proof that the result can be found later;
  that is [read-back-failing](read-back-failing.md).
- Outputs not listed in `required_outputs` never raise it.

## Parameters

| Parameter | Value |
| --- | --- |
| Source | Loki ruler |
| Expression | `sum by (installation_id, destination) (count_over_time(<records> \| json \| installation_id="<installation>" \| kind="delivery" \| source="report" \| execution_context_id="" \| (destination="<output 1>" or destination="<output 2>" ...) \| status=~"failed\|uncertain" [<window>])) > 0` |
| Window | The tier's window: with the default tiers, 30 minutes (`M5`, `M4`), 1 hour (`M3`), 3 hours (`M2`, `M1`), 3 days (`M0`). |
| Evaluation interval (tier) | The tier's `interval`. With the default tiers, 1 minute for `M5` and 5 minutes otherwise. |
| Pending (`for`) | `(consecutive_checks - 1) × interval` of the tier. With the default tiers, 2 minutes (`M5`), 10 minutes (`M4`), 15 minutes (`M3`), 20 minutes (`M2`, `M1`, `M0`). A `tiers` entry in the expectations can change these values. |
| Labels | `severity="page"`, `installation`, `owner`, `installation_id`, `destination`; `alerts="ticket"` on the rule over the records of checks set to `alerts: ticket`, which Alertmanager routes to tickets. |
| Deduplication key | `attribution:<installation_id>:<destination>:required-output-failing` |
| Expectation fields | `required_outputs` (the `<name>` of `[output.<name>]`), `checks[].alerts`, `tier`, `retired`. Maintenance applies only through alert manager inhibition. |

## Steps

1. List the pass summaries of the output:

   ```logql
   {service_name="attribution-records"} | json | installation_id="<installation>" | kind="delivery"
     | source="report" | execution_context_id="" | destination="<output>"
     | line_format "{{.observed_at}} {{.config}} {{.pass_id}} {{.status}} ack={{.counts_acknowledged}} failed={{.counts_failed}} uncertain={{.counts_uncertain}} reason={{.reason_code}}"
   ```

2. Group the failing writes by reason:

   ```logql
   sum by (status, reason_code, reason_details_error_type) (count_over_time(
     {service_name="attribution-records"} | json | installation_id="<installation>" | kind="delivery"
     | destination="<output>" | execution_context_id!="" | status=~"failed|uncertain" [1h]))
   ```

   The metrics give the same picture per output:

   ```promql
   sum by (output, result) (increase(attribution_output_writes_total[1h]))
   ```

3. Act on the reason:
   - `write_failed`: the output rejected the write. For Kafka, check broker
     reachability, authentication and `max_message_bytes`, because an event
     above it fails. For SQLite, check the database path, free space and
     permissions.
   - `flush_failed` or `close_failed`: buffered writes could not be flushed
     when the output closed, so they may be lost.
   - `ack_timeout` (`uncertain`): the broker did not acknowledge in time.
     Check broker load and network latency.

4. Check the effect on results: when no output accepts a verdict, the
   execution ends `failed` with `no_output_accepted`, which also affects
   [pass-failing](pass-failing.md) and [completeness-drop](completeness-drop.md).

5. Escalate to the output owner, such as the database or broker
   administrator, with the output name, reason, error type, counts and time
   range.

## Confirm recovery

New pass summaries of the output show `acknowledged` with
`counts_failed` and `counts_uncertain` at `0`. The alert resolves when the
last failing summary leaves the tier's window.

## Maintenance and retired installations

The Loki rule cannot read `attribution:maintenance`. During a window, the
alert still fires unless your alert manager inhibits it with
`AttributionMaintenance` on the `installation` label; refer to
[maintenance](maintenance.md). No rule is rendered for a retired
installation.
