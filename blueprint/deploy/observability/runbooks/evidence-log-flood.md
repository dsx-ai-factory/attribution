# Alert: AttributionEvidenceLogFlood

**Severity: ticket**

Source: Loki (evaluated by the Loki ruler on your evidence logs, not on the operational records).

## What the alert means

One host writes more log lines a minute than the installation's
`log_flood.max_lines_per_minute`, measured over 5 minutes in the log stream
that `log_flood.selector` names. A flooding host, such as one that repeats a
kernel message, slows the log queries that collect evidence for jobs on that
host, and can make them reach their page limit, so evidence arrives late or
`truncated`.

What the alert does not mean:

- It does not mean that attribution failed. Check the evidence results of the
  jobs on that host before acting.
- It does not say why the host logs so much. That is for the host's owner.

Loki counts the lines itself, so Blueprint adds no metric series per host.

## Parameters

| Parameter | Value |
| --- | --- |
| Source | Loki ruler |
| Expression | `topk(10, sum by (<host_label>) (rate(<selector> [5m]))) * 60 > <max_lines_per_minute>` |
| Window | 5 minutes. |
| Evaluation interval (tier) | The installation's tier interval. |
| Pending (`for`) | The installation's tier wait. |
| Labels | `severity="ticket"`, `installation`, `owner`, and the host label. |
| Deduplication key | `attribution:<host>:evidence-log-flood` |
| Expectation fields | `log_flood.selector`, `log_flood.host_label`, `log_flood.max_lines_per_minute`, `tier`. |

## Steps

1. Confirm the volume of the host in Grafana Explore against your log data
   source. Replace `<selector>` with the installation's `log_flood.selector`
   and `<host_label>` with its `log_flood.host_label`, such as
   `{service_name="syslog"}` and `host_name`. The alert's label of the same
   name gives the host:

   ```logql
   sum by (<host_label>) (rate(<selector> [5m])) * 60
   ```

   To read only the alerted host, add `<host_label>="<host>"` inside the
   braces of the selector.

2. Read a sample of the host's lines to find the repeating message.
3. Check whether evidence for jobs on that host was affected:

   ```logql
   {service_name="attribution-records"} | json | kind="evidence" | status=~"truncated|partial|unavailable"
   ```

4. Ask the owner of the host, or your cluster administrator, to stop the
   flood. If the volume is expected, raise `max_lines_per_minute` in the
   expectations, check the file with `--check`, and render the rules again.

## Confirm recovery

The host's lines a minute fall below the limit and the alert resolves after
its window.

## Maintenance and retired installations

During the installation's maintenance window, `AttributionMaintenance`
inhibits this alert in your alert manager. A retired installation has no
record or log rules, so the alert never fires for it.
