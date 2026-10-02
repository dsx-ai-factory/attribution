# Architecture

## Overview

NVIDIA Attribution is two components plus a set of connector frameworks the Blueprint exposes to operators.

| Component | Role | Language | External integration surface |
|---|---|---|---|
| Attribution Service (`nvidia-attribution-service`) | HTTP REST service. Owns the rules engine. Receives observations, returns one verdict per attributor handle. | Python `>=3.14.6,<3.15`, FastAPI / Uvicorn | HTTP API at /v2/... |
| Attribution Blueprint (attribution-blueprint) | Single-process reference orchestrator. Discovers workloads, collects observations, calls the Service, writes verdicts. | Python 3.11+ | CLI entry: nvidia-attribution-blueprint. Read-side dashboard: nvidia-attribution-blueprint-web. |

The Service does not query schedulers, read logs, or scrape metrics. The Blueprint does. The Service receives normalized observations over HTTP and returns a verdict. That separation is what lets operators run the Service centrally and the Blueprint at the edge of each cluster.

```mermaid
flowchart TD
    subgraph cfg["configuration surfaces"]
        direction LR
        CLI[CLI args<br/>--connector ...]
        ENV[env vars<br/>NVAB_*]
        TOML[TOML file<br/>--config]
    end

    Settings[canonical settings dict<br/>precedence: CLI > env > TOML > defaults]

    Orch([AttributionOrchestrator])

    subgraph fw["connector frameworks"]
        ECA[eca]
        ECASlurm[slurm]
        ECAStatic[static]
        ECAKueue[kueue]
        ECAKai[kai]
        ECAKafka[kafka]
        ECA --> ECASlurm
        ECA --> ECAStatic
        ECA --> ECAKueue
        ECA --> ECAKai
        ECA --> ECAKafka

        Log[log]
        LogLoki[loki]
        LogVictoriaLogs[victorialogs]
        LogLocal[local_file]
        LogKubectl[kubectl_logs]
        Log --> LogLoki
        Log --> LogVictoriaLogs
        Log --> LogLocal
        Log --> LogKubectl

        Met[metrics]
        MetProm[promql]
        Met --> MetProm

        Attr[attribution]
        AttrHTTP[HTTP client]
        Attr --> AttrHTTP

        Out[output]
        OutStdout[stdout]
        OutSqlite[sqlite]
        OutKafka[kafka]
        Out --> OutStdout
        Out --> OutSqlite
        Out --> OutKafka
    end

    Service[attribution service<br/>HTTP v2 API]

    CLI --> Settings
    ENV --> Settings
    TOML --> Settings
    Settings --> Orch
    Orch --> ECA
    Orch --> Log
    Orch --> Met
    Orch --> Attr
    Orch --> Out
    AttrHTTP <-->|observations,<br/>verdict| Service
```

