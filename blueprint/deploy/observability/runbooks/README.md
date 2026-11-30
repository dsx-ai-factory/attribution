# Attribution Alert Runbooks

This folder holds one runbook for each alert that `nvidia-attribution-monitoring`
renders from an installation expectations file. Each runbook states what the
alert means, its parameters, the checks to run in order, how to confirm
recovery, and how maintenance and retirement affect it.

## Alerts

| Alert | Severity | Source | Runbook |
| --- | --- | --- | --- |
| `AttributionNotReporting` | page | Prometheus | [not-reporting](not-reporting.md) |
| `AttributionPassFailing` | page | Prometheus | [pass-failing](pass-failing.md) |
| `AttributionStalled` | page | Prometheus | [stalled](stalled.md) |
| `AttributionPassHung` | page | Prometheus | [pass-hung](pass-hung.md) |
| `AttributionFallingBehind` | page | Prometheus | [falling-behind](falling-behind.md) |
| `AttributionDiscoveryBehind` | ticket | Prometheus | [discovery-behind](discovery-behind.md) |
| `AttributionComponentDown` | page | Prometheus | [component-down](component-down.md) |
| `AttributionComponentNotMonitored` | ticket | Prometheus | [component-not-monitored](component-not-monitored.md) |
| `AttributionDaemonNotReady` | page | Prometheus | [daemon-not-ready](daemon-not-ready.md) |
| `AttributionVersionMismatch` | ticket | Prometheus | [version-mismatch](version-mismatch.md) |
| `AttributionLatencyAboveObjective` | ticket | Prometheus | [latency-above-objective](latency-above-objective.md) |
| `AttributionKafkaLagHigh` | page | Prometheus | [kafka-lag-high](kafka-lag-high.md) |
| `AttributionKafkaUnacknowledgedOld` | page | Prometheus | [kafka-unacknowledged-old](kafka-unacknowledged-old.md) |
| `AttributionKafkaErrors` | ticket | Prometheus | [kafka-errors](kafka-errors.md) |
| `AttributionMaintenance` | info | Prometheus | [maintenance](maintenance.md) |
| `AttributionReportingDropped` | ticket | Prometheus | [reporting-dropped](reporting-dropped.md) |
| `AttributionAlertNoise` | ticket | Prometheus | [alert-noise](alert-noise.md) |
| `AttributionUnexpectedReporter` | ticket | Prometheus | [unexpected-reporter](unexpected-reporter.md) |
| `AttributionServiceNotReady` | page | Prometheus | [service-not-ready](service-not-ready.md) |
| `AttributionServiceRestarting` | ticket | Prometheus | [service-restarting](service-restarting.md) |
| `AttributionServiceProbeFailing` | ticket | Loki | [service-probe-failing](service-probe-failing.md) |
| `AttributionEvidenceLogFlood` | ticket | Loki | [evidence-log-flood](evidence-log-flood.md) |
| `AttributionCollectorDown` | page | Prometheus | [collector-down](collector-down.md) |
| `AttributionExportFailing` | page | Prometheus | [export-failing](export-failing.md) |
| `AttributionMonitoringDown` | page or ticket | Prometheus | [monitoring-down](monitoring-down.md) |
| `AttributionMonitoringConfigFailing` | page | Prometheus | [monitoring-config-failing](monitoring-config-failing.md) |
| `AttributionNotificationsFailing` | page | Prometheus | [notifications-failing](notifications-failing.md) |
| `AttributionWatchdog` | heartbeat | Prometheus | [watchdog](watchdog.md) |
| `AttributionRequiredEvidenceFailing` | page | Loki | [required-evidence-failing](required-evidence-failing.md) |
| `AttributionRequiredOutputFailing` | page | Loki | [required-output-failing](required-output-failing.md) |
| `AttributionReadBackFailing` | ticket | Loki | [read-back-failing](read-back-failing.md) |
| `AttributionCompletenessDrop` | page | Loki | [completeness-drop](completeness-drop.md) |

Prometheus alerts read metric gauges and the `attribution:` series that the
rules record from the expectations file. Loki alerts read the operational
records that your log platform holds, selected by
`{service_name="attribution-records"}` unless you rendered the rules with
another `--records-selector`. Replace that selector in every LogQL query in
these runbooks when you changed it.

## How alerts link here

Render the rules with the base URL where you publish this folder:

```bash
nvidia-attribution-monitoring expectations.yaml --out-dir rules --runbook-url https://<your-host>/runbooks
```

Each alert carries the annotation `runbook_url` set to
`<runbook-url>/<runbook>.md`, such as `https://<your-host>/runbooks/stalled.md`.
A trailing slash on `--runbook-url` is removed. Without the flag, the links
point to `https://example.invalid/runbooks`, which does not resolve. Each alert
also carries a `summary` annotation and, except `AttributionMaintenance`, a
`dedup_key` annotation.

## Alert design rules

