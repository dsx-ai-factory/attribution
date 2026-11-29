# Alert: AttributionPassFailing

**Severity: page**

Source: Prometheus metrics.

## What the alert means

The latest finished pass of one configuration failed or was partial: its
latest `failed` or `partial` pass is newer than its latest `succeeded` or
`no_work` pass, or it has failed with no success in the last 7 days.

What the alert does not mean:

- A `skipped` pass is neither a failure nor a success, so it neither raises
  nor clears the alert.
- A failure of one output does not fail a pass while another output accepted
  the verdict. Output failures raise
  [required-output-failing](required-output-failing.md) instead.
- Empty evidence does not fail a pass.
- A pass that was given neither job IDs nor a time window, as in a smoke test
  of a Slurm, Kueue or KAI configuration, ends `failed` with reason
  `not_configured`, and this alert counts it.

## Parameters

| Parameter | Value |
| --- | --- |
| Source | Prometheus |
| Expression | `attribution:pass_last_failure:timestamp > attribution:pass_last_success:timestamp`, or a failure series without a success series, for each check in the expectations file. Failure is `status=~"failed\|partial"` and success is `status=~"succeeded\|no_work"` of `attribution_pass_last_finished_timestamp_seconds`. |
| Window | Gauges are read with `last_over_time(...[7d])`. |
| Evaluation interval (tier) | The tier's `interval`. With the default tiers, 1 minute for `M5` and 5 minutes otherwise. |
| Pending (`for`) | `(consecutive_checks - 1) × interval` of the tier. With the default tiers, 2 minutes (`M5`), 10 minutes (`M4`), 15 minutes (`M3`), 20 minutes (`M2`, `M1`, `M0`). A `tiers` entry in the expectations can change these values. |
| Labels | `severity="page"`, `installation`, `path` (when set), `config`, `owner`, `tier`. |
| Deduplication key | `attribution:<installation>:<path>:<config>:pass-failing` |
| Expectation fields | `checks[].config`, `checks[].path`, `tier`, `maintenance`, `retired`. |

## Steps

1. Read the latest pass outcomes and their reasons:

   ```logql
   {service_name="attribution-records"} | json | installation_id="<installation>" | config="<config>"
     | kind="pass_finished"
     | line_format "{{.observed_at}} {{.pass_id}} {{.status}} stage={{.stage}} reason={{.reason_code}} attempted={{.counts_attempted}} failed={{.counts_failed}} conflicted={{.counts_conflicted}}"
   ```

   The same outcomes are counted in the metrics:

   ```promql
   sum by (status, reason) (increase(attribution_passes_total{installation="<installation>", config="<config>"}[6h]))
   ```

2. Act on the reason code of the latest failed or partial pass:
   - `contexts_failed`: some executions failed. Go to step 3.
   - `discovery_incomplete` (`stage` `discover`): the pass could not list its
     jobs, such as when the scheduler query, the Kafka input or the Kubernetes
     daemon failed. Read the pass's Blueprint log. If the daemon is involved,
     check [daemon-not-ready](daemon-not-ready.md).
   - `session_conflict`: another session already holds every attempted
     execution. Check whether two launchers run the same configuration.
   - `not_configured`: the pass had neither job IDs nor a window. Fix the
     launcher so that it passes a window, or stop smoke tests from reporting
     with production `[reporting]` settings.
   - `interrupted`: the pass received `SIGTERM` or an interrupt, such as from
     a job time limit or a node drain.
   - `exception`, `missing_file`, `timeout`, `connection_failed`,
     `http_error`: read `reason_details_error_type`,
     `reason_details_http_status` and `reason_details_endpoint` on the record
     and the pass's Blueprint log.

3. For `contexts_failed`, group the failed executions of the pass by stage and
   reason:

   ```logql
   sum by (stage, reason_code) (count_over_time({service_name="attribution-records"} | json
     | installation_id="<installation>" | pass_id="<pass_id>" | kind="context_finished" | status="failed" [1d]))
   ```

   - `stage` `attribute` with `verdict_failed` or an HTTP status: the
     Attribution Service did not return verdicts.
   - `stage` `output` with `no_output_accepted`: no output accepted the
     verdict. Follow [required-output-failing](required-output-failing.md).

4. Fix what is within your control, such as the launcher, configuration or
   credentials, and run the configuration again.

5. Escalate to the owner of the Attribution Service for verdict failures and
   HTTP 5xx statuses, to the cluster administrator for scheduler or Kubernetes
   access failures, and to the output owner for output failures. Include the
   `pass_id`, the reason code and its details, and the time range.

## Confirm recovery

A later pass of the same check ends `succeeded` or `no_work`, so
`attribution:pass_last_success:timestamp` is newer than
`attribution:pass_last_failure:timestamp` for the check. The alert resolves at
the next evaluation.

## Maintenance and retired installations

During a maintenance window, the rule excludes the installation with
`unless on(installation) attribution:maintenance`. If the latest pass is still
a failure when the window ends, the alert fires after the pending period. A
retired installation never raises this alert.
