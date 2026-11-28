# Alert: AttributionNotificationsFailing

**Severity: page**

Source: Prometheus metrics.

## What the alert means

Alertmanager failed to deliver notifications through one integration, such
as a webhook, in the last 15 minutes. The `integration` label names it.
Alerts still fire, but people may not receive them.

This alert is itself delivered through Alertmanager. When the paging
integration fails, route it to a second integration as well, such as a chat
channel, so a failure of one is reported through the other. A failure of
every integration is caught by the heartbeat of [watchdog](watchdog.md).

## Parameters

| Parameter | Value |
| --- | --- |
| Source | Prometheus |
| Expression | `sum by (integration) (increase(alertmanager_notifications_failed_total[15m])) > 0` |
| Window | 15 minutes. |
| Evaluation interval (tier) | 1 minute, in the global alert group. |
| Pending (`for`) | 4 minutes. Alertmanager counts a failure only after it gives up retrying a notification, and a group is sent again only at its repeat interval, so the alert can start about 5 to 12 minutes after the first failed delivery. |
| Labels | `severity="page"`, `integration`. |
| Deduplication key | `attribution:<integration>:notifications-failing` |
| Expectation fields | None. The alert is global. |

## Steps

1. Find the failing integration and the reason:

   ```promql
   sum by (integration, reason) (increase(alertmanager_notifications_failed_total[15m]))
   ```

2. Read the Alertmanager logs for the receiver's error, such as a refused
   connection, an authentication failure or a rejected payload.

3. Check the receiver's URL and credentials in `alertmanager.yml`, and that
   the receiving service is up.

4. Until notifications flow, watch the firing alerts in the Overview
   dashboard.

5. Escalate to the owner of the receiving service. Include the integration,
   the reason and the time the failures started.

## Confirm recovery

`alertmanager_notifications_failed_total` stops increasing, and a test alert
reaches the receiver.

## Maintenance and retired installations

The alert has no `installation` label, so neither an `AttributionMaintenance`
inhibition nor `retired: true` affects it.
