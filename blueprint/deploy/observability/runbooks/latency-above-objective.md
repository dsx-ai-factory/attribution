# Alert: AttributionLatencyAboveObjective

**Severity: ticket**

Source: Prometheus metrics.

## What the alert means

Over the tier's window, the 95th percentile of attribution latency on an
installation, less its `evidence_delay`, is above its `latency_slo`.
Attribution latency is the time from a job's end to its result being written;
the evidence delay is the time the installation waits on purpose for evidence
to settle, so the objective judges only the time beyond it. More than 5% of
results in the window took longer than the objective beyond that delay.
Discovery lag is measured apart, in [discovery-behind](discovery-behind.md).

What the alert does not mean:

- It does not mean that results are missing; only results that were written
  are measured. Missing results show in [not-reporting](not-reporting.md),
  [pass-failing](pass-failing.md) and [completeness-drop](completeness-drop.md).
- A backfill of old jobs raises it by design, because those results are
  written long after their jobs ended.
- With no results written in the window, there is no rate, and the alert does
  not fire.
- A job whose end time is later than its attribution time records no latency;
  it is counted in `attribution_latency_skew_total`.

## Parameters

| Parameter | Value |
| --- | --- |
| Source | Prometheus |
| Expression | `histogram_quantile(0.95, sum by (installation, le) (rate(attribution_latency_seconds_bucket[<window>]))) - (attribution:evidence_delay_seconds, or 0 without one) > attribution:latency_slo_seconds` |
| Window | The tier's window: with the default tiers, 30 minutes (`M5`, `M4`), 1 hour (`M3`), 3 hours (`M2`, `M1`), 3 days (`M0`). |
| Evaluation interval (tier) | The tier's `interval`. With the default tiers, 1 minute for `M5` and 5 minutes otherwise. |
| Pending (`for`) | `(consecutive_checks - 1) × interval` of the tier. With the default tiers, 2 minutes (`M5`), 10 minutes (`M4`), 15 minutes (`M3`), 20 minutes (`M2`, `M1`, `M0`). A `tiers` entry in the expectations can change these values. |
| Labels | `severity="ticket"`, `installation`, `owner`, `tier`. |
| Deduplication key | `attribution:<installation>:latency-above-objective` |
| Expectation fields | `latency_slo`, `evidence_delay` (default none), `tier`, `maintenance`, `retired`. |

The histogram buckets end at 1, 5, 10, 15 and 30 minutes, 1, 2, 4, 8 and 12
hours, and 1 and 2 days. The quantile is interpolated between them, so an
objective between two boundaries is compared approximately.

## Steps

1. Split the latency by cluster:

   ```promql
   histogram_quantile(0.95, sum by (cluster, le) (rate(attribution_latency_seconds_bucket{installation="<installation>"}[1h])))
   ```

2. Compare the objective with the schedule. A result cannot be written sooner
   than the next pass that discovers its job, so the time between passes plus
   the pass duration sets a floor on latency:

   ```promql
   histogram_quantile(0.95, sum by (config, le) (rate(attribution_pass_duration_seconds_bucket{installation="<installation>"}[6h])))
   ```

   If the floor is above `latency_slo`, run passes more often or raise
   `latency_slo`.

3. Check whether discovery is behind or a backfill is running. Follow
   [discovery-behind](discovery-behind.md) if it also fires. A backfill needs
   no action; the alert clears when it ends.

4. Find the slow stage. The stage histogram has no `installation` label of its
   own, so filter it by the labels that your collector adds, if any:

   ```promql
   histogram_quantile(0.95, sum by (stage, le) (rate(attribution_stage_duration_seconds_bucket[1h])))
   ```

   For a slow `collect` stage, compare connector request latency as in
   [stalled](stalled.md). For a slow `output` stage, read
   `attribution_output_write_duration_seconds_bucket` by `output`.

5. Escalate to the evidence backend owner, the Attribution Service owner or
   the output owner for the stage that is slow, with the latency by stage and
   the time range.

## Confirm recovery

The 95th percentile over the tier's window falls below
`attribution:latency_slo_seconds{installation="<installation>"}`. Slow results
stay in the window until it passes, so recovery shows up to one window after
the cause is fixed.

## Maintenance and retired installations

During a maintenance window, the rule excludes the installation with
`unless on(installation) attribution:maintenance`. Jobs that ended during the
window are attributed late after it, so the alert can fire after the window
until those results leave the tier's window. A retired installation never
raises this alert.
