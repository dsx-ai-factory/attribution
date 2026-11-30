# Alert: AttributionServiceRestarting

**Severity: ticket**

Source: Prometheus metrics (`process_start_time_seconds`, scraped from the Attribution Service).

## What the alert means

An Attribution Service process started at least three times in the last hour:
it is in a crash loop, or something restarts it again and again. Between
restarts the Service can answer and report ready, so neither
`AttributionComponentDown` nor `AttributionServiceNotReady` has to fire, while
passes that reach it during a restart fail.

What the alert does not mean:

- One restart, such as a rollout or a move to another node, does not raise it.
- It does not count a pod that is rescheduled under a new address: its metrics
  are a new series. A Service that keeps moving to new pods shows as changing
  `instance` values in `up{component="attribution_service"}` instead.
- It counts only restarts that a scrape saw. A process that fails before its
  first scrape leaves no start time, so the count can be lower than the real
  number of restarts.

## Parameters

| Parameter | Value |
| --- | --- |
| Source | Prometheus |
| Expression | `attribution:service_restarts_last_hour >= 3`, where `attribution:service_restarts_last_hour` is `sum by (installation, service) (changes(process_start_time_seconds{component="attribution_service"}[1h]))`. |
| Window | 1 hour. |
| Threshold | 3 restarts. |
| Evaluation interval (tier) | 1 minute, in the global alert group. |
| Pending (`for`) | 4 minutes. |
| No data | A Service whose Prometheus client exports no process metrics, such as on a system other than Linux, has no series and never raises the alert. |
| Labels | `severity="ticket"`, `installation` or `service`, whichever label the Service's scrape carries. |
| Deduplication key | `attribution:<installation>:<service>:service-restarting` |
| Expectation fields | None. The alert reads the scrape labels. |

## Steps

1. Find the instances that restart and when:

   ```promql
   changes(process_start_time_seconds{component="attribution_service"}[1h])
   ```

2. Read the exit reason of the restarted process:
   - Kubernetes: `kubectl describe pod <pod>` for the last state, exit code
     and `OOMKilled`, and `kubectl logs <pod> --previous` for the log of the
     run before the restart.
   - systemd: `journalctl -u <unit>` around the restart times.

3. Act on the cause:
   - Out of memory: raise the memory limit or lower the load, such as the
     number of passes that call the Service at once.
   - A liveness probe that kills a slow Service: raise its timeout or its
     failure threshold.
   - A startup error, such as an invalid event storage configuration: fix the
     configuration that the Service log names.

4. Escalate to the Service owner with the exit codes and logs when the cause
   is in the Service itself.

## Confirm recovery

`attribution:service_restarts_last_hour` falls below 3 one hour after the last
restart, and the alert resolves at the next evaluation.

## Maintenance and retired installations

For a Service scraped with an `installation` label, the reference Alertmanager
inhibits the alert during that installation's maintenance window. A shared
Service, scraped with a `service` label only, is not inhibited by any one
installation's window. Retirement does not affect the alert: it reads the
scrape, not the expectations.
