# Alert: AttributionReportingDropped

**Severity: ticket**

Source: Prometheus metrics.

## What the alert means

At least one Blueprint process dropped operational records in the last hour.
A record is dropped when it cannot be built, because it breaks the record
format, or cannot be written, such as to a full disk or an unwritable
`[reporting] log_file`. Blueprint logs a warning for the first drop and the
total at the end of the pass, and the pass continues unchanged.

The history in your log platform is then incomplete, so the Loki alerts
([required-evidence-failing](required-evidence-failing.md),
[required-output-failing](required-output-failing.md),
[read-back-failing](read-back-failing.md) and
[completeness-drop](completeness-drop.md)) can miss failures.

What the alert does not mean:

- It does not mean that attribution failed. Job selection, verdicts, outputs
  and exit codes are the same whether reporting works or not.
- It does not cover records that the collector or log platform loses after
  Blueprint wrote them; that is [export-failing](export-failing.md).

## Parameters

| Parameter | Value |
| --- | --- |
| Source | Prometheus |
| Expression | `time() - max(last_over_time(attribution_reporting_last_dropped_timestamp_seconds[1h])) < 3600` |
| Window | 1 hour: the alert fires for a drop as soon as one sample of the gauge arrives, such as a short run's push at exit, and resolves an hour after the last drop. |
| Evaluation interval (tier) | 1 minute, in the global alert group. |
| Pending (`for`) | 4 minutes. |
| Labels | `severity="ticket"`. The sum removes every other label. |
| Deduplication key | `attribution:reporting-dropped` |
| Expectation fields | None. The alert is global. |

## Steps

1. Find the processes that dropped records, and when. The metrics have no
   labels of their own, so group them by the labels that your scrape or
   collector adds, such as `job`, `instance` or `service_instance_id`:

   ```promql
   time() - last_over_time(attribution_reporting_last_dropped_timestamp_seconds[1h])
   ```

   ```promql
   last_over_time(attribution_reporting_dropped_total[1h])
   ```

   The installation shows in the records that were written: a gap in `seq`
   within one `pass_id` marks the dropped ones.

2. Read the Blueprint log, on standard error, of the passes at that time. Look
   for `operational reporting failed, records are dropped:` and
   `operational reporting dropped <n> records`. The first message names the
   error with credentials masked.

3. Act on the error:
   - A write error, such as no space left or permission denied: check the
     file system and permissions of `[reporting] log_file`, or of standard
     error when no file is set.
   - A record that breaks the format: check the `[reporting]` labels and the
     configuration names. If the configuration is valid and records still
     break the format, report it to the project maintainers with the warning
     text, after you check that it holds no private data.

4. Find the gap in the records of an affected pass. Each record takes a `seq`
   number, and a dropped record leaves a gap:

   ```logql
   {service_name="attribution-records"} | json | pass_id="<pass_id>" | line_format "{{.seq}} {{.kind}} {{.status}}"
   ```

5. Escalate to the administrator of the host or storage when the file system
   is full or read-only and you cannot free it.

## Confirm recovery

No new drop: `attribution_reporting_last_dropped_timestamp_seconds` stops
changing, and the next pass writes every `seq` without a gap. The alert
resolves one hour after the last drop.

## Maintenance and retired installations

The alert has no `installation` label, so neither an `AttributionMaintenance`
inhibition nor `retired: true` affects it. Drops by a retired installation's
processes still raise it.
