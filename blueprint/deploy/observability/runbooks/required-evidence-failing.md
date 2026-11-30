# Alert: AttributionRequiredEvidenceFailing

**Severity: page**

Source: Loki records.

## What the alert means

In the tier's window, at least one pass summary of a required evidence source
of an installation had the status `collection_failed`, `unavailable` or
`not_sent`. A pass summary is the `evidence` record without `execution` that
Blueprint writes for each connector at the end of a pass. It carries the most
severe status among the pass's attempts, so one failed attempt makes the
summary fail.

- `collection_failed`: the connector raised an error and returned no
  observations.
- `not_sent`: no entry was accepted, and at least one observation could not
  be validated or sent to the Attribution Service.
- `unavailable`: a configured source was missing or unreadable. No connector
  included with Blueprint reports it yet.

What the alert does not mean:

- Empty evidence is not a failure. `empty`, `partial`, `truncated` and
  `rejected` summaries do not raise it.
- It does not mean that the pass failed. Verdicts can still be returned with
  less evidence.
- Sources that are not listed in `required_sources` never raise it.

## Parameters

| Parameter | Value |
| --- | --- |
| Source | Loki ruler |
| Expression | `sum by (installation_id, evidence_source) (count_over_time(<records> \| json \| installation_id="<installation>" \| kind="evidence" \| execution_context_id="" \| (evidence_source="<source 1>" or evidence_source="<source 2>" ...) \| status=~"collection_failed\|unavailable\|not_sent" [<window>])) > 0` |
| Window | The tier's window: with the default tiers, 30 minutes (`M5`, `M4`), 1 hour (`M3`), 3 hours (`M2`, `M1`), 3 days (`M0`), over the record timestamps that the log platform stores. |
| Evaluation interval (tier) | The tier's `interval`. With the default tiers, 1 minute for `M5` and 5 minutes otherwise. |
| Pending (`for`) | `(consecutive_checks - 1) × interval` of the tier. With the default tiers, 2 minutes (`M5`), 10 minutes (`M4`), 15 minutes (`M3`), 20 minutes (`M2`, `M1`, `M0`). A `tiers` entry in the expectations can change these values. |
| Labels | `severity="page"`, `installation`, `owner`, `installation_id`, `evidence_source`; `alerts="ticket"` on the rule over the records of checks set to `alerts: ticket`, which Alertmanager routes to tickets. |
| Deduplication key | `attribution:<installation_id>:<evidence_source>:required-evidence-failing` |
| Expectation fields | `required_sources`, `checks[].alerts`, `tier`, `retired`. Maintenance applies only through alert manager inhibition. |

## Steps

1. List the pass summaries of the source:

   ```logql
   {service_name="attribution-records"} | json | installation_id="<installation>" | kind="evidence"
     | execution_context_id="" | evidence_source="<source>"
     | line_format "{{.observed_at}} {{.config}} {{.pass_id}} {{.connector}} {{.status}}"
   ```

   The summary's `counts` give the number of attempts with each status, such
   as `counts_contexts_ok` and `counts_contexts_collection_failed`. A few
   failures among many `ok` attempts point to an intermittent backend
   problem; all attempts failing points to configuration or access.

2. Group the failing attempts by reason:

   ```logql
   sum by (status, reason_code, reason_details_http_status, reason_details_endpoint) (count_over_time(
     {service_name="attribution-records"} | json | installation_id="<installation>" | kind="evidence"
     | evidence_source="<source>" | execution_context_id!="" | status=~"collection_failed|unavailable|not_sent" [1h]))
   ```

3. Act on the reason:
   - `http_error` with status 5xx or 429, `backend_unavailable`, `timeout`,
     `connection_failed`: the evidence backend at `reason_details_endpoint`
     is unavailable or overloaded. Compare connector errors:

     ```promql
     sum by (connector, operation, error_type) (increase(attribution_connector_errors_total[1h]))
     ```

   - `http_error` with status 401 or 403: the credential is missing or
     expired, such as the variable named by `token_env`, or an mTLS
     certificate.
   - `missing_file` or `permission_denied`: a local file source is missing or
     unreadable on the host that runs Blueprint.
   - `not_sent` with `ingest_failed`: observations did not reach the
     Attribution Service. Check `attribution_evidence_ingest_failures_total`
     and the Service's availability.

4. Fix what is within your control, such as a credential, a file path or the
   connector configuration, and let the next pass run.

5. Escalate to the evidence backend owner for unavailability or rate limits,
   to the cluster administrator for host file access, and to the Attribution
   Service owner for `not_sent`. Include the source, connector, reason, HTTP
   status, endpoint and time range.

## Confirm recovery

New pass summaries of the source show `ok`, `empty` or `partial`. The alert
resolves only when the last failing summary leaves the tier's window, so a
success after the fix does not clear it at once.

## Maintenance and retired installations

The Loki rule cannot read `attribution:maintenance`. During a window, the
alert still fires unless your alert manager inhibits it with
`AttributionMaintenance` on the `installation` label; refer to
[maintenance](maintenance.md). No rule is rendered for a retired
installation.
