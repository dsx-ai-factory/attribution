# Alert: AttributionVersionMismatch

**Severity: ticket**

Source: Prometheus metrics.

## What the alert means

A component of an installation does not report the target version that the
expectations file names for it under `target_versions`. No
`attribution:running_version` series has the same `installation`,
`component` and `version`.

`attribution:running_version` comes from two metrics:

- `attribution_build_info` (`component="blueprint"`), which Blueprint sets
  when each pass starts, read over the last 7 days.
- `nvidia_attribution_service_version_info`, relabeled as
  `component="attribution_service"`. Your scrape must add `installation`, or
  `service` for a Service that several installations share: its version then
  counts for each installation whose `service` names it.

What the alert does not mean:

- It does not mean that the running version is faulty. It means only that the
  deployment differs from what the owner expects, such as an upgrade that has
  not happened yet or a target that was not updated after one.
- Only `blueprint` and `attribution_service` report their version, so the
  expectations accept target versions for those two components only.

## Parameters

| Parameter | Value |
| --- | --- |
| Source | Prometheus |
| Expression | `attribution:target_version unless on(installation, component, version) attribution:running_version unless on(installation, component, version) (attribution:target_version{component="attribution_service"} * on(installation) group_left(service) attribution:installation_service and on(service, version) nvidia_attribution_service_version_info{service!=""})` |
| Window | Blueprint versions are read over the last 7 days, and only the version each installation reported most recently counts as running, so a replaced version no longer satisfies the target. |
| Evaluation interval (tier) | The tier's `interval`. With the default tiers, 1 minute for `M5` and 5 minutes otherwise. |
| Pending (`for`) | `(consecutive_checks - 1) × interval` of the tier. With the default tiers, 2 minutes (`M5`), 10 minutes (`M4`), 15 minutes (`M3`), 20 minutes (`M2`, `M1`, `M0`). A `tiers` entry in the expectations can change these values. |
| Labels | `severity="ticket"`, `installation`, `component`, `version` (the target), `owner`, `tier`. |
| Deduplication key | `attribution:<installation>:<component>:version-mismatch` |
| Expectation fields | `target_versions`, `service`, `tier`, `maintenance`, `retired`. |

## Steps

1. Compare the target with what runs:

   ```promql
   attribution:target_version{installation="<installation>"}
   attribution:running_version{installation="<installation>"}
   ```

   - No running version for the component: Prometheus receives no version
     metric for it. For Blueprint, check that a pass ran in the last 7 days
     and that its metrics arrive; refer to [not-reporting](not-reporting.md).
     For the Service, check that its `/metrics` scrape carries the
     `installation` label; refer to
     [component-not-monitored](component-not-monitored.md).
   - A different version runs: go to step 2.

2. Confirm the Blueprint version from the records, which carry
   `component_version`:

   ```logql
   {service_name="attribution-records"} | json | installation_id="<installation>" | kind="pass_started"
     | line_format "{{.observed_at}} {{.config}} {{.component_version}} {{.config_fingerprint}}"
   ```

3. Decide which side is wrong:
   - The upgrade is planned but not done: upgrade the component through its
     normal deployment.
   - The deployment is correct and the target is old: update
     `target_versions`, check the file with `--check`, and render the rules
     again.

4. Escalate to the owner of the installation's deployment when the upgrade
   is outside your control.

## Confirm recovery

`attribution:running_version` has a series with the target `version` for the
installation and component. The alert resolves at the next evaluation.

## Maintenance and retired installations

During a maintenance window, the rule excludes the installation with
`unless on(installation) attribution:maintenance`, so an upgrade in progress
does not raise a ticket. A retired installation never raises this alert.
