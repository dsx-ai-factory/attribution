# Alert: AttributionComponentNotMonitored

**Severity: ticket**

Source: Prometheus metrics.

## What the alert means

The expectations file lists a component for an installation, but Prometheus
has no `up` series with that `installation` and `component`. Either no scrape
of the component is configured, or its targets lack those labels. Without the
scrape, [component-down](component-down.md) cannot detect an outage of the
component.

What the alert does not mean:

- It does not mean that the component is down. It can run normally while
  nobody scrapes it.
- It never fires for `blueprint`, because Blueprint runs are short and usually
  push their metrics instead of being scraped.

## Parameters

| Parameter | Value |
| --- | --- |
| Source | Prometheus |
| Expression | `attribution:expected_component{component!="blueprint"} unless on(installation, component) (up{component=~".+"} or <shared Service up>)`, where `<shared Service up>` is `label_replace(attribution:installation_service * on(service) group_left() max by (service) (up{component="attribution_service", service!=""}), "component", "attribution_service", "", "")`: a Service scraped with its `service` label alone counts for each installation whose `service` names it. |
| Window | None. The rule reads the current `up` series. |
| Evaluation interval (tier) | The tier's `interval`. With the default tiers, 1 minute for `M5` and 5 minutes otherwise. |
| Pending (`for`) | `(consecutive_checks - 1) × interval` of the tier. With the default tiers, 2 minutes (`M5`), 10 minutes (`M4`), 15 minutes (`M3`), 20 minutes (`M2`, `M1`, `M0`). A `tiers` entry in the expectations can change these values. |
| Labels | `severity="ticket"`, `installation`, `component`, `owner`, `tier`. |
| Deduplication key | `attribution:<installation>:<component>:component-not-monitored` |
| Expectation fields | `components`, `service`, `tier`, `maintenance`, `retired`. |

## Steps

1. List the scraped components of every installation:

   ```promql
   count by (installation, component, job) (up{component=~".+"})
   ```

   - The component appears under another `installation` value: the scrape
     labels do not match the expectations file. Correct the label or the
     `installation` name.
   - The component appears with another `component` value: use exactly
     `attribution_service` or `kubernetes_daemon`.
   - The component does not appear: go to step 2.

2. Check for an unlabeled scrape of the component:

   ```promql
   up{component=""}
   ```

   If its target is there, add the `installation` and `component` labels to
   that scrape job or its targets, as the reference collector configuration
   does. For a Service that several installations share, the `component` and
   `service` labels are enough when each installation's expectations name
   that Service in `service`.

3. If no scrape exists, add one:
   - `attribution_service`: scrape `/metrics` on the Service, which is always
     served.
   - `kubernetes_daemon`: set `metrics.enabled=true` in its chart and set
     `metrics.podAnnotations` to the annotations your scraper uses to discover
     targets.

4. If the installation does not run the component, remove it from
   `components`, check the file with `--check`, and render the rules again.

5. Escalate to the owner of your Prometheus or collector configuration when
   you cannot change its scrape jobs.

## Confirm recovery

`up{installation="<installation>", component="<component>"}` returns a series.
The alert resolves at the next evaluation. If that series reads `0`, follow
[component-down](component-down.md).

## Maintenance and retired installations

During a maintenance window, the rule excludes the installation with
`unless on(installation) attribution:maintenance`. A retired installation
never raises this alert.
