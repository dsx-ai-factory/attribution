# Attribution capability and operator guidance

This guide is the detailed companion to the README's "What it doesn't do"
section. It is part of the distributed source tree.

## Capability boundaries

* **Attribution is post-hoc, not predictive.** The unit of analysis is a workload that has reached a terminal state. Attribution cannot tell you a node will fail before symptoms appear.
* **Attribution doesn't probe.** It reads the logs and metrics already collected by the operator's stack. It doesn't run `nvidia-smi`, `dcgmi diag`, `nvidia-fielddiag`, or any other diagnostic. Operators run those, and the output may land in syslog or a log store the Blueprint reads, but the running of the command is outside Attribution's scope.
* **Attribution provides evidence. It does not make hardware-call decisions.** The verdict describes the cascade, identifies the root symptom, and names responsible nodes when the evidence supports it. It does not make binary hardware-call decisions (replace, return to service). Those calls are the operator's.
* **Attribution doesn't replace incident management.** A diagnosis is one input to whatever ticketing, paging, and runbook system the operator already runs. It is not itself an incident-management surface.

## Common operator misreads

* **"Fail / hardware" doesn't mean replace the hardware.** It means the cascade's root cause sits in the hardware sub-domain. The operational action that follows is the operator's, not Attribution's.
* **An empty responsible-node list isn't an error.** When the cascade doesn't point at a single node, `responsible_nodes_json` is an empty list. That is honest output, not a failure.
* **An `ambiguous` or `unattributed` `sub_domain` isn't a bug.** When the evidence supports multiple plausible causes, `sub_domain` is `ambiguous`. When the evidence is insufficient to attribute a cause, `sub_domain` is `unattributed`. The distinction tells you whether the uncertainty is multiple causes fitting or insufficient evidence. Both are information, not failure.

## Missing signals and data gaps

Attribution output quality scales with the quantity and coverage of the logs the Service sees. If a signal source is missing entirely, the rules that depended on that source do not fire. A source with no configured collector, such as one with no PromQL backend configured, has no entry in `connector_reports`. When Loki is not reachable, its collector reports `status: "error"` with `observation_count: 0`. When a Loki request fails after an earlier one succeeded, the collector keeps the entries it read and reports `status: "partial"`. When sacct StdOut paths are not resolvable, the collector that reads them skips those paths and still reports `status: "ok"`. Attribution continues on partial evidence by design: if a collector errors or a collected observation fails to reach the Service, the verdict is still issued. Delivery outcomes are recorded in `ingestion_reports`, one entry per connector in the same order as `connector_reports`, and the verdict-level flag is `evidence_status`:

| `evidence_status` | When |
|---|---|
| `complete` | At least one observation was sent, every collector reported `status: "ok"`, and every ingestion report has `status: "ok"`. |
| `partial` | Some collector or ingestion report has a `status` other than `ok`, but at least one connector delivered evidence (an ingestion report with `attempted > 0` and `status` of `ok` or `partial`). |
| `none` | No evidence was confirmed as accepted: the collectors returned no observations, or every ingestion report has `status` of `error` or `empty`. |

**NOTE:** An empty result is not by itself missing or failed evidence. A collector whose queries or reads succeed but return no records reports `status: "ok"` with `observation_count: 0`, and its ingestion report has `status: "empty"`, so `evidence_status` is `partial` or `none`. The source may hold no records for that workload. Check `connector_reports` and `ingestion_reports` for the connector and reason, and the run logs for warnings.

`complete` means that every collector and every ingestion report has `status: "ok"`. It does not prove that every expected log or telemetry record exists: a successful query returns only the records that the source holds. An ingestion report can also be `ok` when the Service discarded some delivered entries, which `dropped` counts by reason. A connector can also skip or cut records without reporting it in `connector_reports`, for example in the cases below. They do not by themselves change its `status`, so `evidence_status` can still be `complete` when that connector delivers any evidence:

