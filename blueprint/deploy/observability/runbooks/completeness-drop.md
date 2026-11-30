# Alert: AttributionCompletenessDrop

**Severity: page**

Source: Loki records.

## What the alert means

In the tier's window, the share of executions of one configuration that were
attributed fell below the installation's `min_completeness`. The denominator
is the distinct executions (`execution.context_id` and `execution.attempt_id`)
with a `context_started` record in the window: the jobs the installation's
passes discovered, within the scope its configuration queries, such as the
Slurm accounts and window that `sacct` reads. The numerator is those of them
with a `context_finished` record whose status is `attributed`: the verdict
reached at least one output. An execution that started before the window and
was attributed in it counts in neither, so it cannot hide a failure among the
executions started in the window. Each execution counts once however often a
pass retried it, so retries and re-attribution never raise the share.

What the alert does not mean:

- It does not measure attribution accuracy. It counts whether verdicts were
  produced and delivered, not whether they are correct.
- Conflicted attempts count as started and not as attributed, so another
  session holding attempts lowers the share.
- With no started execution in the window, such as when passes find no work,
  coverage is unknown, not 100%: there is no share and the alert does not
  fire. A share of 0 does fire.
- Jobs outside the configuration's scope, such as other users' jobs that
  `sacct` does not return, are not in the denominator.

## Parameters

| Parameter | Value |
| --- | --- |
| Source | Loki ruler |
| Expression | `(<distinct attributed and started> or <distinct started> * 0) / <distinct started> < <min_completeness>`, where each distinct count is `count by (installation_id, config) (count by (installation_id, config, execution_context_id, execution_attempt_id) (count_over_time(<records> [<window>])))` |
| Window | The tier's window: with the default tiers, 30 minutes (`M5`, `M4`), 1 hour (`M3`), 3 hours (`M2`, `M1`), 3 days (`M0`). |
| Evaluation interval (tier) | The tier's `interval`. With the default tiers, 1 minute for `M5` and 5 minutes otherwise. |
| Pending (`for`) | `(consecutive_checks - 1) × interval` of the tier. With the default tiers, 2 minutes (`M5`), 10 minutes (`M4`), 15 minutes (`M3`), 20 minutes (`M2`, `M1`, `M0`). A `tiers` entry in the expectations can change these values. |
| Labels | `severity="page"`, `installation`, `owner`, `installation_id`, `config`; `alerts="ticket"` on the rule over the records of checks set to `alerts: ticket`, which Alertmanager routes to tickets. |
| Deduplication key | `attribution:<installation_id>:<config>:completeness-drop` |
| Expectation fields | `min_completeness` (the rule exists only when it is set), `checks[].alerts`, `tier`, `retired`. Maintenance applies only through alert manager inhibition. |

## Steps

1. List the passes in the window with their counts:

   ```logql
   {service_name="attribution-records"} | json | installation_id="<installation>" | config="<config>"
     | kind="pass_finished" | status!="skipped"
     | line_format "{{.observed_at}} {{.pass_id}} {{.status}} attempted={{.counts_attempted}} succeeded={{.counts_succeeded}} failed={{.counts_failed}} conflicted={{.counts_conflicted}}"
   ```

   - `failed` is high: go to step 2.
   - `conflicted` is high: go to step 3.

2. Group the failed executions by stage and reason:

   ```logql
   sum by (status, stage, reason_code) (count_over_time({service_name="attribution-records"} | json
     | installation_id="<installation>" | config="<config>" | kind="context_finished" | status!="attributed" [1h]))
   ```

   - `stage` `attribute` with `verdict_failed` or an HTTP status: the
     Attribution Service did not return verdicts.
   - `stage` `output` with `no_output_accepted`: no output accepted the
     verdicts. Follow [required-output-failing](required-output-failing.md).

   The metrics give the outcomes per installation and cluster:

   ```promql
   sum by (cluster, outcome) (increase(attribution_contexts_total{installation="<installation>"}[1h]))
   ```

3. For conflicts, check whether two launchers, or two configurations with
   overlapping windows, attribute the same jobs. Stop the duplicate launcher
   or separate the windows.

4. If the share is normally below `min_completeness` for this installation,
   such as because some jobs always fail attribution, lower
   `min_completeness` and render the rules again.

5. Escalate to the Attribution Service owner for verdict failures and to the
   output owner for output failures. Include the `pass_id` values, the counts
   and the reason codes.

## Confirm recovery

New passes report `counts_succeeded` close to `counts_attempted`, and the
share over the tier's window rises to or above `min_completeness`. Failed
passes stay in the window until it passes, so recovery shows up to one window
after the cause is fixed.

## Maintenance and retired installations

The Loki rule cannot read `attribution:maintenance`. During a window, the
alert still fires unless your alert manager inhibits it with
`AttributionMaintenance` on the `installation` label; refer to
[maintenance](maintenance.md). No rule is rendered for a retired
installation.
