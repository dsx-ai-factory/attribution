# Alert: AttributionUnexpectedReporter

**Severity: ticket**

Source: Prometheus metrics.

## What the alert means

A pass finished in the last 24 hours for an installation, path and
configuration (`config`) that no check of the expectations file lists. No
check watches such passes: their failures, stalls and silence raise no other
alert. The alert covers an installation that the expectations file does not
list at all, and a listed installation that runs a configuration or path the
file does not list, such as a renamed configuration file.

What the alert does not mean:

- It does not mean that the passes failed. Any finished pass counts, whatever
  its status.
- It does not fire for a retired installation's listed checks: they stay in
  the expectations file and are expected.

## Parameters

| Parameter | Value |
| --- | --- |
| Source | Prometheus |
| Expression | `max by (installation, path, config) (time() - attribution:pass_last_finished:timestamp < 86400) unless on(installation, path, config) attribution:check_alerting`. The value is the time since the latest pass finished. |
| Window | 24 hours: a daily pass keeps the alert firing, and a check removed from the expectations file stops it a day after its last pass. |
| Evaluation interval (tier) | 1 minute, in the global alert group. |
| Pending (`for`) | 4 minutes. |
| Labels | `severity="ticket"`, `installation`, `path` (when set), `config`. A pass without `[reporting] installation_id` has no `installation` label. |
| Deduplication key | `attribution:<installation>:<path>:<config>:unexpected-reporter` |
| Expectation fields | `installation`, `checks[].config`, `checks[].path`. |

## Steps

1. List the passes that no check watches:

   ```promql
   max by (installation, path, config) (time() - attribution:pass_last_finished:timestamp < 86400)
     unless on(installation, path, config) attribution:check_alerting
   ```

2. Compare each result with the expectations file:
   - The installation is listed, but `config` or `path` differs from its
     checks: the file or the deployment is out of date. `config` is the
     configuration file name without `.toml`; `path` is `[reporting] path`.
     Correct the side that is wrong. The listed check is usually also
     `AttributionNotReporting`.
   - The installation is not listed: add it with its owner, tier and checks,
     or stop the passes if they should not run.
   - `installation` is empty: the passes run without
     `[reporting] installation_id`. Set it.

3. Render the rules again and reload Prometheus.

4. To stop watching an installation, mark it `retired: true` and keep its
   checks, rather than delete it from the file: its passes then stay expected
   and raise no alert.

## Confirm recovery

The query in step 1 returns nothing for the installation once the rules list
its check. The alert resolves at the next evaluation. For a check removed from
the expectations, it resolves 24 hours after the check's last pass.

## Maintenance and retired installations

The alert carries the `installation` label, so the reference Alertmanager
inhibits it during a maintenance window of a listed installation. An
installation that the file does not list has no maintenance window. The
checks of a retired installation stay listed, so its passes never raise it.
