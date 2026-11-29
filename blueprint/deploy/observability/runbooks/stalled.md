# Alert: AttributionStalled

**Severity: page**

Source: Prometheus metrics.

## What the alert means

A pass of one configuration has discovered executions that are not finished,
and no execution has finished for longer than the check's stall threshold.
The alert value is the number of pending executions. The stall clock starts
at the later of the last finished execution and the start of the running
pass, so a pass whose first execution never finishes is stalled once it has
run longer than the threshold.

What the alert does not mean:

- A heartbeat is not progress. A process that is alive and sends `heartbeat`
  records can still be stalled; only a finished execution advances
  `attribution_last_progress_timestamp_seconds`.
- A slow but advancing pass is not stalled: each finished execution, whatever
  its outcome, resets the stall clock.

## Parameters

| Parameter | Value |
| --- | --- |
| Source | Prometheus |
| Expression | `attribution_contexts_pending > 0` and `time()` minus the later of `attribution_last_progress_timestamp_seconds` and `attribution:pass_last_start:timestamp` `> attribution:expected_stall_seconds`, matched on `installation`, `path` and `config`. |
| Window | None. The rule reads the current gauge values. |
| Evaluation interval (tier) | The tier's `interval`. With the default tiers, 1 minute for `M5` and 5 minutes otherwise. |
| Pending (`for`) | `(consecutive_checks - 1) × interval` of the tier. With the default tiers, 2 minutes (`M5`), 10 minutes (`M4`), 15 minutes (`M3`), 20 minutes (`M2`, `M1`, `M0`). A `tiers` entry in the expectations can change these values. |
| Labels | `severity="page"`, `installation`, `path` (when set), `config`, `owner`, `tier`. |
| Deduplication key | `attribution:<installation>:<path>:<config>:stalled` |
| Expectation fields | `checks[].stall_after` (default 30 minutes), `tier`, `maintenance`, `retired`. |

## Steps

1. Read the pending count and the time since the last finished execution:

   ```promql
   attribution_contexts_pending{installation="<installation>", config="<config>"}
   time() - attribution_last_progress_timestamp_seconds{installation="<installation>", config="<config>"}
   ```

2. Check whether a pass is still running and where it is:

   ```logql
   {service_name="attribution-records"} | json | installation_id="<installation>" | config="<config>"
     | kind=~"pass_started|heartbeat|pass_finished"
     | line_format "{{.observed_at}} {{.kind}} {{.pass_id}} stage={{.stage}} discovered={{.counts_discovered}} finished={{.counts_finished}}"
   ```

   - Heartbeats arrive and `counts_finished` does not grow: the pass is alive
     but stuck. The `stage` field names the stage. Go to step 3.
   - The pass has a `pass_finished` record: the pass ended before it finished
     every execution, such as after an error. Blueprint sets the pending gauge
     to `0` when a pass ends, so the alert resolves; follow
     [pass-failing](pass-failing.md) for that pass.
   - No record arrives at all: the pass was killed, or it runs but its
     records do not reach the log platform. Check the scheduler or Pod that
     runs it to learn whether the process still runs, and check whether
     `AttributionReportingDropped`, `AttributionCollectorDown`,
     `AttributionExportFailing` or `AttributionNotReporting` fires. If the
     process stopped, follow [not-reporting](not-reporting.md). If it runs, go
     to step 3.

3. Find the executions that started and did not finish in that pass:

   ```logql
   {service_name="attribution-records"} | json | installation_id="<installation>" | pass_id="<pass_id>"
     | kind=~"context_started|context_finished"
     | line_format "{{.observed_at}} {{.kind}} {{.execution_context_id}} stage={{.stage}}"
   ```

   An `execution_context_id` with `context_started` and no `context_finished`
   is the execution in progress.

4. Check the stage that does not advance:
   - `collect`: an evidence backend answers slowly. Compare request latency
     and errors per connector:

     ```promql
     histogram_quantile(0.95, sum by (connector, operation, le) (rate(attribution_connector_request_duration_seconds_bucket[15m])))
     sum by (connector, operation, error_type) (increase(attribution_connector_errors_total[15m]))
     ```

   - `attribute`: the Attribution Service does not answer. Check
     `AttributionComponentDown` for `attribution_service`.
   - `output`: an output does not accept writes. Check
     [required-output-failing](required-output-failing.md).

5. If the pass cannot advance, stop it with `SIGTERM`. Blueprint ends the pass
   as `failed` with reason `interrupted`, writes its records and metrics, and
   exits with code 143. The next pass starts the work again.

6. Escalate to the evidence backend owner for a stuck `collect` stage and to
   the Attribution Service owner for a stuck `attribute` stage. Include the
   `pass_id`, the stuck `execution_context_id` and the stage.

## Confirm recovery

An execution finishes, so `attribution_last_progress_timestamp_seconds`
advances, or `attribution_contexts_pending` returns to `0`. The series
`attribution:progress_state{state="stalled"}` for the check disappears.

## Maintenance and retired installations

During a maintenance window, the rule excludes the installation with
`unless on(installation) attribution:maintenance`. A retired installation
never raises this alert.
