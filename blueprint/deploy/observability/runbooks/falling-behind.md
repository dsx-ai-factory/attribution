# Alert: AttributionFallingBehind

**Severity: page**

Source: Prometheus metrics.

## What the alert means

Discovery of one configuration is behind (the check is `catching_up`), and the
lowest discovery lag in the last window is higher than in the window before.
The watermark advanced less than the time that passed, or not at all. Passes
that take longer than the time they cover are one cause; passes that do not
run, or that do not advance the watermark, are another. The alert value is how
much further behind discovery fell over one window.

[discovery-behind](discovery-behind.md) raises a ticket while a check is
behind at all. This alert pages when it is not recovering from that.

What the alert does not mean:

- The rise of the lag between two scheduled passes is not falling behind. The
  rule compares the lowest lag of each window, which a pass resets.
- Catching up is not falling behind: while the lowest lag shrinks, the check
  stays `catching_up` and this alert stays quiet.

## Parameters

| Parameter | Value |
| --- | --- |
| Source | Prometheus |
| Expression | `min_over_time(attribution:discovery_lag_seconds[<window>]) - min_over_time(attribution:discovery_lag_seconds[<window>] offset <window>) > 0` and `attribution:progress_state{state="catching_up"}`, matched on `installation`, `path` and `config`. |
| Window | The tier window: with the default tiers, 30 minutes (`M5`, `M4`), 1 hour (`M3`), 3 hours (`M2`, `M1`), 3 days (`M0`). The rule needs two windows of history. |
| Evaluation interval (tier) | The tier's `interval`. With the default tiers, 1 minute for `M5` and 5 minutes otherwise. |
| Pending (`for`) | `(consecutive_checks - 1) × interval` of the tier. With the default tiers, 2 minutes (`M5`), 10 minutes (`M4`), 15 minutes (`M3`), 20 minutes (`M2`, `M1`, `M0`). A `tiers` entry in the expectations can change these values. |
| Labels | `severity="page"`, `installation`, `path` (when set), `config`, `owner`, `tier`. |
| Deduplication key | `attribution:<installation>:<path>:<config>:falling-behind` |
| Expectation fields | `checks[].catch_up_after` (default: the deadline), `tier`, `maintenance`, `retired`. |

## Steps

1. Read the lag and its lowest point in each hour on the Installation details
   dashboard, or:

   ```promql
   attribution:discovery_lag_seconds{installation="<installation>", config="<config>"}
   min_over_time(attribution:discovery_lag_seconds{installation="<installation>", config="<config>"}[1h])
   ```

2. Compare how long each pass takes with how often passes run:

   ```logql
   {service_name="attribution-records"} | json | installation_id="<installation>" | config="<config>"
     | kind="pass_finished"
     | line_format "{{.observed_at}} {{.status}} {{.duration_ms}} ms discovered={{.counts_discovered}}"
   ```

   - No recent `pass_finished` record: no pass finishes, so the watermark
     stays where it is. Follow [not-reporting](not-reporting.md), and
     [pass-hung](pass-hung.md) or [stalled](stalled.md) if a pass started but
     does not finish.
   - Passes fail or end early: follow [pass-failing](pass-failing.md).
   - Passes succeed but take longer than the schedule interval: each pass
     covers a window shorter than the time it takes. Go to step 3.

3. Find the slow stage on the Processing dashboard (time per stage) and the
   evidence source or output that is slow.

4. Reduce the work or add capacity: run passes more often with shorter
   windows, raise the evidence backend's capacity, or split the configuration.

5. Escalate to the installation owner when the backlog grows for longer than
   the check's deadline. Include the lag, its growth per window and the slow
   stage.

## Confirm recovery

The lowest lag of a window falls below that of the window before, and the
check returns to `current` when the lag is within `catch_up_after`.

## Maintenance and retired installations

During a maintenance window, the rule excludes the installation with
`unless on(installation) attribution:maintenance`. A retired installation
never raises this alert. While the monitoring path fails, the rule holds the
alert, because the gauges are stale.
