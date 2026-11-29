# Alert: AttributionCollectorDown

**Severity: page**

Source: Prometheus metrics.

## What the alert means

Prometheus cannot scrape the collector that forwards attribution metrics and
operational records, such as an OpenTelemetry Collector. Either its scrape
fails (`up` is `0`), or no scrape job named `attribution-collector` exists.

While the collector is down, Blueprint metrics pushed over OTLP, scraped
component metrics and records may not reach Prometheus or your log platform.
Every check's reporting state is then `unknown`
(`attribution:report_state{state="unknown"}`): the last report is kept but not
judged. The per-check metric alerts, such as [not-reporting](not-reporting.md)
and [stalled](stalled.md), are held instead of firing for every check at
once, and resume their pending period when the collector returns.

The alert's description says how many checks are unknown and how many of them
are already past their reporting deadline by their last report. It names up to
ten late checks and up to ten checks still on time, soonest due first, each
with the result of its last pass. For each check,
`attribution:unknown_check` says why it is unknown, the state it had before
the outage (`last_known`), the result of its last pass (`last_result`) and
whether it is late (`deadline="passed"`); its value is the seconds since its
last report. `attribution:unknown_check_deadline_in_seconds` is the time left
before each check is late, negative once it is.

What the alert does not mean:

- It does not mean that attribution stopped. Blueprint passes run without a
  monitoring stack, and records stay in `[reporting] log_file` for the
  collector to read when it returns, if it tails that file.
- An answering collector is not proof that its exports succeed; that is
  [export-failing](export-failing.md).

## Parameters

| Parameter | Value |
| --- | --- |
| Source | Prometheus |
| Expression | `up{job="attribution-collector"} == 0 or absent(up{job="attribution-collector"})`. The scrape job must have exactly this name and scrape the collector's own telemetry endpoint. |
| Window | None. The rule reads the latest `up` value. |
| Evaluation interval (tier) | 1 minute, in the global alert group. |
| Pending (`for`) | 4 minutes. |
| Labels | `severity="page"`, and from the first branch the `job` and `instance` labels of the target. |
| Deduplication key | `attribution:collector-down` |
| Expectation fields | None. The alert is global. |

## Steps

1. Check the scrape:

   ```promql
   up{job="attribution-collector"}
   ```

   - No series: no scrape job has this name. Add one for the collector's
     telemetry endpoint, as the reference Prometheus configuration does, or
     rename your existing job. Without it, this alert never resolves.
   - `0`: go to step 2.

2. Read the last scrape error of the target in your Prometheus target view.

3. Check the collector process, or its Pods with `kubectl get pods` and
   `kubectl describe pod`, and read its logs. Look for a configuration error
   at start, an out-of-memory kill, or a memory limiter that refuses data.

4. If the collector fails at start after a configuration change, validate the
   configuration with your collector's `validate` command, such as
   `otelcol-contrib validate --config <file>`, and restore the last working
   configuration.

5. Restart the collector through its normal deployment when its logs show
   that it stopped.

6. Escalate to the owner of the collector or of the host or cluster it runs
   on when you cannot restart it. Include the scrape error and the time it
   started.

7. While you work, read which checks matter most:

   ```promql
   attribution:unknown_check{deadline="passed"}
   ```

   These checks were already late by their last report. Once the collector
   returns, they show as not reporting unless newer reports arrive with the
   backlog; check them first. Then the checks that turn late soonest:

   ```promql
   sort(attribution:unknown_check_deadline_in_seconds >= 0)
   ```

## Confirm recovery

`up{job="attribution-collector"}` returns `1`. Then check that
[export-failing](export-failing.md) does not fire and that new records and
metrics arrive.

## Maintenance and retired installations

The alert has no `installation` label, so neither an `AttributionMaintenance`
inhibition nor `retired: true` affects it. To silence it during planned work
on the collector, create a silence in your alert manager for that time.
