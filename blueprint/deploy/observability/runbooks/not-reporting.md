# Alert: AttributionNotReporting

**Severity: page**

Source: Prometheus metrics.

## What the alert means

No pass of one configuration (`config`) of an installation finished within
the reporting deadline of its check. A pass counts as finished with the
outcome `succeeded`, `partial`, `failed` or `no_work`. A `skipped` pass does
not count: the configuration never ran, because an earlier configuration in
the same invocation failed. So a check whose passes are all skipped alerts
once its deadline passes. The alert also fires for a check that has never reported, because the expectations file
creates the check's deadline series whether or not any pass ran.

What the alert does not mean:

- It does not mean that a pass failed. A failed pass still reports; that is
  `AttributionPassFailing`.
- A heartbeat is not a finished pass. A pass that is still running, even one
  that sends `heartbeat` records, counts as not reporting once the deadline
  passes.
- It never fires for a check with `schedule: on_demand`, which has no deadline.

## Parameters

| Parameter | Value |
| --- | --- |
| Source | Prometheus |
| Expression | `time() - attribution:pass_last_report:timestamp` is greater than `attribution:expected_pass_deadline_seconds`, or the deadline series exists without any `attribution:pass_last_report:timestamp` series. `attribution:pass_last_report:timestamp` is the latest `attribution_pass_last_finished_timestamp_seconds` of any status except `skipped`. |
| Window | Gauges are read with `last_over_time(...[7d])`, so a pass older than 7 days counts as no report. |
| Evaluation interval (tier) | The tier's `interval`. With the default tiers, 1 minute for `M5` and 5 minutes otherwise. |
| Pending (`for`) | `(consecutive_checks - 1) × interval` of the tier. With the default tiers, 2 minutes (`M5`), 10 minutes (`M4`), 15 minutes (`M3`), 20 minutes (`M2`, `M1`, `M0`). A `tiers` entry in the expectations can change these values. |
| Labels | `severity="page"`, `installation`, `path` (when set), `config`, `owner`, `tier`. |
| Deduplication key | `attribution:<installation>:<path>:<config>:not-reporting` |
| Expectation fields | `checks[].deadline`, `checks[].schedule`, `checks[].config`, `checks[].path`, `tier`, `maintenance`, `retired`. |

## Steps

1. Check what Prometheus holds for the installation:

   ```promql
   max by (installation, path, config, status) (
     last_over_time(attribution_pass_last_finished_timestamp_seconds{installation="<installation>"}[7d]))
   ```

   - No series at all: the launcher never started a pass, the metrics do not
     reach Prometheus, or the passes carry no `installation` label. Check the
     launcher in step 3, then the metric path in step 4.
   - Series exist, but with a different `config` or `path` than the alert:
     the expectations file does not match the deployment. `config` is the
     configuration file name without `.toml`; `path` is `[reporting] path`.
     Correct the expectation or the configuration, then render the rules again.
   - Only the `status="skipped"` series is recent: the configuration is
     skipped because an earlier configuration in the same invocation fails.
     Fix that configuration first; its failure is in its own
     `AttributionPassFailing` alert or, with `alerts: none`, only on the
     dashboards.
   - The series matches, but its value is old: go to step 2.

2. Check the latest pass records in your log platform:

   ```logql
   {service_name="attribution-records"} | json | installation_id="<installation>" | config="<config>"
     | kind=~"pass_started|pass_finished|heartbeat"
     | line_format "{{.observed_at}} {{.kind}} {{.status}} {{.pass_id}} {{.reason_code}} finished={{.counts_finished}}"
   ```

   - A recent `pass_finished` record exists: the pass reported, but its
     metrics did not arrive. Go to step 4.
   - A `pass_started` record with recent `heartbeat` records and no
     `pass_finished`: the pass still runs longer than the deadline. If its
     heartbeat `counts_finished` does not grow, follow
     [stalled](stalled.md). Otherwise the deadline is shorter than a pass
     takes; refer to step 5.
   - A `pass_started` record with no later record: the pass was killed, such
     as with `SIGKILL`, by an out-of-memory kill or by losing its node, or its
     records stopped reaching the log platform. Check whether the process
     still runs, and whether `AttributionReportingDropped`,
     `AttributionCollectorDown` or `AttributionExportFailing` fires. A killed
     pass writes nothing more.
   - No `pass_started` record in the deadline: the launcher did not start a
     pass. Go to step 3.

3. Check the launcher that starts passes, such as a cron job, a systemd timer
   or a Kubernetes CronJob. Confirm that it is enabled and read its last exit
   codes: `2` is an invalid setting, `1` is a failed pass, `130` is an
   interrupt, and `143` is `SIGTERM`.

4. Check the metric path. A run that only serves
   `ATTRIBUTION_METRICS_ADDR` can end before a scrape; set
   `ATTRIBUTION_METRICS_OTLP_ENDPOINT` so that Blueprint pushes its metrics as
   it exits. Confirm that `[reporting] installation_id` is set, because it
   supplies the `installation` label. Check whether
   `AttributionCollectorDown` or `AttributionExportFailing` also fires.

5. If passes run on schedule but take longer than the deadline, raise
   `deadline` for the check and render the rules again.

6. Escalate to the cluster administrator when the launcher host, the
   scheduler or the node that runs Blueprint is unavailable, and to the owner
   of your collector or metrics backend when step 4 shows that the metric path
   fails.

## Confirm recovery

A new pass finishes and
`time() - attribution:pass_last_report:timestamp{installation="<installation>", config="<config>"}`
falls below the deadline. The alert resolves at the next evaluation.

## Maintenance and retired installations

During a maintenance window, the rule excludes the installation with
`unless on(installation) attribution:maintenance`. The rule does not restart
the deadline when the window ends: the deadline still counts from the last
pass that finished. If that pass is already older than the deadline when the
window ends, or the check has no report, the alert fires after the pending
period. A pass that finished shortly before a short window can still be within
its deadline, and the alert then stays clear until the deadline passes. Run a
pass at the end of the window to avoid the alert. A retired installation never
raises this alert.