Proposed extensions are documented separately. See the
[KubernetesDaemon reference](https://github.com/dsx-ai-factory/attribution/blob/main/blueprint/src/attribution_blueprint/kubernetes/daemon/docs/README.md)
for durable Pod-to-node placement before post-hoc Kubernetes attribution.

## End-to-end flow for one workload

This is the bounded CLI flow. Long-lived applications can instead use the
[explicit acknowledgement API](https://github.com/dsx-ai-factory/attribution/blob/main/blueprint/docs/kafka_lifecycle.md)
to keep consuming while processing separately, then acknowledge handled work.

1. **Discover.** Execution-context adapters return one or more `ExecutionContext` objects. Slurm queries `sacct`, Kueue and KAI query Kubernetes APIs, Static uses supplied workload metadata, and Kafka reads a bounded batch of completion CloudEvents. Kafka commits offsets per partition before attribution. Only contexts from successfully committed partitions are returned.
2. **Collect.** For each context, every configured log and metric collector runs `collect(ctx)` and returns zero or more `Observation` objects. Each `Observation` carries a `Source` enum value (`applog`, `syslog`, `health_check`, `node_metrics`) and an `entry_timeseries` body; the entry shape is in [Observation entry format](https://github.com/dsx-ai-factory/attribution/blob/main/service/service-app/docs/api/observation-format.md). In batch mode, the orchestrator groups contexts and calls `collect_batch` when available. Other collectors run per context. See [Batch collection](#batch-collection).
3. **Open attributor.** `POST /v2/attributor` creates a per-context handle. On a duplicate-session 409, the connector raises `AttributorConflictError` with the original HTTP error as its cause. The Blueprint preserves the existing session, records that context as `conflicted` in the run statistics and summaries, and continues with other contexts. Retry after the existing session's owner finishes and deletes it.
4. **Submit observations.** Each `Observation` goes via `POST /v2/attributor/{id}/observation`. Individual failures are logged and skipped. A duplicate-observation 409 counts as delivered. Per-connector delivery outcomes land in `ingestion_reports`.
5. **Get verdict.** `GET /v2/attributor/{id}/attribution` returns the raw verdict.
6. **Clean up.** `DELETE /v2/attributor/{id}` for the handle created by this run so later runs don't collide. A failed create does not grant ownership of an existing handle.
7. **Enrich.** The Blueprint's `result.enrich_attribution_result()` maps the service verdict to `(terminal_state, sub_domain)` via `taxonomy.py`, and attaches a `ConnectorReport` per collector.
8. **Write.** Each configured output sink (`stdout`, `sqlite`, `kafka`) persists the enriched result.

The orchestrator counts the contexts of each run in `last_run_stats`, from 0
when the run starts:
`attempted` (the contexts that discovery returned), `started`, `attributed`
(processing ended with a valid result), `succeeded`, `failed` (processing ended
without a valid result, other than a conflict) and `conflicted`. It records whether discovery
completed in `last_run_discovery_complete`, and every attributed or
conflicting context in `last_run_summaries`.
Each summary identifies the context, job, and attempt, with a `status` of
`attributed` or `conflicted`. Attributed entries include verdict fields;
conflict entries include the existing `attributor_id` and do not represent
an attribution verdict. `attributed` means a verdict was obtained; the
`succeeded` counter still requires that at least one output sink accepted it.

The CLI prints these summaries and conflict totals for each run and across
multiple configuration files. After completed discovery, a configuration with
attempted contexts but no successful output exits 1; partial success or no
discovered contexts exits zero. If any adapter reports `discovery_incomplete`,
the CLI exits 1 even when some contexts succeeded. Scheduling systems that need
to detect partial conflicts must inspect the summaries; a zero exit code alone
does not mean every context was attributed. With `--strict`, the CLI also
exits nonzero when any attributed context's `evidence_status` is not
`complete`. See the
[session lifecycle guidance](https://github.com/dsx-ai-factory/attribution/blob/main/blueprint/docs/rest-api.md) for retry and
abandoned-session handling.

`AttributionOrchestrator` takes an optional `observer`, which implements
`attribution_blueprint.observer.PassObserver`, whose methods are the events of
a pass that the orchestrator reports. The observer learns of the exception that
ends a pass, if any, before the caller does. An observer must not change the
pass or raise. When reporting is off, the CLI passes `NO_REPORTING`, whose
methods do nothing. With a reporting `installation_id` set, it passes an
observer that writes the operational status records of the pass and sets its
pass metrics. Such an observer reports one pass only, so the CLI builds an
orchestrator and an observer for each pass.

## Connector frameworks

The Blueprint's configuration model is patterned on Open MPI's Modular Component Architecture (MCA). Frameworks group components by role. Each framework registers at import time.

| Framework | Components today | Shape | Sources |
|---|---|---|---|
| eca (execution context adapter) | slurm, kueue, kai, static, kafka | component-selector | (none) |
| log | loki, victorialogs, local_file, kubectl_logs | per-source component-selector | applog, syslog, health_check |
| metrics | promql | per-source component-selector | node_metrics |
| output | stdout, sqlite, kafka | per-instance component-selector | (none) |
| attribution | (implicit HTTP client) | flat: service_url, timeout_seconds | (none) |
| workload | (no components) | flat: gpus_per_node, used to build service v2 node-to-ranks payload | (none) |
| reporting | (no components) | flat: installation_id, path, log_file; turns on operational status records and pass metrics | (none) |
| collection | (no components) | flat: mode, batch_window_hours, batch_max_contexts | (none) |

Three configuration surfaces feed one canonical settings tree: CLI flags (`--connector eca slurm ids "1,5,7"`), env vars (`NVAB_ECA_SLURM_IDS=...`), and TOML (`[eca.slurm]` with `ids = "1,5,7"`). Precedence: CLI > env > TOML > defaults.

Frameworks and components register with `mca_registry` at import time. A deployment can register additional frameworks and components from its own package before building the pipeline. That is how site-specific connectors plug into the same orchestrator without being part of the Blueprint distribution.

### Batch collection

Per-context collection issues one telemetry query per context. A fleet-scale run over a time range discovers hundreds of contexts whose evidence windows overlap, so the same Loki or PromQL range is read again and again. Batch collection reads each window once.

* **Opt-in.** A collector joins batch mode by exposing `collect_batch(contexts) -> {context_id: [Observation, ...]}`; the orchestrator detects it with `supports_batch_collection` (`connectors/batch.py`). Collectors without it keep running per context inside the same batch.
* **Batches.** With `[collection] mode = "batch"`, the orchestrator orders discovered contexts by `end_time` and cuts a new batch when the end times span more than `batch_window_hours` (default 2, `0` disables the bound) or the batch reaches `batch_max_contexts`. Results are written in batch order.
* **Reports.** A `collect_batch` failure is recorded as an `error` connector report on every context in the batch, and the other collectors still run. A collector that returns no entry for a context reports `observation_count: 0`.
* **Loki.** `LokiConnector.collect_batch` fetches one window per template through `LokiQueryClient`: forward `query_range` requests capped at 30 minutes each, bisection of saturated pages so equal timestamps are never dropped, and one page budget per call with the partial result kept when it runs out. Transient HTTP failures are retried by the session. With `cache_dir` set, a five-minute-bucket range cache means overlapping windows only fetch the buckets they lack. Each context receives the lines from its nodes inside its window (`batch_window_hours` trims it when set). Per-context `collect` reads through the same client.
* **PromQL.** `PromQLMetricsConnector.collect_batch` queries the union of the batch's nodes once per template in `node_chunk_size` chunks, keeps successful chunks when others fail, and slices samples per context by node and by the context window plus `lookahead_seconds`.
* **Slurm time ranges.** `--connector eca slurm start_time ... end_time ...` with batch mode is the batch-processing path for Slurm: discover every attempt that ended in the range, then collect and attribute it in two-hour batches. See [CONFIGURATION.md](../blueprint/docs/CONFIGURATION.md#collection).

## Output schema

The Service returns a raw verdict. The Blueprint enriches it with normalized fields and connector telemetry. Grounded against `src/attribution_blueprint/result.py` and `taxonomy.py`.

| Field | Type | Values |
|---|---|---|
| terminal_state | string | pass, fail, cancelled, expected_failure, unknown |
| sub_domain | string | none, hardware, system_software, application, ambiguous, unattributed, expected, artificial, unclassified, plus cancellation/incomplete variants |
| tenant_sre_action | string | Reserved field that is currently emitted as an empty string. |
| cloud_operator_sre_action | string | Reserved field that is currently emitted as an empty string. |
| connector_reports | list | List of `{connector: str, source: str, status: "ok", "partial" or "error", reason: str, observation_count: int}` |

`terminal_state` and `sub_domain` are mapped from the service verdict via `taxonomy.py`. The mapping is deterministic. Downstream consumers should branch on these normalized fields.

`connector_reports` is the collector coverage record for a run. A collector that raises `PartialCollectionError` retains its available observations and reports `status: "partial"` with a reason. Other collection errors report `status: "error"`. A collector that returned zero observations reports `observation_count: 0`. Observation submission failures after collection are recorded separately in `ingestion_reports`.

## Data sources (V1)

| Source | What it carries | Connectors that emit it |
|---|---|---|
| applog | Application stdout, NCCL output, framework logs from PyTorch and NeMo, anything written by the workload itself | loki, victorialogs, local_file, kubectl_logs (pod stdout) |
| syslog | Kernel ring buffer, XID lines, dmesg, systemd, fabric manager | loki, victorialogs, local_file, kubectl_logs (with a node-agent DaemonSet) |
| health_check | Output of a node health check, such as a Slurm `HealthCheckProgram` or an epilog hook, that reports a node fault after the workload on it ends; collected over the context window plus ten minutes | loki, local_file |
| node_metrics | DCGM counters, NVLink PLR, host-side fabric counters, anything PromQL can query | promql |

Source names are wire-format enum values the Service expects. Each log or metric connector instance produces exactly one `Source`. A backend serving multiple Sources is instantiated once per Source so failure isolation lives at the instance boundary.

## Auth

The Blueprint's `connectors/auth/` package provides two HTTP auth schemes shared by telemetry connectors (Loki, VictoriaLogs, PromQL):

* **Token-based.** Bearer token in the `Authorization` header. Token issuance happens through whatever identity system the operator already runs.
* **mTLS.** Mutual TLS. Client and server certificates configured per connector instance.

The Blueprint attribution client calls the Attribution Service with `service_url`
and `timeout_seconds`; it does not attach bearer-token or mTLS credentials to
Service requests. If a deployment needs auth in front of the Service API,
terminate it outside the Service process, for example at an ingress, gateway, or
sidecar.

## Output backends (V1)

* **stdout.** Prints the enriched result as JSON. Used for one-shot CLI runs and for piping into other tools.
* **sqlite.** Persists the result into a local SQLite database. The schema lives in `blueprint/docs/output_schema.md` and carries three tables (`schema_version`, `execution_context`, `attribution_run`). The read-side `nvidia-attribution-blueprint-web` dashboard queries this database.
* **kafka.** Publishes a result CloudEvent and waits for broker acknowledgement. Uses the optional `kafka` extra and the same connection security settings as the Kafka input adapter.

Multiple sinks can be configured per run. Per-sink failures are isolated. The architecture supports additional sinks (Elasticsearch, downstream HTTP) via the same `OutputConnector` Protocol.
