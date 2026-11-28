# Alert: AttributionMonitoringConfigFailing

**Severity: page**

Source: Prometheus metrics.

## What the alert means

A program of the monitoring stack failed to evaluate a rule, or failed to load
its rules or configuration. The `job` label names the scrape job of the
program. Alerts that depend on the failing rule or configuration can stay
silent while a problem exists.

The alert covers:

- `prometheus_rule_evaluation_failures_total` and
  `loki_prometheus_rule_evaluation_failures_total`: a rule could not be
  evaluated, such as after a query error or a timeout.
- `prometheus_config_last_reload_successful`,
  `loki_ruler_config_last_reload_successful` and
  `alertmanager_config_last_reload_successful`: the last reload failed, so the
  program runs with its previous configuration.

## Parameters

| Parameter | Value |
| --- | --- |
| Source | Prometheus |
| Expression | `sum by (job) (increase({__name__=~"(loki_)?prometheus_rule_evaluation_failures_total"}[15m])) > 0`, or any of the reload gauges `== 0`. |
| Window | 15 minutes for evaluation failures. |
| Evaluation interval (tier) | 1 minute, in the global alert group. |
| Pending (`for`) | 4 minutes. |
| Labels | `severity="page"`, `job`. |
| Deduplication key | `attribution:<job>:monitoring-config-failing` |
| Expectation fields | None. The alert is global. |

## Steps

1. Find the failing rule group:

   ```promql
   sum by (job, rule_group) (increase({__name__=~"(loki_)?prometheus_rule_evaluation_failures_total"}[15m])) > 0
   ```

2. Read the program's logs for the rule's error message, or the rules page of
   Prometheus, which shows the last error of each rule.

3. For a failed reload, validate the files before you load them again:

   ```bash
   promtool check rules attribution-prometheus-rules.yaml
   amtool check-config alertmanager.yml
   ```

   Render the rules again with `nvidia-attribution-monitoring` when the
   expectations file changed, and check them with `--check` first.

4. Restore the last working file if the new one cannot be fixed at once.

5. Escalate to the owner of the monitoring stack. Include the job, the rule
   group and the error.

## Confirm recovery

The evaluation failures stop increasing, and the reload gauges return to `1`.

## Maintenance and retired installations

The alert has no `installation` label, so neither an `AttributionMaintenance`
inhibition nor `retired: true` affects it.
