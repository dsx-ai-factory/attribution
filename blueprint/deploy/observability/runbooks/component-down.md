# Alert: AttributionComponentDown

**Severity: page**

Source: Prometheus metrics.

## What the alert means

Every scrape target of one expected component of an installation fails its
scrape: the largest `up` value for that `installation` and `component` is
`0`. The component is listed under `components` in the expectations file.

What the alert does not mean:

- It does not fire while at least one target of the component answers, such
  as one of several Service replicas.
- A component that answers its scrape is not proved to be processing. An
  Attribution Service that is up says nothing about pass progress; that is
  [stalled](stalled.md) and [not-reporting](not-reporting.md).
- A component that is not scraped at all raises
  [component-not-monitored](component-not-monitored.md), not this alert.
  The exception is `blueprint`: component-not-monitored does not cover it,
  so a Blueprint with no scrape target raises neither alert. Step 3 explains
  how to monitor it instead.

## Parameters

| Parameter | Value |
| --- | --- |
| Source | Prometheus |
| Expression | `max by (installation, component) (up{component=~".+"} or <shared Service up>) == 0` for a component in `attribution:expected_component`, where `<shared Service up>` is `label_replace(attribution:installation_service * on(service) group_left() max by (service) (up{component="attribution_service", service!=""}), "component", "attribution_service", "", "")`. Your scrape configuration must add the `installation` and `component` labels to the targets, as the reference collector does. A Service that several installations share may carry its `service` label instead of `installation`; its loss then alerts each installation whose `service` names it. |
| Window | None. The rule reads the latest `up` value. |
| Evaluation interval (tier) | The tier's `interval`. With the default tiers, 1 minute for `M5` and 5 minutes otherwise. |
| Pending (`for`) | `(consecutive_checks - 1) × interval` of the tier. With the default tiers, 2 minutes (`M5`), 10 minutes (`M4`), 15 minutes (`M3`), 20 minutes (`M2`, `M1`, `M0`). A `tiers` entry in the expectations can change these values. |
| Labels | `severity="page"`, `installation`, `component`, `owner`, `tier`. |
| Deduplication key | `attribution:<installation>:<component>:component-down` |
| Expectation fields | `components` (`blueprint`, `attribution_service`, `kubernetes_daemon`), `service`, `tier`, `maintenance`, `retired`. |

## Steps

1. List the targets and their state:

   ```promql
   up{installation="<installation>", component="<component>"}
   ```

   Read the `job` and `instance` labels, then open the target in your
   Prometheus or collector target view and read its last scrape error.

2. Interpret the scrape error:
   - Connection refused or timeout: the process is not running or is not
     reachable. Go to step 3.
   - HTTP error status: the process answers, but its metrics path fails. Read
     the component's logs.
   - Sample limit exceeded: the target returns more samples than the scrape
     job allows. Raise the limit or reduce the label values.

3. Check the component itself:
   - `attribution_service`: request `/metrics` on the Service from the host
     that scrapes it. Check the process, or its Pods and their events with
     `kubectl get pods` and `kubectl describe pod`.
   - `kubernetes_daemon`: request `/livez` and `/readyz` on its HTTP port and
     its metrics endpoint, which the chart serves when `metrics.enabled` is
     `true`. If the daemon answers but is not ready, follow
     [daemon-not-ready](daemon-not-ready.md).
   - `blueprint`: a Blueprint run serves `ATTRIBUTION_METRICS_ADDR` only while
     it runs, so a fixed scrape target for it reads `0` between runs and
     raises this alert. Push Blueprint metrics with
     `ATTRIBUTION_METRICS_OTLP_ENDPOINT` instead, and remove the scrape target.
     [component-not-monitored](component-not-monitored.md) does not cover
     `blueprint`, so after you remove the target neither alert fires for it.
     Confirm recovery from the pushed metrics, as described under
     "Confirm recovery".

4. Restart the component through its normal deployment, such as its service
   manager or Kubernetes controller, when its logs show that it stopped.

5. Escalate to the cluster administrator when the node, network path or
   Kubernetes control plane prevents the component from running or being
   reached. Include the target, the scrape error and the time it started.

## Confirm recovery

`max by (installation, component) (up{installation="<installation>", component="<component>"})`
returns `1`. The alert resolves at the next evaluation.

For `blueprint` after you remove its scrape target, this query returns no
series, which does not prove recovery. Instead, confirm that the next pass
pushes its metrics:
`attribution:pass_last_report:timestamp{installation="<installation>"}`
shows the time of that pass for each configuration, and
[not-reporting](not-reporting.md) does not fire.

## Maintenance and retired installations

During a maintenance window, the rule excludes the installation with
`unless on(installation) attribution:maintenance`, so a planned restart does
not page. A retired installation never raises this alert; remove its scrape
targets when you shut it down.
