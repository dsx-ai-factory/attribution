# Alert: AttributionServiceProbeFailing

**Severity: ticket**

Source: operational records in the log store (`probe` records of the
`attribution_service` component, one at the start of each pass).

## What the alert means

At the start of a pass, this installation's Blueprint probed the Attribution
Service it calls and found it not ready (`failed`) or could not reach it
(`unreachable`). The probe runs from the installation itself, so it scopes
Service health to this installation: a Service that several installations
share can be ready for one and unreachable from another, such as across a
network boundary.

What the alert does not mean:

- It does not prove that the Service itself is down for everyone; that is
  [service-not-ready](service-not-ready.md) or
  [component-down](component-down.md).
- It does not page, because the installation's own passes then fail and
  page through [pass-failing](pass-failing.md).

## Parameters

| Parameter | Value |
| --- | --- |
| Source | Loki |
| Expression | `sum by (installation_id) (count_over_time(<records> \| kind="probe" \| component="attribution_service" \| status=~"failed\|unreachable" [<window>])) > 0` |
| Window | The installation's tier window. |
| Evaluation interval (tier) | The installation's tier interval. |
| Pending (`for`) | The installation's tier wait. |
| Labels | `severity="ticket"`, `installation`, `owner`. |
| Deduplication key | `attribution:<installation_id>:service-probe-failing` |
| Expectation fields | `tier`. Probe records need `[reporting]` set. |

## Steps

1. Read the probe records of the installation and their reason:

   ```logql
   {service_name="attribution-records"} | json | installation_id="<installation>" | kind="probe"
   ```

   `reason_code` says why: `connection_failed` or `timeout` for an
   unreachable Service, `unhealthy` with the HTTP status for one that is not
   ready.
2. For `unreachable`, check the Service URL in the installation's
   configuration, DNS and the network path from the Blueprint host to the
   Service.
3. For `failed`, ask the Service which readiness check fails, as in
   [service-not-ready](service-not-ready.md).

## Confirm recovery

The next pass writes a `probe` record with `status` `ok`.

## Maintenance and retired installations

During the installation's maintenance window, `AttributionMaintenance`
inhibits its other alerts. A retired installation never alerts.
