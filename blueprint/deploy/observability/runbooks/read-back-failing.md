# Alert: AttributionReadBackFailing

**Severity: ticket**

Source: Loki records.

## What the alert means

In the tier's window, a read-back could not find an acknowledged result in an
output of the installation. Blueprint writes these records when it runs with
`--read-back <records file>`: for each `acknowledged` delivery to an output
that supports read-back, it looks the result up and writes a `delivery`
record with `source` `probe`, either `verified` or `failed`:

- `not_found`: no result for the attempt.
- `mismatch`: only results older than the acknowledgement.
- `missing_file` or `permission_denied`: the output's file, such as the
  SQLite database, is missing or cannot be read.

What the alert does not mean:

- It does not mean that writes fail now. The write was acknowledged; the
  result is missing afterwards.
- It covers every output, required or not. The SQLite and Kafka outputs
  support read-back; the stdout output is skipped.
- Without a scheduled `--read-back` run, no probe records exist and the alert
  never fires.

## Parameters

| Parameter | Value |
| --- | --- |
| Source | Loki ruler |
| Expression | `sum by (installation_id, destination) (count_over_time(<records> \| json \| installation_id="<installation>" \| kind="delivery" \| source="probe" \| status="failed" [<window>])) > 0` |
| Window | The tier's window: with the default tiers, 30 minutes (`M5`, `M4`), 1 hour (`M3`), 3 hours (`M2`, `M1`), 3 days (`M0`). |
| Evaluation interval (tier) | The tier's `interval`. With the default tiers, 1 minute for `M5` and 5 minutes otherwise. |
| Pending (`for`) | `(consecutive_checks - 1) × interval` of the tier. With the default tiers, 2 minutes (`M5`), 10 minutes (`M4`), 15 minutes (`M3`), 20 minutes (`M2`, `M1`, `M0`). A `tiers` entry in the expectations can change these values. |
| Labels | `severity="ticket"`, `installation`, `owner`, `installation_id`, `destination`. |
| Deduplication key | `attribution:<installation_id>:<destination>:read-back-failing` |
| Expectation fields | `tier`, `retired`. The rule exists for every installation that is not retired. Maintenance applies only through alert manager inhibition. |

## Steps

1. List the failed read-backs:

   ```logql
   {service_name="attribution-records"} | json | installation_id="<installation>" | kind="delivery"
     | source="probe" | status="failed"
     | line_format "{{.observed_at}} {{.destination}} {{.reason_code}} {{.execution_context_id}}"
   ```

   The metrics count each lookup by result:

   ```promql
   sum by (output, result) (increase(attribution_output_read_backs_total[1d]))
   ```

2. Check that the read-back reads the same output as the passes. The
   read-back uses the configuration files it is given, so a different
   `[output.<name>]` path, such as a copy of the database, or a different
   Kafka `bootstrap_servers` or `topic`, reports every result as
   `not_found`.
   Each configuration checks only the deliveries labelled with its own
   `config`, the configuration file name without `.toml`, so give the
   read-back the same configuration files, with the same names, as the
   passes.

3. Act on the reason:
   - `not_found` for many results: the database was replaced, restored from
     an older copy, or pruned by a retention job after the write.
   - `not_found` for a few results: those writes were acknowledged but not
     kept, such as after a crash before the data reached storage.
   - `mismatch`: the output holds only an older result for the attempt.
   - `missing_file`: the SQLite database was deleted or moved, or the
     read-back's `[output.<name>]` path names another file. The read-back
     never creates it.
   - `permission_denied`: the user that runs the read-back may not read the
     database file.
   - Kafka `not_found` for results older than the topic's `retention.ms`:
     retention deleted them before the read-back ran. Run the read-back
     sooner after the passes, or keep the topic longer.
   - Kafka `not_found` on a compacted topic: a later result with the same
     message key, such as one for another attempt of the run, replaced the
     acknowledged one.

   A Kafka lookup that cannot read the topic, or reaches its limit of 10,000
   messages or 30 seconds before the end of the topic, writes no record. It
   is counted with `result="error"` in the metrics, logged as a warning, and
   makes the run exit with code 1.

4. Run the read-back by hand to check the current state. It exits with code
   1 when any result is not verified:

   ```bash
   nvidia-attribution-blueprint --config ./attribution-blueprint.toml --read-back /var/log/attribution/records.jsonl
   ```

5. Escalate to the output owner, such as the database administrator or the
   Kafka cluster owner, with
   the output name, the `execution_context_id` values, the reason and the
   acknowledgement times.

## Confirm recovery

A scheduled read-back writes only `verified` records, and a manual run exits
with code 0. The alert resolves when the last `failed` probe record leaves
the tier's window. A read-back checks every acknowledged delivery in the
records file it reads, so a result that stays missing fails again on each
run until it is restored or the file no longer holds its record.

## Maintenance and retired installations

The Loki rule cannot read `attribution:maintenance`. During a window, the
alert still fires unless your alert manager inhibits it with
`AttributionMaintenance` on the `installation` label; refer to
[maintenance](maintenance.md). No rule is rendered for a retired
installation.
