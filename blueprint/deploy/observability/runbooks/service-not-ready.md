# Alert: AttributionServiceNotReady

**Severity: page**

Source: Prometheus metrics (`nvidia_attribution_service_ready`, scraped from the Attribution Service).

## What the alert means

The Attribution Service answers, but cannot attribute: every instance of the
Service that the installation scrapes reports not ready, because at least one
of its readiness checks fails. Passes that reach it then fail to get verdicts,
while `/v2/healthz` still answers `200`.

| Check | Fails when |
| --- | --- |
| `rules` | No attribution rules are loaded. |
| `startup` | Startup has not validated the event storage configuration, or shutdown has begun. |
| `cleanup` | The task that removes expired attributors stopped, so attributors and their storage accumulate. |

What the alert does not mean:

- It does not mean that the Service is unreachable; that is
  [component-down](component-down.md).
- It does not fire while at least one instance is ready, such as one of
  several replicas. Passes routed to a replica that is not ready can still
  fail; read `nvidia_attribution_service_ready` per instance to find it.
- A short `startup` failure during a deployment or restart is expected; the
  tier wait keeps it from paging.
- For a Service that several installations share, it says that the Service
  cannot attribute for any of them, not that any one installation is
  otherwise healthy or failing. Whether each installation's passes reach the
  Service is [service-probe-failing](service-probe-failing.md).

## Parameters

| Parameter | Value |
| --- | --- |
| Source | Prometheus |
| Expression | `max by (installation) (nvidia_attribution_service_ready{installation!="", service=""}) == 0`, or, for a shared Service, `max by (service) (nvidia_attribution_service_ready{service!=""}) == 0` for every installation whose `service` names it; scoped to the installation's tier. |
| Window | Instant. |
| Evaluation interval (tier) | The installation's tier interval. |
| Pending (`for`) | The installation's tier wait. |
| Labels | `severity="page"`, `installation`, `owner`, `tier`, and `service` for a shared Service. |
| Deduplication key | `attribution:<installation>:service-not-ready` |
| Expectation fields | `components` (include `attribution_service`), `tier`, and `service` for a shared Service. The scrape adds the `installation` label to a Service that one installation uses, or the `service` label to one that several share. |

## Steps

1. Ask the Service which check fails:

   ```bash
   curl -sS "$ATTRIBUTION_SERVICE_URL/readyz"
   ```

   The same is in Prometheus:

   ```promql
   nvidia_attribution_service_readiness_check{installation="<installation>"} == 0
   ```

2. Follow the failing check:
   - `rules`: read the Service's startup log for rule loading errors. A rules
     path or package that is missing from the deployment is the usual cause.
   - `startup`: if the Service is starting or stopping, wait for the tier
     wait. Otherwise read its log for event storage errors, such as an invalid
     `ATTRIBUTOR_DUCKDB_*` setting.
   - `cleanup`: read the log for the cleanup task's exception. Check
     `nvidia_attribution_service_attributors` and
     `nvidia_attribution_service_pending_cleanups`; growth means storage is
     not being released.
3. Restart the Service after you have collected its log. Restarting drops
   attributors in progress; the passes that used them fail and report it.
4. Escalate to the Service's owner when the check fails again after a
   restart.

## Confirm recovery

`/readyz` answers `200` and `nvidia_attribution_service_ready` is `1`.

## Maintenance and retired installations

During the installation's maintenance window, the rule leaves it out and
`AttributionMaintenance` inhibits its other alerts. A retired installation
never alerts.