The rendered rules follow these rules. Keep them when you change the rules or
the expectations file.

- **Observation-time windows.** Windows count signals by when they were
  observed or ingested, not by when a job started, so a long job cannot make
  an alert flap. Loki windows use the timestamp that the log platform stores
  for each record line; the reference collector in
  [`../reference`](../reference) sets it from `observed_at`.
- **Stable deduplication keys.** Each alert's `dedup_key` is
  `attribution:<scope labels>:<runbook>`, built only from the check and its
  scope, such as `attribution:example-slurm:production:hourly:not-reporting`.
  Routing labels, such as `owner`, are not part of it, so a routing change
  never opens a new incident. Map `dedup_key` to the incident key of your
  paging or ticketing integration.
- **Tier timing.** Each installation's `tier` sets how often its alerts
  evaluate and how many failing evaluations in a row raise them. The pending
  period (`for`) is `(consecutive_checks - 1) × interval`. The window applies
  to the Loki alerts, `AttributionLatencyAboveObjective` and
  `AttributionKafkaErrors`.

  | Tier | Window | Interval | Consecutive checks | Pending (`for`) |
  | --- | --- | --- | --- | --- |
  | `M5` | 30 minutes | 1 minute | 3 | 2 minutes |
  | `M4` | 30 minutes | 5 minutes | 3 | 10 minutes |
  | `M3` (default) | 1 hour | 5 minutes | 4 | 15 minutes |
  | `M2`, `M1` | 3 hours | 5 minutes | 5 | 20 minutes |
  | `M0` | 3 days | 5 minutes | 5 | 20 minutes |

  These are the default tiers. A `tiers` entry in the expectations file
  changes a tier or adds one, so read the configured values when they differ.

  The global alerts on the monitoring path (`AttributionReportingDropped`,
  `AttributionCollectorDown`, `AttributionExportFailing`) evaluate every
  minute with a pending period of 4 minutes. `AttributionMaintenance` has no
  pending period.
- **Maintenance inhibition.** During a window listed under an installation's
  `maintenance`, `AttributionMaintenance` fires with that installation's
  `installation` label. The Prometheus alerts of the installation already
  exclude themselves with `unless on(installation) attribution:maintenance`;
  the Kafka alerts, which are selected by consumer group, use
  `unless on() attribution:maintenance{installation="<installation>"}`.
  The Loki alerts cannot read that series, so configure your alert manager to
  inhibit them, such as with the rule in
  [`../reference/alertmanager.yml`](../reference/alertmanager.yml):

  ```yaml
  inhibit_rules:
    - source_matchers: ['alertname="AttributionMaintenance"']
      target_matchers: ['severity=~"page|ticket"']
      equal: [installation]
  ```

  The global alerts carry no `installation` label, so maintenance of one
  installation never inhibits them.
- **Retired installations.** An installation with `retired: true` never
  alerts. The Prometheus alerts exclude it with
  `unless on(installation) attribution:retired`, and no Loki or Kafka rule is
  rendered for it. Its expectation series stay, so dashboards keep its history.
- **Expected idleness.** A check with `schedule: on_demand` has no deadline,
  so an idle installation never raises `AttributionNotReporting`. A pass that
  finds no work (`no_work`) counts as a success.

## Noise budget

Aim for at most three false pages in 24 hours per installation. A false page
is a `severity="page"` notification that needed no action. Count them per
`installation` label in your alert manager's notification history. The
`AttributionAlertNoise` alert counts the different page alerts each
installation fired in the last 24 hours and raises a ticket above three.

A check's `alerts` field sets how its own alerts reach people: `page` (the
default), `ticket`, or `none`. Use `ticket` or `none` for a test or CI
configuration whose jobs inject errors on purpose; `none` also leaves its
records out of the evidence and delivery alerts.

When an installation exceeds the budget, tune its expectations rather than
silencing the alert:

1. Identify which alert pages falsely and why, using its runbook.
2. Fix an expectation that does not match how the installation runs: a
   `deadline` shorter than the launcher's real schedule, a `stall_after`
   shorter than the slowest execution, a `catch_up_after` shorter than normal
   discovery lag, a `latency_slo` below what the schedule allows, or a
   `min_completeness` above what conflicts and expected failures allow, or a
   `kafka.max_lag` or `kafka.max_unacknowledged_age` below normal operation.
3. Remove an output or source from `required_outputs` or `required_sources`
   when its failure does not need a page.
4. Move the installation to a lower maturity tier, such as from `M4` to `M3`,
   so its alerts wait longer. To change timing for one installation only,
   define a new tier under `tiers` with its own `window`, `interval` and
   `consecutive_checks`, and assign it to that installation.
5. Check the file with `nvidia-attribution-monitoring expectations.yaml --check`,
   render the rules again, and reload Prometheus and the Loki ruler.

Expectations live in monitoring configuration, so none of these changes needs
a Blueprint release.
