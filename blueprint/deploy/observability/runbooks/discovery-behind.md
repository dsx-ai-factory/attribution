# Alert: AttributionDiscoveryBehind

**Severity: ticket**

Source: Prometheus metrics.

## What the alert means

The discovery watermark of one configuration lags more than its
`catch_up_after` threshold. The watermark is the end of the last time window
that a pass discovered completely. It does not show whether a job that ended
later is attributed: a pass given job IDs can attribute such jobs without
advancing it. The check is in the progress state `catching_up`.

What the alert does not mean:

- It does not prove that jobs were missed. A pass can be working through an
  older window and close the gap on its own.
- It does not mean that passes fail. Passes that succeed on old windows, such
  as during a backfill, also raise it.
- The watermark advances only when a pass that was given a time window
  finishes without raising an error and without incomplete discovery. A pass
  given only job IDs never advances it.

## Parameters

| Parameter | Value |
| --- | --- |
| Source | Prometheus |
| Expression | `attribution:progress_state{state="catching_up"}`: `attribution:discovery_lag_seconds` (that is, `time()` minus `attribution_discovery_watermark_timestamp_seconds`) is greater than `attribution:expected_catch_up_seconds`. |
| Window | The watermark is read with `last_over_time(...[7d])`. A watermark older than 7 days drops out, and the alert then resolves without recovery. |
| Evaluation interval (tier) | The tier's `interval`. With the default tiers, 1 minute for `M5` and 5 minutes otherwise. |
| Pending (`for`) | `(consecutive_checks - 1) × interval` of the tier. With the default tiers, 2 minutes (`M5`), 10 minutes (`M4`), 15 minutes (`M3`), 20 minutes (`M2`, `M1`, `M0`). A `tiers` entry in the expectations can change these values. |
| Labels | `severity="ticket"`, `installation`, `path` (when set), `config`, `owner`, `tier`. |
| Deduplication key | `attribution:<installation>:<path>:<config>:discovery-behind` |
| Expectation fields | `checks[].catch_up_after` (defaults to `deadline`; none for `on_demand`), `tier`, `maintenance`, `retired`. |

## Steps

1. Read the lag and the threshold:

   ```promql
   attribution:discovery_lag_seconds{installation="<installation>", config="<config>"}
   attribution:expected_catch_up_seconds{installation="<installation>", config="<config>"}
   ```

2. Read the windows that recent passes covered:

   ```logql
   {service_name="attribution-records"} | json | installation_id="<installation>" | config="<config>"
     | kind="pass_finished"
     | line_format "{{.observed_at}} {{.status}} reason={{.reason_code}} window={{.window_start}}..{{.window_end}}"
   ```

   - Passes fail, often with `discovery_incomplete`: the watermark cannot
     advance. Follow [pass-failing](pass-failing.md).
   - Passes succeed and `window_end` moves forward on each pass, but stays
     behind: the launcher is working through a backlog. No action is needed
     while the lag shrinks; check it again after a few passes.
   - Passes succeed and `window_end` does not move: the launcher passes the
     same window, or passes job IDs without a window. Fix the launcher so that
     each pass covers the next window.
   - No recent `pass_finished` record: follow
     [not-reporting](not-reporting.md).

3. Compare the progress states of the check. `recovering` means the latest
   pass succeeded after a failure while discovery is still behind:

   ```promql
   attribution:progress_state{installation="<installation>", config="<config>"}
   ```

4. If the normal lag of this installation is longer than `catch_up_after`,
   such as for a launcher that runs once a day, raise `catch_up_after` and
   render the rules again.

5. Escalate to the cluster administrator when the scheduler cannot answer
   discovery queries for the window.

## Confirm recovery

`attribution:discovery_lag_seconds` falls to or below
`attribution:expected_catch_up_seconds`, so the check's
`attribution:progress_state` changes to `state="current"`.

## Maintenance and retired installations

During a maintenance window, the rule excludes the installation with
`unless on(installation) attribution:maintenance`. Discovery that stopped
during the window can still be behind when it ends, and the alert then fires
after the pending period. A retired installation never raises this alert.