* With `previous = true` and no `container`, `kubectl_logs` counts a pod as read with no logs when any of its containers, including init and sidecar containers, has no previous terminated instance, even if another one has.
* When a file's own permissions deny `local_file` reading it, or a directory's own permissions deny listing it, it logs a warning and skips it. It does the same for a `.jsonl` file with a line that is not JSON.
* `local_file` keeps only the last `max_bytes` of each file, and does not log a warning when it cuts a file.
* `loki` and `promql` do not read the `warnings` field of an answer, so an answer that says in `warnings` that it holds only part of the data, such as one from Thanos Query with partial response enabled, does not change their `status`.

Each entry in `ingestion_reports` describes one connector's delivery to the Service:

| Field | Meaning |
|---|---|
| `attempted` | Observations the connector collected, whether or not they were delivered. Invalid observations count here although they are never sent. |
| `failed` | Observations that were not delivered: invalid ones, Service rejections, transport errors and HTTP 5xx responses. A duplicate (HTTP 409) is not treated as a failure: the Service already holds that observation. |
| `rejected` | Observations the Service rejected with an HTTP 4xx status other than a duplicate 409. They are also counted in `failed`. |
| `duplicates` | Observations the Service already held (HTTP 409). They are not counted in `failed` or `rejected`. |
| `invalid` | Observations that failed validation in Blueprint and were never sent. They are also counted in `failed`. |
| `empty` | Delivered observations from which the Service accepted 0 entries. |
| `accepted` | Entries the Service read, summed over delivered observations. |
| `dropped` | Entries the Service discarded, counted by reason. |
| `reason` | The first failure: for a Service rejection, its HTTP status; for an HTTP 5xx, its status and reason phrase; for a transport error, the error text; for an invalid observation, `observation failed validation and was not sent:` followed by each failed field and its error type, such as `body (string_type)`. It does not include the body of a Service error response. When nothing failed and observations were sent but no entries were accepted, it is `service accepted 0 entries`. Otherwise it is empty. |
| `status` | Delivery outcome, one of `ok`, `partial`, `error`, `empty`. See below. |

| `status` | When |
|---|---|
| `ok` | Nothing failed, no delivered observation was empty, and entries were accepted. Duplicates may be present. |
| `partial` | Some observations were delivered with accepted entries, and at least one other failed or was empty. Duplicates may also be present. |
| `error` | Something failed and nothing was delivered with accepted entries. |
| `empty` | Nothing failed and no entries were accepted: every observation sent was empty or a duplicate, or the connector had no observations to send. |

Two further consequences:

* **Coverage matters more than completeness.** Better to have applog from Loki and node_metrics from Prometheus than to wait until syslog is also wired up. Attribution returns a verdict from whatever it has.
* **The `connector_reports` field is the collector coverage record.** A diagnosis that ran with one collector erroring out is honestly different from one that ran with all collectors green. Downstream consumers should inspect `connector_reports`, `ingestion_reports`, `evidence_status`, and the run logs when treating verdicts as evidence.

## Taxonomy: terminal_state and sub_domain

The Blueprint normalizes each diagnosis to a `(terminal_state, sub_domain)` pair and a diagnosis label (`taxonomy.py`). The mapping is deterministic.

| terminal_state | sub_domain | diagnosis |
|---|---|---|
| pass | none | Pass |
| fail | hardware | Hardware Fault |
| fail | system_software | System Software Fault |
| fail | application | Application Fault |
| fail | ambiguous | Ambiguous Fault |
| fail | unattributed | Unattributed |
| cancelled | workload_owner | Cancelled, Workload Owner |
| cancelled | operator | Cancelled, Operator |
| expected_failure | expected | Expected Failure |
| expected_failure | artificial | Expected Failure |
| unknown | unattributed | Unattributed |
| unknown | unclassified | Unattributed |

Downstream consumers should branch on the normalized `terminal_state` and `sub_domain` fields.
