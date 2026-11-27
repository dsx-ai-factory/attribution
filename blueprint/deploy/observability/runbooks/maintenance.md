# Alert: AttributionMaintenance

**Severity: info**

Source: Prometheus metrics.

## What the alert means

An installation is inside a planned maintenance window from its
`maintenance` list in the expectations file. The alert exists so that your
alert manager can inhibit the installation's other alerts, including those
from the Loki ruler, which cannot read Prometheus series.

What the alert does not mean:

- It is not a failure and needs no corrective action.
- It does not stop Blueprint, the Attribution Service or the daemon. Passes
  that run during the window still write records and metrics.
- It does not inhibit the global alerts on the monitoring path
  (`AttributionReportingDropped`, `AttributionCollectorDown`,
  `AttributionExportFailing`), which carry no `installation` label.

## Parameters

| Parameter | Value |
| --- | --- |
| Source | Prometheus |
| Expression | `attribution:maintenance`, recorded for each window as `vector(1)` while `start <= time() < end`. |
| Window | The maintenance window itself, with `start` and `end` fixed in the rule file when it is rendered. |
| Evaluation interval (tier) | 1 minute, in the global alert group, for every tier. |
| Pending (`for`) | None. The alert fires at the first evaluation inside the window. |
| Labels | `severity="info"`, `installation`. |
| Deduplication key | None. The alert has no `dedup_key` annotation. |
| Expectation fields | `maintenance[].start`, `maintenance[].end`. Times need a time zone, such as `2026-12-01T00:00:00Z`. |

## Steps

1. Confirm that the window is planned. Find it in the expectations file
   under the installation's `maintenance`.

2. Confirm that the rules record it:

   ```promql
   attribution:maintenance{installation="<installation>"}
   ```

3. Confirm that your alert manager inhibits the other alerts of the
   installation. It needs a rule such as:

   ```yaml
   inhibit_rules:
     - source_matchers: ['alertname="AttributionMaintenance"']
       target_matchers: ['severity=~"page|ticket"']
       equal: [installation]
   ```

   Loki alerts carry the static label `installation`, so the rule applies to
   them too. Without the rule, Loki alerts still page during the window.

4. If the window is wrong, such as a time in the wrong zone, correct it, check
   the file with `--check`, render the rules again, and reload Prometheus. To
   end maintenance early or extend it, change `end` the same way. A change to
   the file has no effect until the rules are rendered and reloaded.

5. If the window is not planned, find who added it to the expectations file,
   because it hides the installation's alerts while it lasts.

## Confirm recovery

At `end`, `attribution:maintenance` for the installation disappears and the
alert resolves at the next evaluation. Check the installation's other alerts:
conditions that held during the window fire after their pending periods.

## Maintenance and retired installations

This alert is the maintenance signal. The Prometheus alerts of the
installation exclude themselves during the window with
`unless on(installation) attribution:maintenance`; the inhibition rule covers
the Loki alerts. The window does not restart deadlines: refer to
[not-reporting](not-reporting.md). A retired installation still raises this
alert for its listed windows, but it raises no other alert to inhibit; remove
its windows to stop the notification.
