# Alert: AttributionAlertNoise

**Severity: ticket**

Source: Prometheus metrics (the `ALERTS` series that Prometheus keeps for its own alerts).

## What the alert means

One installation paged for more than three different problems in 24 hours.
The package aims for at most three false pages in 24 hours per installation,
so repeated paging usually means that its expectations do not match how it
runs: a deadline that is too short, a tier that is too strict, or a test
configuration that should not page.

What the alert does not mean:

- It does not mean that the pages were false. Some may be real problems;
  resolve those first.
- It counts the page alerts that Prometheus evaluated. Pages from the Loki
  ruler are not counted.

## Parameters

| Parameter | Value |
| --- | --- |
| Source | Prometheus |
| Expression | `count by (installation) (max_over_time(ALERTS{severity="page", alertstate="firing", alerts!="ticket", installation!=""}[24h])) > 3` |
| Window | 24 hours. |
| Evaluation interval (tier) | 1 minute, in the global alert group. |
| Pending (`for`) | 4 minutes. |
| Labels | `severity="ticket"`, `installation`. |
| Deduplication key | `attribution:<installation>:alert-noise` |
| Expectation fields | `tier`, each check's `deadline`, `stall_after` and `alerts`. |

## Steps

1. List the pages of the last day:

   ```promql
   max_over_time(ALERTS{severity="page", alertstate="firing", installation="<installation>"}[24h])
   ```

2. For each one, decide whether it was a real problem. Follow its runbook for
   the real ones.
3. For the false ones, change the expectations, not the alert:
   - A check that runs less often than its deadline: lengthen `deadline`.
   - A newly deployed installation that pages while it settles: move it to a
     lower tier, such as `M2`, which waits longer.
   - A test configuration whose jobs fail on purpose: set its `alerts` to
     `ticket` or `none`.
4. Check the file with `--check` and render the rules again.

## Confirm recovery

Fewer than four different pages in the following 24 hours.

## Maintenance and retired installations

Alerts inhibited during maintenance still count here, because Prometheus
evaluated them. A retired installation raises no pages.
