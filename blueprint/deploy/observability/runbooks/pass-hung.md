# Alert: AttributionPassHung

**Severity: page**

Source: Prometheus metrics.

## What the alert means

A pass of one configuration started and has run for longer than the check's
stall threshold without discovering its work or finishing an execution, and no
work is known to be pending. The alert value is the time the pass has run.

[stalled](stalled.md) covers a pass whose discovered executions do not
finish. This alert covers the time before that, and after it:

- The pass waits in discovery, such as on a scheduler query that does not
  return. `attribution_contexts_in_stage{stage="discover"}` is `1`.
- The pass finished every execution but does not end, such as while it closes
  or flushes an output.
- The process was killed with `SIGKILL`, so it never reported an end. The pass
  stays running in the rules until the next pass of the configuration starts
  and finishes.

What the alert does not mean:

- A heartbeat is not progress. A pass that sends `heartbeat` records can
  still be hung.
- A long pass that finishes executions is not hung: each finished execution
  resets the threshold.

## Parameters

| Parameter | Value |
| --- | --- |
| Source | Prometheus |
| Expression | `time() - max by (installation, path, config) (last_over_time(attribution_pass_last_started_timestamp_seconds[7d])) > attribution:expected_stall_seconds` while `attribution:pass_running_seconds` exists, unless `attribution_contexts_pending > 0` or an execution finished within the threshold, matched on `installation`, `path` and `config`. |
| Window | None. The rule reads the current gauge values. |
| Evaluation interval (tier) | The tier's `interval`. With the default tiers, 1 minute for `M5` and 5 minutes otherwise. |
| Pending (`for`) | `(consecutive_checks - 1) × interval` of the tier. With the default tiers, 2 minutes (`M5`), 10 minutes (`M4`), 15 minutes (`M3`), 20 minutes (`M2`, `M1`, `M0`). A `tiers` entry in the expectations can change these values. |
| Labels | `severity="page"`, `installation`, `path` (when set), `config`, `owner`, `tier`. |
| Deduplication key | `attribution:<installation>:<path>:<config>:pass-hung` |
| Expectation fields | `checks[].stall_after` (default 30 minutes), `tier`, `maintenance`, `retired`. |

## Steps

1. Find the stage the pass waits in and how long it has run:

   ```promql
   attribution:current_stage{installation="<installation>", config="<config>"}
   attribution:pass_running_seconds{installation="<installation>", config="<config>"}
   ```

   The Installation details dashboard shows both, with the pass on its
   timeline.

2. Check whether the process is alive:

   ```logql
   {service_name="attribution-records"} | json | installation_id="<installation>" | config="<config>"
     | kind=~"pass_started|heartbeat|pass_finished"
     | line_format "{{.observed_at}} {{.kind}} {{.pass_id}} stage={{.stage}}"
   ```

   - Heartbeats arrive: the process is alive and waits. Go to step 3.
   - No record after `pass_started`: the process was killed or its host
     stopped, or it runs but its records do not reach the log platform. Check
     the scheduler or Pod that runs it to learn whether the process still
     runs, and check whether `AttributionReportingDropped`,
     `AttributionCollectorDown` or `AttributionExportFailing` fires. If the
     process stopped, the next pass clears the alert when it finishes. If it
     runs, go to step 3.

3. A pass waiting in `discover` waits on its scheduler adapter. Check that the
   scheduler answers, such as `sacct` for Slurm or the Kubernetes API, and the
   connector errors:

   ```promql
   sum by (connector, operation, error_type) (increase(attribution_connector_errors_total[15m]))
   ```

4. A pass with no stage left waits while it closes an output. Check
   [required-output-failing](required-output-failing.md) and the close
   failures on the Delivery dashboard.

5. If the pass cannot advance, stop it with `SIGTERM`. Blueprint ends the pass
   as `failed` with reason `interrupted`, writes its records and metrics, and
   exits with code 143.

6. Escalate to the scheduler owner for a hung discovery and to the output
   owner for a hung close. Include the `pass_id`, the stage and the time the
   pass started.

## Confirm recovery

The pass finishes, or a later pass starts and finishes, so
`attribution:pass_running_seconds` for the check disappears.

## Maintenance and retired installations

During a maintenance window, the rule excludes the installation with
`unless on(installation) attribution:maintenance`. A retired installation
never raises this alert. While the monitoring path fails, the rule holds the
alert, because the gauges are stale; [collector-down](collector-down.md) or
[export-failing](export-failing.md) fires instead.
