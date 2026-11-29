# Alert: AttributionExportFailing

**Severity: page**

Source: Prometheus metrics.

## What the alert means

The collector failed to send metric points, log records or spans to a
backend, such as Prometheus remote write or Loki, at least once in the last
15 minutes. Data that the collector cannot send after its retries and queue
is lost, so dashboards and alerts that read it become incomplete. The `signal`
label names what failed: `metrics`, `records` or `traces`.

While metrics fail to export, every check's reporting state is `unknown`, and
the per-check metric alerts, such as [not-reporting](not-reporting.md), are
held: their gauges are stale, not wrong. For `signal="metrics"`, the alert's
description says how many checks are unknown and how many are already past
their reporting deadline, and names them with the result of their last pass
and the time to their deadline; `attribution:unknown_check` lists each of
them, as the [collector-down](collector-down.md) runbook explains.

What the alert does not mean:

- It does not mean that attribution failed or that Blueprint dropped records;
  drops before the collector are [reporting-dropped](reporting-dropped.md).
- One failed send that a retry later delivered still raises it. Check the
  queue and the backend before you assume data loss.
- In a collector shared with other workloads, a failing exporter of another
  pipeline also raises it.

## Parameters

| Parameter | Value |
| --- | --- |
| Source | Prometheus |
| Expression | For each signal, `sum(increase({__name__=~"otelcol_exporter_send_failed_<counter>(_total)?"}[15m])) > 0` with the `signal` label added: `metric_points` is `metrics`, `log_records` is `records`, `spans` is `traces`. |
| Window | 15 minutes. |
| Evaluation interval (tier) | 1 minute, in the global alert group. |
| Pending (`for`) | 4 minutes. |
| Labels | `severity="page"`, `signal`. The sum removes every other label. |
| Deduplication key | `attribution:<signal>:export-failing` |
| Expectation fields | None. The alert is global. |

## Steps

1. Find the failing exporter and signal:

   ```promql
   sum by (exporter, __name__) (increase({__name__=~"otelcol_exporter_send_failed_(metric_points|log_records|spans)(_total)?"}[15m]))
   ```

2. Check whether data is queued or lost:

   ```promql
   otelcol_exporter_queue_size / otelcol_exporter_queue_capacity
   ```

   A queue near capacity means the collector drops new data. Names can carry
   a `_total` or unit suffix, depending on the collector version.

3. Read the collector logs for the exporter's errors:
   - HTTP 429 or a rate-limit message: the backend refuses the volume. Ask
     its owner for a higher limit, or reduce the volume, such as by keeping
     the series budget of each process.
   - HTTP 5xx, timeouts or connection errors: the backend is unavailable.
   - HTTP 401 or 403, or a certificate error: credentials or certificates
     have expired or changed.
   - HTTP 400 with an out-of-order or too-old message: timestamps fall
     outside what the backend accepts.

4. Fix what is in the collector's configuration, such as an endpoint,
   credential or certificate, and restart the collector through its normal
   deployment.

5. Escalate to the owner of the backend (your metrics store or log platform,
   such as Loki) for unavailability, rate limits or rejected data. Include the
   exporter name, the error and the time it started.

## Confirm recovery

The increase of every `otelcol_exporter_send_failed_*` counter over 15
minutes returns to `0`, and the queue drains. The alert resolves up to 15
minutes after the last failed send. Then check that recent records and
metrics are present for each installation.

## Maintenance and retired installations

The alert has no `installation` label, so neither an `AttributionMaintenance`
inhibition nor `retired: true` affects it. To silence it during planned work
on a backend, create a silence in your alert manager for that time.
