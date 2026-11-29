# Alert: AttributionMonitoringDown

**Severity: page** for `loki` and `alertmanager`; **ticket** for the other
programs.

Source: Prometheus metrics.

## What the alert means

Prometheus cannot scrape one program of the monitoring stack in the
`attribution-monitoring` scrape job. The `monitoring_component` label names
it. A failed scrape does not prove that the program stopped: a network or
scrape configuration problem also sets `up` to `0` while the program works.
Read the scrape error in step 2 before you conclude that it is down.

If the program is down:

- `loki`: records are not stored or queried, and the record alerts
  (evidence, delivery, read-back, completeness) cannot fire.
- `alertmanager`: alerts are not routed, so no notification arrives.
- `tempo`: traces are not stored.
- `grafana`: the dashboards cannot be opened.
- `prometheus`: Prometheus scrapes itself, so this series disappears rather
  than becoming `0` when it stops. The heartbeat of
  [watchdog](watchdog.md) covers a stopped Prometheus.

What the alert does not mean:

- It does not mean that attribution stopped. Blueprint passes run without a
  monitoring stack.

## Parameters

| Parameter | Value |
| --- | --- |
| Source | Prometheus |
| Expression | `max by (monitoring_component) (up{job="attribution-monitoring", monitoring_component=~"loki\|alertmanager"}) == 0` (page), and the same with `!~` (ticket). |
| Window | None. The rule reads the latest `up` value. |
| Evaluation interval (tier) | 1 minute, in the global alert group. |
| Pending (`for`) | 4 minutes. |
| Labels | `severity="page"` or `severity="ticket"`, `monitoring_component`. |
| Deduplication key | `attribution:<monitoring_component>:monitoring-down` |
| Expectation fields | None. The alert is global. |

## Steps

1. Check which program fails its scrape:

   ```promql
   up{job="attribution-monitoring"}
   ```

2. Read the last scrape error of the target in your Prometheus target view.
   No scrape error proves on its own that the program stopped:
   - Connection refused: nothing accepts connections at the target's address
     and port. The program may have stopped, listen on another address or
     port, or a firewall may reject the connection.
   - Timeout or name resolution error: the path from Prometheus may fail
     while the program works.

   Compare the target's address and port with the program's listen
   configuration, then query the program directly, such as Loki's `/ready`
   endpoint, from the Prometheus host and from the collector. If it answers
   from both, the program works and keeps storing what the collector sends:
   fix the scrape target or the network path from Prometheus.

3. Check the program's process or Pods and its logs. If the process is not
   running, it is down. Look for a full disk, an out-of-memory kill or a
   configuration error at start.

4. Restart the program through its normal deployment. The collector queues
   records and traces for a while; check [export-failing](export-failing.md)
   after the restart.

5. Escalate to the owner of the monitoring stack. Include the program, the
   scrape error and the time it started.

## Confirm recovery

`up{job="attribution-monitoring", monitoring_component="<program>"}` returns
`1`.

## Maintenance and retired installations

The alert has no `installation` label, so neither an `AttributionMaintenance`
inhibition nor `retired: true` affects it. To silence it during planned work
on the monitoring stack, create a silence in your alert manager for that
time.
