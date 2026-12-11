# Blueprint Configuration Reference

The blueprint reads configuration from three places:

1. TOML, via `--config ./attribution-blueprint.toml`, `--configs <dir>`, or the default `./attribution-blueprint.toml`
2. environment variables prefixed with `NVAB_`
3. CLI `--connector` assignments

Precedence is `CLI > environment > TOML > built-in defaults`.

For first-time use, create a TOML file and pass per-run job IDs on the CLI.

## Minimal SLURM Config

This is the smallest useful config for attributing real SLURM jobs and keeping results in SQLite:

```toml
[attribution]
service_url = "http://127.0.0.1:8000"
timeout_seconds = 60

[eca]
component = "slurm"

[eca.slurm]
sacct_path = "sacct"
cluster_tz = "America/Los_Angeles"

[workload]
gpus_per_node = 8

[log.applog]
component = "local_file"

[log.applog.local_file]
paths = ["{std_out}", "{std_err}"]

[output.db]
component = "sqlite"

[output.db.sqlite]
path = "./attributions.db"
```

Run it with:

```bash
uv run --project blueprint --frozen nvidia-attribution-blueprint \
  --config ./attribution-blueprint.toml \
  --connector eca slurm ids "123456"
```



## CLI Flags


| Flag                      | Repeatable | Meaning                                                                                                                                                                                                                                        |
| ------------------------- | ---------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `--connector TOKEN...`    | Yes        | Configuration assignment. The last token is the value; earlier tokens form the path. `--connector eca slurm` selects a component, `--connector eca slurm ids "1,5"` sets a parameter. End a path with `help` to list valid keys at that level. |
| `--config PATH`           | Yes        | TOML config file. When neither `--config` nor `--configs` is given, `./attribution-blueprint.toml` is used if it exists.                                                                                                                       |
| `--configs DIR`           | Yes        | Directory of TOML configs. Runs every top-level `*.toml` file in sorted order, one attribution pass per file. Fails if the directory contains no top-level `.toml` files.                                                                      |
| `--dump-observations DIR` | No         | Write collected observations to `DIR/<ctx-id>.<source>.json` before service-specific adaptation and submission. Multiple observations with the same context ID and source use the same path, so the last one replaces earlier dumps.           |
| `--strict`                | No         | Exit 1 when any verdict has an `evidence_status` other than `complete`, including runs that collected zero observations. Conflicted contexts are not counted. Without it, the exit code ignores `evidence_status`.                             |


Notes:

- Section aliases: `execution_context` is accepted for `eca`, and `logs` for `log`, on the CLI, in environment variables, and in TOML.
- A component-qualified CLI or environment assignment also selects that component. `--connector eca kueue ids "team-a/wl-1"` sets `eca.kueue.ids` and implies `eca.component = "kueue"`. TOML does not imply selection; set `component` explicitly in TOML.
- With `--configs`, environment variables and `--connector` assignments apply to every config file in the run.
- With several config files, Blueprint runs them in order and stops at the first one that fails, with its exit code. The config files after it do not run.



## Required Sections



### `[attribution]`

The blueprint uses this section to call the attribution service.


| Field             | Required        | Default                 | Meaning                                                                                                             |
| ----------------- | --------------- | ----------------------- | ------------------------------------------------------------------------------------------------------------------- |
| `service_url`     | Yes in practice | `http://localhost:8080` | Base URL for the attribution service. Set this explicitly because the service examples normally run on port `8000`. |
| `timeout_seconds` | No              | `60.0`                  | HTTP read timeout for service calls.                                                                                |


For the service v2 request lifecycle and wire schemas, see
[Attribution Service REST API](./rest-api.md).

Example:

```toml
[attribution]
service_url = "http://127.0.0.1:8000"
timeout_seconds = 60
```



### `[eca]` and `[eca.slurm]`

`eca` means execution context adapter. For SLURM, it discovers jobs through `sacct`.


| Field             | Required             | Default                     | Meaning                                                                                                             |
| ----------------- | -------------------- | --------------------------- | ------------------------------------------------------------------------------------------------------------------- |
| `[eca].component` | No                   | `slurm`                     | Selects the execution context adapter: `slurm`, `kueue`, `kai`, `static`, or `kafka`. Defaults to `slurm` when unset.|
| `sacct_path`      | No                   | `sacct`                     | Path to the `sacct` binary. Use an absolute path if `sacct` is not on `PATH`.                                       |
| `cluster_tz`      | Strongly recommended | blueprint host fixed offset | IANA timezone for the SLURM controller, used to anchor naive `sacct` timestamps and preserve regional/DST identity. |
| `ids`             | Per run              | none                        | Comma-separated job IDs. Usually pass this by CLI, not TOML.                                                        |
| `start_time`      | Per run              | none                        | ISO-8601 time for time-range mode.                                                                                  |
| `end_time`        | Per run              | none                        | ISO-8601 time for time-range mode. Required with `start_time`.                                                      |
| `nodelist`        | Per run              | none                        | Optional node or SLURM node range filter for time-range mode.                                                       |


Example:

```toml
[eca]
component = "slurm"

[eca.slurm]
sacct_path = "/usr/bin/sacct"
cluster_tz = "UTC"
```

Runtime selector examples:

```bash
uv run --project blueprint --frozen nvidia-attribution-blueprint --config ./attribution-blueprint.toml \
  --connector eca slurm ids "123456,123457"

uv run --project blueprint --frozen nvidia-attribution-blueprint --config ./attribution-blueprint.toml \
  --connector eca slurm start_time "2026-05-25T00:00:00+00:00" \
  --connector eca slurm end_time "2026-05-25T06:00:00+00:00" \
  --connector eca slurm nodelist "node[001-004]"
```

Runtime selector rules, validated before the run for `slurm`, `kueue`, and `kai`:

- `ids` and `start_time` are mutually exclusive.
- `start_time` and `end_time` must be set together.
- `nodelist` is only valid in time-range mode.
- ISO-8601 times without a UTC offset are interpreted as UTC.

**Cluster Timezone Gotcha**

Set `cluster_tz` whenever the blueprint can run in a different timezone from
slurmctld, the controller's timezone observes daylight-saving changes, or its
UTC offset is not a whole hour. The host fallback loses the regional timezone
identity. If an unconfigured job spans a UTC offset change or uses a non-hour
offset, the blueprint rejects it instead of sending an incorrect timezone to
the Service.

- Symptom: sacct timestamps are shifted by hours, causing attribution windows to miss the real job range.
- How to find the right value: run `timedatectl` on the slurmctld host, or ask cluster ops for the canonical IANA timezone (for example, `America/Los_Angeles` or `UTC`).



### `[eca.kueue]`

Use the Kueue adapter for Kubernetes batch workloads managed by Kueue. It uses
the Kubernetes Python API client, reads Kueue Workload objects, follows owner
references to Job or JobSet pods, and normalizes the result into execution
contexts.

Kueue no longer accepts `kubectl_path`. Remove that key from existing
`[eca.kueue]` configuration; it remains valid only for `kubectl_logs`.

Example:

```toml
[eca]
component = "kueue"

[eca.kueue]
kubeconfig = "/path/to/kubeconfig"
context = "prod-batch"
namespace = "team-a"
timeout_seconds = 60
placement_records_enabled = false
```

Runtime selector examples:

```bash
uv run --project blueprint --frozen nvidia-attribution-blueprint --config ./attribution-blueprint.toml \
  --connector eca kueue ids "team-a/workload-a,team-a/workload-b"

uv run --project blueprint --frozen nvidia-attribution-blueprint --config ./attribution-blueprint.toml \
  --connector eca kueue start_time "2026-05-25T00:00:00+00:00" \
  --connector eca kueue end_time "2026-05-25T06:00:00+00:00" \
  --connector eca kueue nodelist "gpu-node-a,gpu-node-b"
```


| Field                    | Required | Default         | Meaning                                                                                                           |
| ------------------------ | -------- | --------------- | ----------------------------------------------------------------------------------------------------------------- |
| `ids`                    | Per run  | none            | Comma-separated Workload refs. Use `<namespace>/<name>` unless `namespace` is configured.                         |
| `start_time`             | Per run  | none            | ISO-8601 time for time-range mode.                                                                                |
| `end_time`               | Per run  | none            | ISO-8601 time for time-range mode. Required with `start_time`.                                                    |
| `nodelist`               | Per run  | none            | Optional comma-separated Kubernetes node names for time-range mode.                                               |
| `kubeconfig`             | No       | client default  | Optional kubeconfig path. Without an explicit `kubeconfig` or `context`, uses `KUBECONFIG` or `~/.kube/config`, otherwise falls back to in-cluster credentials. |
| `context`                | No       | current context | Optional kubeconfig context name.                                                                                 |
| `namespace`              | No       | all namespaces  | Optional namespace scope. Also allows bare workload names in `ids` mode. Required when `placement_records_enabled` is set. |
| `timeout_seconds`        | No       | `60`            | Timeout for each Kubernetes API request.                                                                          |
| `workload_api_version`   | No       | `kueue.x-k8s.io/v1beta1` | Kueue Workload CRD `<group>/<version>` to read. Set this if the cluster serves a different Workload API version. |
| `placement_records_enabled` | No    | `false`         | Reads retained placement and Workload history from the configured `kubernetes-daemon`; discovery fails if it cannot be read. Requires `namespace`, matching the one namespace the daemon watches. |
| `event_max_age_seconds`  | No       | `3600`          | Skips the Kubernetes Events fallback for Workloads that ended longer ago than this many seconds. |


The baseline Kueue adapter does not require `kubernetes-daemon` or Prometheus. It
uses live Pods and a best-effort Kubernetes Events fallback. If Pods and their
Events are cleaned up before attribution, the execution context can have
missing `nodes` or `pod_names`; downstream node-scoped metrics and deleted Pod
logs will then be incomplete.

#### Kubernetes daemon

`kubernetes-daemon` retains Pod-to-node placement after Kubernetes deletes
the Pods. The same daemon installation, with the corresponding integration
enabled, serves both the Kueue and KAI adapters. See
[Attribute Kueue Workloads](./use-cases/kueue.md#recover-pod-placement-after-deletion)
and [Attribute KAI PodGroups](./use-cases/kai.md#recover-pod-placement-after-deletion)
for build, install, and verification steps, and the
[kubernetes-daemon reference](../src/attribution_blueprint/kubernetes/daemon/docs/README.md)
for architecture, enabling both integrations from one installation, and
troubleshooting.

Point the Kueue adapter at the Service:

```toml
[eca.kueue]
placement_records_enabled = true

[eca.kueue.kubernetes_daemon]
endpoint = "http://attribution-kubernetes-daemon.team-a.svc:8080"
timeout_seconds = 10
```

`endpoint` is required when this section is present; `timeout_seconds`
defaults to `10`. The daemon chart serves plain HTTP without authentication.
Optional `auth` configures requests to a terminating proxy; `mtls` requires an
HTTPS proxy endpoint.

When enabled, daemon lookup is fail-closed. See the
[daemon reference](../src/attribution_blueprint/kubernetes/daemon/docs/README.md)
for transport, retention, and recovery limits.

To recover Job and JobSet placement from retained kube-state-metrics, configure a
Prometheus-compatible endpoint under the Kueue adapter:

```toml
[eca.kueue.prometheus_metrics]
endpoint = "https://mimir.example/prometheus"
cluster = "prod-batch"
cluster_label = "cluster"
timeout_seconds = 60
lookback_padding_seconds = 300
batch_size = 20

[eca.kueue.prometheus_metrics.auth]
type = "token"
token_env = "MIMIR_TOKEN"
org_id = "tenant-a"
```

Fields:


| Field                      | Required | Meaning                                                                                                                                    |
| -------------------------- | -------- | ------------------------------------------------------------------------------------------------------------------------------------------ |
| `endpoint`                 | Yes      | Prometheus-compatible HTTP API base URL.                                                                                                   |
| `cluster`                  | No       | Cluster label value to scope every query. Must be set together with `cluster_label`.                                                       |
| `cluster_label`            | No       | Label name carrying `cluster` on kube-state-metrics series. Must be set together with `cluster`.                                           |
| `auth.type`                | No       | Optional. If present, `token` or `mtls`; same auth fields as Loki and PromQL metrics. Omit the `auth` block for unauthenticated endpoints. |
| `timeout_seconds`          | No       | HTTP timeout. Defaults to `60.0`.                                                                                                          |
| `lookback_padding_seconds` | No       | Seconds padded onto both ends of the Workload interval before querying. Defaults to `300`.                                                 |
| `batch_size`               | No       | Maximum owner Job UIDs included in one shared query. Defaults to `20`.                                                                     |
| `pod_info_metric`          | No       | kube-state-metrics Pod-to-node metric name. Defaults to `kube_pod_info`.                                                                   |
| `pod_labels_metric`        | No       | kube-state-metrics Pod-label metric name. Defaults to `kube_pod_labels`.                                                                   |
| `pod_controller_uid_label` | No       | Prometheus label containing the Pod controller Job UID. Defaults to `label_batch_kubernetes_io_controller_uid`.                            |


`cluster` and `cluster_label` are optional for a single-cluster endpoint, but
must be set together for a shared backend. The source evaluates an instant
`last_over_time` query over the relevant Workload intervals. The adapter
combines owner Job UIDs from every Workload in the run that has one, orders
unique Job UIDs by padded Workload interval, and queries them in
namespace-scoped, bounded batches. The query joins `kube_pod_labels` to
`kube_pod_info` on namespace, Pod name, and Pod UID. For JobSets, the adapter
first resolves the current child Job UIDs from Kubernetes. Configure
kube-state-metrics with:

```text
--metric-labels-allowlist=pods=[batch.kubernetes.io/controller-uid]
```

This exposes `batch.kubernetes.io/controller-uid` as
`label_batch_kubernetes_io_controller_uid`. If a deployment uses a different
converted label name, set `pod_controller_uid_label`.

For the `prometheus-community/kube-state-metrics` chart, the equivalent values
are:

```yaml
metricLabelsAllowlist:
  - pods=[batch.kubernetes.io/controller-uid]
```

When kube-state-metrics is installed as a dependency of the
`prometheus-community/prometheus` chart, nest this under
`kube-state-metrics`. Confirm the running container has the allowlist argument,
then run a Job long enough to cross at least one scrape and verify that this
query is non-empty:

```promql
kube_pod_labels{
  namespace="team-a",
  label_batch_kubernetes_io_controller_uid="<exact Job UID>"
}
```

To prove the fallback rather than live-Pod or daemon recovery, leave
`placement_records_enabled = false`, delete the Pod after the series has been
scraped, and run attribution while the Workload remains available. The
result must contain the original Pod UID and node with
`pod_placements[].source = "prometheus"`. Repeat with a JobSet and retain its
child Job objects so the adapter can resolve their exact UIDs.

Kueue time-range filtering is client-side because the Workload API does not
provide server-side time filtering. The adapter reads pod and node names from
live owned pods and daemon records, then always merges in configured
Prometheus placement data for Workloads with an owner Job (already-known Pod
UIDs take precedence). If nodes or pod names are still missing afterward, it
falls back to querying Kubernetes Events for UID-matched Pod scheduling
evidence, bounded by `event_max_age_seconds`.

Prometheus recovery is bounded by kube-state-metrics scrape cadence and backend
retention. A Pod that exists entirely between scrapes is not recoverable.
JobSet recovery also requires its child Job objects to remain available at
attribution time so their UIDs can be resolved without a name-based metrics
join. If both a JobSet's Pods and child Jobs have been deleted, this UID-safe
Prometheus route returns no placement even when the old metrics remain.

For durable pod-to-node placement, refer to
[Kubernetes daemon](#kubernetes-daemon) above. Keep the daemon's
`integrations.kueue.workloadVersion` (version only, such as `v1beta1`)
consistent with `workload_api_version` (such as `kueue.x-k8s.io/v1beta1`);
both must name a Workload API version that the cluster serves.

The adapter derives `kueue_state` from Kueue conditions, using finished
conditions before evicted, preempted, admitted, quota-reserved, and pending
conditions. For example, a `Finished=True` condition with reason `Succeeded`
becomes `FINISHED_SUCCEEDED`. It also exposes a service-facing `state`.
`FINISHED_SUCCEEDED` is normalized to `COMPLETED`. `FINISHED_FAILED` is
normalized to `TIMEOUT` when its direct Job or a JobSet child Job failed with
reason `DeadlineExceeded`, and otherwise to `FAILED`. A selected pod carrying
either the legacy reason `NodeLost` or a `DisruptionTarget=True` condition with
reason `DeletionByPodGC` normalizes the
service-facing state to `NODE_FAIL`, even when Kueue still reports the workload
as admitted. The same retained PlacementRecord evidence restores `NODE_FAIL`
after Pod deletion, without changing the existing `EVICTED_NODEFAILURES`
mapping. Both
`EVICTED_PREEMPTED` and `PREEMPTED` are normalized to `PREEMPTED`, while
`EVICTED_NODEFAILURES` becomes `NODE_FAIL`. A native `Requeued=True` condition
becomes the existing service state `REQUEUED`. Other eviction reasons (queue
stopped, admission check failed, pods-ready timeout, deactivated, ...)
normalize to the generic service state `EVICTED`, which produces
`Incomplete Info` when no stronger symptoms are available. The original `kueue_state`
remains available in `raw_scheduler_json`.

Kubernetes Job `activeDeadlineSeconds` values are converted from seconds to
the positive integer minutes expected by the Attribution Service, rounding
up. For JobSets, the shortest child-Job deadline is used.

The adapter marks a node as failed when one of its selected pods has a
container with a non-zero terminated exit code or carries either node-loss
signal described above. If more than one node meets that condition,
`failed_node` is the alphabetically first node name so the result is stable
across Kubernetes response orderings.

For a complete runnable configuration, see
[examples/kueue](../examples/kueue/README.md).

### `[eca.kai]`

Use the KAI adapter for Kubernetes workloads scheduled by the KAI scheduler.
It reads KAI `PodGroup` objects, resolves owning `Job`, `JobSet`,
`LeaderWorkerSet`, `PyTorchJob`, `RayJob`, `Deployment`, or
`DynamoGraphDeployment` resources, joins verified member Pods, and normalizes
the result into execution contexts. Batch owners supply terminal `COMPLETED`,
`FAILED`, `TIMEOUT` (for `DeadlineExceeded`, `PreRunningDeadlineExceeded`, or
a `PyTorchJob` whose `Failed` condition reports an exceeded deadline), and
`CANCELLED` (for a stopped `RayJob`) states and end times, while active or
long-running serving workloads (`Deployment`, `LeaderWorkerSet` without a
`Failed` condition, and `DynamoGraphDeployment`) keep an open `RUNNING` window
ending at `now()` (or `NODE_FAIL` when a member Pod reports node loss) while
preserving native rollout or reconciliation status in `owner_state`. See
[Attribute KAI PodGroups](./use-cases/kai.md) for the full use case.

Example:

```toml
[eca]
component = "kai"

[eca.kai]
kubeconfig = "/path/to/kubeconfig"
context = "prod-batch"
namespace = "team-a"
timeout_seconds = 60
placement_records_enabled = false
```

| Field                        | Required | Default         | Meaning                                                                                                                      |
| ----------------------------- | -------- | --------------- | ------------------------------------------------------------------------------------------------------------------------------ |
| `ids`                         | Per run  | none            | Comma-separated PodGroup refs. Use `<namespace>/<name>` unless `namespace` is configured.                                    |
| `start_time`                  | Per run  | none            | ISO-8601 time for time-range mode.                                                                                           |
| `end_time`                    | Per run  | none            | ISO-8601 time for time-range mode. Required with `start_time`.                                                               |
| `nodelist`                    | Per run  | none            | Optional comma-separated Kubernetes node names for time-range mode.                                                          |
| `kubeconfig`                  | No       | client default  | Optional kubeconfig path. Falls back to `KUBECONFIG` or `~/.kube/config`, then in-cluster credentials.                       |
| `context`                     | No       | current context | Optional kubeconfig context name.                                                                                            |
| `namespace`                   | No       | all namespaces  | Optional namespace scope. Also allows bare PodGroup names in `ids` mode. Required when `placement_records_enabled` is set.   |
| `timeout_seconds`             | No       | `60`            | Timeout for each Kubernetes API request.                                                                                     |
| `placement_records_enabled`   | No       | `false`         | Reads retained placement from the configured `kubernetes-daemon`; discovery fails if it cannot be read. Requires `namespace`, matching the one namespace the daemon watches. |

The baseline KAI adapter does not require `kubernetes-daemon`. It uses live
Pods only. If Pods are cleaned up before attribution, the execution context
can have missing `nodes` or `pod_names`.

#### `[eca.kai.kubernetes_daemon]`

The KAI adapter reads from the same `kubernetes-daemon` installation used for
Kueue (see [Kubernetes daemon](#kubernetes-daemon) above), scoped by KAI
PodGroup UID instead of Kueue Workload UID; enable the KAI integration on
that installation. Retained placement recovery through `kubernetes-daemon`
currently covers `Job` and `JobSet` owners; other owner kinds use live Pods
only. Point the adapter at the Service:

```toml
[eca.kai]
namespace = "team-a"
placement_records_enabled = true

[eca.kai.kubernetes_daemon]
endpoint = "http://attribution-kubernetes-daemon.team-a.svc:8080"
timeout_seconds = 10
```

`endpoint` is required when this section is present; `timeout_seconds`
defaults to `10`. `auth` has the same proxy-only behavior as the Kueue daemon
client; it does not enable authentication or TLS on the daemon.

When enabled, daemon lookup is fail-closed. See the daemon reference above for
transport, retention, and recovery limits.

### `[eca.static]`

Use the static adapter for sample data, local smoke tests, or cases where an
operator already has the execution context fields.

Inline context example:

```toml
[eca]
component = "static"

[eca.static]
id = "sample-job"
start_time = "2026-05-25T00:00:00+00:00"
end_time = "2026-05-25T00:30:00+00:00"
timezone = "UTC"
nodes = ["node-a"]
state = "FAILED"
name = "sample-job"
user_name = "alice"
workload_type = "slurm"
workload_framework = "pytorch"
std_out = "docs/sample-data/static/applog/stdout.log"
std_err = "docs/sample-data/static/applog/stderr.log"
```

JSON context list example:

```toml
[eca]
component = "static"

[eca.static]
contexts_path = "path/to/static-contexts.json"
```


| Field                | Required                     | Default            | Meaning                                                                                                                                                                                                                                                         |
| -------------------- | ---------------------------- | ------------------ | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `contexts_path`      | Alternative to inline fields | none               | JSON file containing either a context list or an object with a `contexts` list. Each context requires `id`, `start_time`, `end_time` (timezone-aware), and `nodes`; duplicate `id` values are rejected. Optional `timezone` values are validated as IANA names. |
| `id`                 | No for inline mode           | `static-<hash>`    | Execution context ID. The default hash is derived from `start_time`, `end_time`, and `nodes`.                                                                                                                                                                   |
| `start_time`         | Yes for inline mode          | none               | Timezone-aware ISO-8601 start time.                                                                                                                                                                                                                             |
| `end_time`           | Yes for inline mode          | none               | Timezone-aware ISO-8601 end time.                                                                                                                                                                                                                               |
| `timezone`           | No                           | inferred when safe | IANA timezone used to interpret offsetless evidence. Set it when timestamps use a non-hour numeric offset or the workload uses a regional timezone, such as `Asia/Kolkata` or `America/Los_Angeles`.                                                            |
| `nodes`              | Yes for inline mode          | none               | Node list. Accepts a TOML list or a comma-separated string.                                                                                                                                                                                                     |
| `state`              | No                           | `UNKNOWN`          | Scheduler state sent unchanged as the service workload `status`. This is not the attribution verdict.                                                                                                                                                           |
| `name`               | No                           | none               | Workload name.                                                                                                                                                                                                                                                  |
| `user_name`          | No                           | none               | Workload owner.                                                                                                                                                                                                                                                 |
| `std_out`            | No                           | none               | Path used by local file APPLOG placeholders.                                                                                                                                                                                                                    |
| `std_err`            | No                           | none               | Path used by local file APPLOG placeholders.                                                                                                                                                                                                                    |
| `workload_type`      | No                           | empty string       | Workload type sent unchanged to service v2. The v2 schema accepts any string. Examples include `slurm`, `runai`, and `kueue`; the empty string means unspecified.                                                                                               |
| `workload_framework` | No                           | none               | Optional framework label, such as `pytorch`.                                                                                                                                                                                                                    |
| `attempt_id`         | No                           | `0`                | Attempt key used by outputs.                                                                                                                                                                                                                                    |
| `gpu_count`          | No                           | none               | Optional allocated GPU count used by outputs and the web UI.                                                                                                                                                                                                    |


`state` is an open scheduler string, not a closed enum. Its value can affect
fallback attribution when no stronger log or metric symptom exists. The
current rules treat exactly `COMPLETED` as a successful fallback. Values such
as `FAILED`, `UNKNOWN`, or an unrecognized scheduler-specific state fall back
to `job failed`. Use the scheduler's real state, and do not use `state` to
preselect the desired attribution outcome.

`workload_type` is the legacy free-form workload token sent as `workload.type`.
Scheduler identity comes from the execution context's `scheduler` value, which
Blueprint sends as `workload.scheduler` when it is a supported scheduler
(`slurm`, `kueue`, or `kai`). Other values, such as `static`, are omitted and
the service treats the scheduler as unknown.

### `[eca.kafka]`

Reads job-completion CloudEvents from a Kafka topic. Install the `kafka` extra
(`confluent-kafka`). Each `discover()` reads at most `max_messages`, and the complete
read (assignment and fetching included) is bounded by `discovery_timeout_seconds`.
An empty poll ends discovery only when all assigned partitions have reached
broker end offsets. `poll_timeout_seconds` controls individual polls.

Consumer auto-commit is disabled. Each group resumes its committed offsets;
a new group starts at `earliest`. `latest` is rejected: replaying an unfinished
batch across a rebalance would require extra assignment checkpointing.
Revoked/lost partitions' uncommitted contexts are dropped and replayed by the
next owner. Rebalance callbacks never commit offsets.

Kafka handles connection retries internally. The adapter does not retry reported
consumer errors, seek partitions, or repair a failed consumer. A read/timeout
failure closes the consumer and raises. Create a new adapter to retry from
Kafka's committed offsets. Every discovery closes its consumer before returning,
so attribution runs without holding group membership. Create a new adapter for
each batch; calling discovery again on a closed adapter raises.

Each partition commits independently, because a mixed-partition commit can
partially succeed before raising. At the first commit failure the adapter
closes the consumer and returns only contexts whose commits already succeeded,
as an incomplete discovery; if there are none it raises. A failed
commit's broker outcome can be uncertain, so replay is not guaranteed.

Delivery is best effort: commits happen before attribution. A later attribution
or output failure does not automatically replay the event. Reset group offsets
with Kafka tooling to replay. Long-lived callers can instead use the
[explicit acknowledgement API](kafka_lifecycle.md) to control when offsets advance.

Malformed, filtered, and within-batch duplicate events are intentional skips
and their offsets commit too. Each call logs counts in `last_discovery_stats`
(`consumed`, `accepted`, `filtered`, `malformed`, `redeliveries`, `superseded`, `returned`,
`commit_failed_partitions`, `dropped_partitions`). With [`[reporting]`](#reporting) set,
the `pass_finished` record of a pass whose discovery completes gives the
`filtered`, `malformed`, `redeliveries` and `superseded` counts as `skipped_events`,
as [Skipped events](./operational_status.md#skipped-events) describes. Filtered
event types and their counts appear in `last_unmatched_event_types`. A filtered-only batch succeeds
with zero contexts. The CLI exits 1 on operational or commit failure, including
when it processes a committed subset. A close failure is logged and marks the
batch incomplete without discarding committed contexts or hiding a read error.
Unexpected exceptions propagate; they are not classified as invalid events.

The event `data` object uses ExecutionContext field names: `id`, `start_time`,
`end_time` (with UTC offset) and a non-empty `nodes` list are required;
`job_id`, `attempt_id`, `scheduler`, `state`, `name`, `user_name`,
`workload_framework`, `timezone`, `time_limit`, `gpu_count`, `cancelled_by`,
`failed_nodes`, `failed_node`, `std_out`, `std_err`, `namespace`, `pod_names`,
`pod_nodes`, and `cluster` are optional. `failed_node` is used when `failed_nodes`
is absent or empty; otherwise, the lexicographically first entry in
`failed_nodes` supplies `failed_node`. A `time_limit` of 0 means no limit, and
the context omits it.
CloudEvent `subject`, when it is a non-empty string, is retained as
`event_subject`; any other value is ignored without skipping the event. `cluster`
is retained unchanged; the VictoriaLogs and PromQL connectors query it when
`cluster_from_context` is enabled (see
[Cluster From The Execution Context](#cluster-from-the-execution-context)). `pod_nodes` must be an object whose pod names and node
names are non-empty strings; values are not coerced to strings. See
`tests/fixtures/kafka_completion_events.json`. Send `timezone` as an IANA key
whenever the timestamps' UTC offset is not a whole hour or the job crosses a
DST change; events the service could not place in a timezone are skipped.
Within one run, an exact redelivery (same CloudEvent `source` and `id`) is
dropped, and for repeated events of the same `(scheduler, job_id, attempt_id)`
only the latest
is attributed. Events in earlier runs are not deduplicated. The input preserves
the winning CloudEvent ID and source as `event_id` and `event_source` for
correlation by the output connector. CloudEvent `source` is required and must
be a non-empty string without whitespace.

Deduplication runs after offset commits, on the successfully committed contexts.
Within a partition, latest means highest offset. Across partitions, the last
context in commit order wins and a warning asks operators to check the producer's
message key; Kafka provides no ordering across partitions. Output order follows
when each attempt was first seen in commit order. `redeliveries` counts repeated
CloudEvent `(source, id)` pairs; `superseded` counts different events replaced
for the same attempt.
Kafka output publishes `event_id` as `trigger_event_id`; see
[Kafka result events](output_schema.md#kafka-result-events).
The SQLite output records a later run as another run of the same attempt.
`ids` and time-range selectors are not supported.

```toml
[eca]
component = "kafka"

[eca.kafka]
bootstrap_servers = "broker-1:9092,broker-2:9092"
topic = "job-completions"
group_id = "attribution"
event_types = ["com.example.job.completed.v1"]
security_protocol = "SASL_SSL"
sasl_mechanism = "SCRAM-SHA-512"
sasl_username_env = "KAFKA_USERNAME"
sasl_password_env = "KAFKA_PASSWORD"
```

| Field                        | Required          | Default     | Meaning                                                                                  |
| ---------------------------- | ----------------- | ----------- | ---------------------------------------------------------------------------------------- |
| `bootstrap_servers`          | Yes               | none        | Comma-separated `host:port` list.                                                        |
| `topic`                      | Yes               | none        | Topic carrying the completion events.                                                    |
| `group_id`                   | Yes               | none        | Consumer group. Offsets are tracked per group.                                           |
| `auto_offset_reset`          | No                | `earliest`  | Only `earliest` is supported. |
| `event_types`                | No                | all types   | CloudEvent `type` values to accept.                                                      |
| `scheduler`                  | No                | `kafka`     | Scheduler identity for events whose data has no `scheduler`.                             |
| `workload_type`              | No                | empty       | Workload type sent to the service.                                                       |
| `max_messages`               | No                | `500`       | Maximum messages read per run.                                                           |
| `poll_timeout_seconds`       | No                | `5`         | Timeout for an individual poll; end offsets determine whether the batch is drained.      |
| `discovery_timeout_seconds` | No | `60` | Maximum time for the complete discovery read, including assignment and fetching. |
| `security_protocol`          | No                | `PLAINTEXT` | `PLAINTEXT`, `SSL`, `SASL_PLAINTEXT`, or `SASL_SSL`.                                     |
| `sasl_mechanism`             | With `SASL_*`     | none        | `PLAIN`, `SCRAM-SHA-256`, `SCRAM-SHA-512`, `AWS_MSK_IAM`, or `OAUTHBEARER`.              |
| `sasl_username_env`          | With `PLAIN` / `SCRAM-*` | none | Environment variable holding the SASL username.                                          |
| `sasl_password_env`          | With `PLAIN` / `SCRAM-*` | none | Environment variable holding the SASL password.                                          |
| `ssl_ca_location`            | No                | system CAs  | CA bundle for `SSL` / `SASL_SSL`.                                                        |
| `aws_region`                 | With `AWS_MSK_IAM` | none       | AWS region of the MSK cluster.                                                           |
| `sasl_oauthbearer_token_endpoint_url` | With `OAUTHBEARER` | none | HTTPS URL of the OIDC token endpoint. |
| `sasl_oauthbearer_client_id_env` | With `OAUTHBEARER` | none | Environment variable holding the non-empty OAuth client ID. |
| `sasl_oauthbearer_client_secret_env` | With `OAUTHBEARER` | none | Environment variable holding the non-empty OAuth client secret. |
| `sasl_oauthbearer_scope`     | No                | none        | OAuth scope to request. |
| `https_ca_location`          | No                | system CAs  | CA bundle for the token endpoint (separate from `ssl_ca_location`, which covers the brokers). |

`AWS_MSK_IAM` requires `security_protocol = "SASL_SSL"`, `aws_region`, and the
`kafka-aws` extra (`nvidia-attribution-blueprint[kafka-aws]`). Use the cluster's
[IAM listener](https://docs.aws.amazon.com/msk/latest/developerguide/port-info.html)
bootstrap addresses. Credentials come from the standard AWS credential chain:
environment variables, a shared credentials file, or a container or instance
role. A sidecar can rotate a shared credentials file without restarting the
client; changing another process's environment does not update this client.
Images built from the Blueprint Dockerfile include the `kafka-aws` extra.

```toml
[eca.kafka]
bootstrap_servers = "b-1.example.kafka.us-east-2.amazonaws.com:9098"
topic = "job-completions"
group_id = "attribution"
security_protocol = "SASL_SSL"
sasl_mechanism = "AWS_MSK_IAM"
aws_region = "us-east-2"
```

`OAUTHBEARER` requires `security_protocol = "SASL_SSL"` and an `https` token endpoint.
The client library requests a client-credentials token, caches it, and refreshes it
before it expires. The client ID and secret come from the named environment variables,
never from the TOML file. Some token endpoints require a `sasl_oauthbearer_scope`. On Linux hosts the
client's bundled HTTPS library may not find the system CA store; then set `https_ca_location`
(token endpoint) and `ssl_ca_location` (brokers) to the bundle path, for example
`/etc/ssl/certs/ca-certificates.crt`.

```toml
[eca.kafka]
bootstrap_servers = "broker-1.example.com:9092,broker-2.example.com:9092"
topic = "job-completions"
group_id = "attribution"
security_protocol = "SASL_SSL"
sasl_mechanism = "OAUTHBEARER"
sasl_oauthbearer_token_endpoint_url = "https://idp.example.com/token"
sasl_oauthbearer_client_id_env = "KAFKA_CLIENT_ID"
sasl_oauthbearer_client_secret_env = "KAFKA_CLIENT_SECRET"
sasl_oauthbearer_scope = "kafka"
```

### `[workload]`

This section controls workload shape sent to the attribution service.

**Important:** `workload.gpus_per_node` defaults to `4`. This is also the
ranks-per-node value. In the supported training model, one rank runs on one GPU,
so GPUs per node and ranks per node are the same number. Review this for your
cluster before deploying; mismatches silently break rank-to-node attribution.


| Field           | Required | Default | Meaning                                                                                                                                                                                                                                                                                                                                     |
| --------------- | -------- | ------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `gpus_per_node` | No       | `4`     | GPUs per node (ranks per node). The blueprint uses this to build the service v2 node-to-ranks payload. Default: `4`, applied when this key is unset. **You should review and override this for your cluster.** Clusters with a different GPU count per node will produce incorrect rank-to-node attribution if this is left at the default. |


Example:

```toml
[workload]
gpus_per_node = 8
```

For `nodes = ["node-a", "node-b"]`, the service v2 payload contains
`{"node-a": [0, 1, 2, 3, 4, 5, 6, 7], "node-b": [8, 9, 10, 11, 12, 13, 14, 15]}`.

### `[reporting]`

Optional. With `installation_id` set, Blueprint writes
[operational status records](./operational_status.md), each as one JSON line,
for a log collector to read: a `pass_started` record at the start of each
pass, a `heartbeat` record every `heartbeat_seconds` while the pass runs, a
`context_started` record when processing of an execution begins, an
`evidence` record for each of its evidence sources once that source's
collection ends, an `ingestion` record for each of them that collected
observations, a `context_finished` record when processing of the execution
ends, and a `pass_finished` record when the pass ends, as
[Liveness and progress](./operational_status.md#liveness-and-progress),
[What execution records cover](./operational_status.md#what-execution-records-cover),
[What evidence records cover](./operational_status.md#what-evidence-records-cover),
[What ingestion records cover](./operational_status.md#what-ingestion-records-cover)
and
[How Blueprint ends a pass](./operational_status.md#how-blueprint-ends-a-pass)
describe. The records identify the installation, the pass and its
configuration, execution, evidence and ingestion records also the execution,
and evidence and ingestion records also the evidence source, as
[How a record identifies what it describes](./operational_status.md#how-a-record-identifies-what-it-describes)
explains. When neither the TOML file, the environment nor the CLI sets a
reporting value, Blueprint writes no records and logs nothing about
reporting.

| Field | Required | Default | Meaning |
| --- | --- | --- | --- |
| `installation_id` | Yes, to turn reporting on | None | Stable ID of this deployment, such as `example-slurm`. |
| `path` | No | None | Processing-path label, such as `production` or `test`. Without it, records have no path label, which does not mean `production`. |
| `log_file` | No | Standard error | File that records are appended to. Without it, records go to standard error, among Blueprint's own log lines. |
| `heartbeat_seconds` | No | `60` | Seconds between heartbeat records while a pass runs. |

```toml
[reporting]
installation_id = "example-slurm"
path = "production"
log_file = "/var/log/attribution/records.jsonl"
```

As for every setting, `NVAB_REPORTING_INSTALLATION_ID`, `NVAB_REPORTING_PATH`,
`NVAB_REPORTING_LOG_FILE` and `NVAB_REPORTING_HEARTBEAT_SECONDS` override the
TOML file, and `--connector reporting <key> <value>` overrides both:
`CLI > environment > TOML > built-in defaults`.

Values that Blueprint accepts:

- `installation_id` and `path` are labels: 1 to 64 ASCII letters, digits, `.`,
  `_` and `-`, starting with a letter or digit, with no credential-like text,
  such as an access token. In TOML they are strings, so
  `installation_id = 123` is invalid.
- `log_file` is a string that is not empty. Leave it out to write to standard
  error. Blueprint does not check that it differs from the other files that
  it reads or writes. A record appended to a configuration file makes that
  file invalid TOML: a later run of it stops Blueprint with exit code 2. To
  recover, remove the appended record lines from that file, or restore it, and
  set `log_file` to a file that Blueprint does not read.
- `heartbeat_seconds` is an integer from 10 to 3600. `0` is invalid:
  heartbeats cannot be turned off while reporting is on.
- `path`, `log_file` or `heartbeat_seconds` without `installation_id` is
  invalid.

An invalid value stops Blueprint with exit code 2 before the pass of that
configuration starts. The message names the setting and does not repeat the
value.

Each configuration that does not run because an earlier one failed, as the
notes of [CLI Flags](#cli-flags) say, and whose own settings turn reporting on
gets one `pass_finished` record with status `skipped`, as
[How Blueprint ends a pass](./operational_status.md#how-blueprint-ends-a-pass)
shows. Its settings come from the CLI, the environment and its TOML file, in
the same order as when it runs. A configuration whose TOML file cannot be read
or parsed, including one with an unknown key or component or a section of the
wrong shape, or whose `[reporting]` settings are invalid, gets no record. An
unexpected error while its settings are read also leaves it without a record,
and Blueprint logs a warning that names only the error class. The values of
its other settings are not checked, and Blueprint logs none of them. The exit
code stays that of the configuration that failed.

The records carry the configuration file name without `.toml` as `config`,
such as `hourly` for `hourly.toml`. The name follows the label rules. When it
does not, such as for `nightly run.toml`, the records leave `config` out and
Blueprint logs a warning at the start of the pass. Rename the file to tell
the passes of different configurations apart.

Each record is in the log file as soon as it is written. Rotation by renaming
or removing the file is safe: Blueprint opens the path again before its next
record. With `copytruncate`, a record written between the copy and the
truncation is lost.

A record that is invalid or cannot be built or written is dropped, and the pass continues.
Any other failure while Blueprint reports a pass also counts as one dropped
record, such as a heartbeat thread that cannot start, after which the pass
runs without its periodic heartbeats.
Blueprint logs a warning that names the error class at the first drop for
each log file or standard error, and, when the command ends, unless a signal
such as SIGTERM stops it, how many records each one dropped. Each of these
warnings ends with the `config` of each pass so far whose records go to that
log file or standard error, once each, such as `(config: hourly, nightly)`,
with `none` for a pass whose records carry no `config` and for a configuration
named `none`. With
[metrics](#connector-metrics) on, Blueprint records these metrics:

| Metric | Type | Unit | Labels | Meaning |
| --- | --- | --- | --- | --- |
| `attribution.reporting.dropped` | Counter | `{record}` | None | Operational records that were invalid or could not be built or written; no sample until the process drops a record, so `increase()` does not see the first drop: use the last-drop gauge to detect it |
| `attribution.reporting.last_dropped.timestamp` | Gauge | `s` | None | Unix time of the last drop; no sample until the process drops a record |

On the [built-in scrape endpoint](#built-in-scrape-endpoint) they are
`attribution_reporting_dropped_total` and
`attribution_reporting_last_dropped_timestamp_seconds`.

Reporting does not change attribution when `log_file` names none of the files
that Blueprint reads or writes. With reporting on or off, and when its records
fail, Blueprint selects the same jobs, sends the same requests to
the Attribution Service, writes the same results to its outputs, and ends with
the same exit code or interruption.

#### Signals that reporting reuses

The records and metrics of a pass build on the processing counters and logs
that Blueprint already has, and do not count the same thing twice:

| Existing signal | What it gives | Pass records and metrics |
| --- | --- | --- |
| `AttributionOrchestrator.last_run_stats` | The counts of the executions of each pass, which also decide the exit code | Give these counts as `counts`, with its `attempted` as `discovered` when discovery completed, and as the `attribution.contexts` [progress metrics](#progress-metrics) |
| `incomplete` in the `DiscoveryResult` of each execution context adapter | That discovery did not complete, which also makes the exit code `1` | End the pass `failed` with `discovery_incomplete`, and give `discovered` as `null` |
| `last_discovery_stats` of the Kafka execution context adapter | The events that its last discovery skipped, by reason | Give these counts as `skipped_events` in the `pass_finished` record and as `attribution.discovery.skipped_events` |
| [`attribution.kafka.consumer.skipped`](#kafka-input-consumer-metrics) | `filtered` and `malformed` events of every pass of the process, by topic and partition | Leave it unchanged; `skipped_events` gives the same reasons for one pass |
| [Connector metrics](#connector-metrics), such as `attribution.connector.requests` | Requests, successes and errors of each connector | Leave them unchanged, beside the pass metrics |
| `attribution.reporting.dropped` and `attribution.reporting.last_dropped.timestamp` | Records that reporting dropped | Keep their names and values |
| The `Attribution complete: N/M execution contexts succeeded.` line logged after a pass whose discovery returned executions. With more than one configuration, when none fails and their discovery returned executions, the command then logs one more with the totals of its passes | The executions that discovery returned (`M`) and those that succeeded (`N`) | Leave it unchanged. When discovery completed, `M` is `discovered` and `N` is `succeeded` of the pass. The line with the totals maps to no single pass |

#### Pass metrics

With reporting and [metrics](#connector-metrics) on, Blueprint also records
when each pass started and how it ended. It updates these metrics right after
each `pass_started` and `pass_finished` record; a record that cannot be built
updates none. With reporting off, Blueprint records none of them.

| Metric | Type | Unit | Labels | Meaning |
| --- | --- | --- | --- | --- |
| `attribution.passes` | Counter | `{pass}` | `installation`, `config`, `status`, `reason`, `stage` | Passes that ended, by how their `pass_finished` record says they ended |
| `attribution.pass.last_started.timestamp` | Gauge | `s` | `installation`, `config` | Unix time a pass of the configuration last started |
| `attribution.pass.last_finished.timestamp` | Gauge | `s` | `installation`, `config`, `status` | Unix time a pass of the configuration last ended with this status |

On the built-in scrape endpoint they are `attribution_passes_total`,
`attribution_pass_last_started_timestamp_seconds` and
`attribution_pass_last_finished_timestamp_seconds`.

| Label | Value |
| --- | --- |
| `installation` | The `installation_id` of the records |
| `config` | The `config` of the records. They have none without a configuration file, or when its name is not a label |
| `status` | The status of the `pass_finished` record: `succeeded`, `partial`, `failed`, `interrupted`, `no_work` or `skipped`, as [How a pass ends](./operational_status.md#how-a-pass-ends) defines them |
| `reason` | The [reason code](./operational_status.md#reason-codes) of the `pass_finished` record |
| `stage` | The stage of the `pass_finished` record: `discover`, `collect`, `attribute` or `output` |

`config`, `reason` and `stage` are empty when the records have none, such as
`reason` for a pass that succeeded. Prometheus treats an empty label as absent,
so `reason=""` selects the passes without a reason code.

The metrics carry no `path`, pass ID or other value that changes from run to
run; the records carry those. Each installation and configuration has one
`last_started` series, one `last_finished` series for each status its passes
ended with, other than `skipped`, and one `passes` series for each status,
reason and stage that occurred together. Passes of one installation and
configuration share these series whatever their `path`, and so do
configurations of one installation whose records have no `config`, or that
have the same file name.

To read them:

- The last pass that succeeded is the `last_finished` series with
  `status="succeeded"`. The latest outcome of any status is the `last_finished`
  series of the configuration with the highest value.
- A pass that started and has not ended has a `last_started` later than every
  `last_finished` of its configuration.
- A `skipped` pass is counted in `attribution.passes` and sets neither gauge.
- While the process runs, also while a pass hangs, the gauges it set are in
  every scrape and every push. A killed process sends nothing more, so its pass
  never ends in the metrics: the scrape target is down, or no more values are
  pushed.
- A pushed gauge is current only for a while after each push: 30 seconds in
  the [reference monitoring setup](../deploy/monitoring/README.md), and the
  command pushes every 60 seconds by default. Query it with
  `last_over_time(...[<period>])`, with a period longer than the push interval
  during a run and longer than the time between runs after it, or set
  `OTEL_METRIC_EXPORT_INTERVAL` below `30000`. A receiver can keep showing a
  gauge of an earlier run for its staleness period, such as 5 minutes in
  Prometheus; a sample older than the `last_started` of its configuration
  belongs to an earlier run.
- Like every counter, `attribution_passes_total` has no sample before the first
  pass of a series ends, so `increase()` does not see that pass. Use the
  `last_finished` gauges for the latest outcome.

#### Progress metrics

With reporting and [metrics](#connector-metrics) on, Blueprint also records
the work and progress of each pass. Each gauge shows the running pass of its
configuration, or the last one once it ends. They are not totals across runs:
`attribution.passes` counts the passes, and the records keep the counts of
every pass.

| Metric | Type | Unit | Labels | Meaning |
| --- | --- | --- | --- | --- |
| `attribution.contexts.discovered` | Gauge | `{context}` | `installation`, `config` | Executions that the discovery of the pass returned |
| `attribution.contexts.started` | Gauge | `{context}` | `installation`, `config` | Executions whose processing began |
| `attribution.contexts.finished` | Gauge | `{context}` | `installation`, `config`, `outcome` | Executions whose processing ended, by outcome: `attributed`, `failed` or `conflicted` |
| `attribution.contexts.succeeded` | Gauge | `{context}` | `installation`, `config` | Attributed executions whose result at least one output accepted |
| `attribution.contexts.remaining` | Gauge | `{context}` | `installation`, `config` | `discovered` minus the executions that finished: those waiting and any in processing |
| `attribution.contexts.oldest_remaining_age` | Gauge | `s` | `installation`, `config` | Seconds since discovery returned the executions that remain, measured at each collection |
| `attribution.discovery.skipped_events` | Gauge | `{event}` | `installation`, `config`, `reason` | Events that the discovery of the pass read and did not return on purpose, by reason, as its `pass_finished` record gives them |
| `attribution.pass.last_progress.timestamp` | Gauge | `s` | `installation`, `config` | Unix time the pass last progressed |

On the built-in scrape endpoint they are `attribution_contexts_discovered`,
`attribution_contexts_started`, `attribution_contexts_finished`,
`attribution_contexts_succeeded`, `attribution_contexts_remaining`,
`attribution_contexts_oldest_remaining_age_seconds`,
`attribution_discovery_skipped_events` and
`attribution_pass_last_progress_timestamp_seconds`.

`installation` and `config` are as for the [pass metrics](#pass-metrics).
[Counts](./operational_status.md#counts) defines `discovered`, `started`,
`succeeded` and each `outcome`. The `reason` values of
`attribution.discovery.skipped_events` are `filtered`, `malformed`,
`redeliveries` and `superseded`, as [Skipped events](./operational_status.md#skipped-events)
defines them. They are not the values of the `reason` label of
`attribution.passes`.

Blueprint takes the values from the counts of the records. Right after its
`pass_started` record, a pass shows `started`, `finished` and `succeeded` at 0
and none of an earlier pass's values. When the pass progresses, as
[Liveness and progress](./operational_status.md#liveness-and-progress) defines
it, the gauges show its counts then, as its next heartbeats carry them, and
`last_progress` shows the `progress_at` of those heartbeats. Right after its
`pass_finished` record, they show the `counts` and `skipped_events` of that
record.

A value that Blueprint cannot measure has no series on the scrape endpoint
and no point in a push; it is not shown as 0:

- `discovered`, `remaining` and `oldest_remaining_age` until discovery
  returns, and for the whole pass when discovery raised or did not complete.
  `started`, `finished` and `succeeded` are measured from the start of the
  pass, also when discovery did not complete, since the executions that it
  returned are still processed.
- `oldest_remaining_age` also has no value when nothing remains, and after the
  `pass_finished` record of the pass.
- `attribution.discovery.skipped_events` has no value until the pass ends, nor
  for a reason that its `pass_finished` record does not count: the record has
  no `skipped_events` for an execution context adapter that counts no skipped
  events, and gives a reason as `null` when it is not measured, as
  [Unmeasured counts](./operational_status.md#unmeasured-counts) says.
- `last_progress` has no value until the pass first progresses.

For example, discovery returns ten executions. Four are attributed, one of
them a training job that failed, one gets no valid result, and the sixth is
being collected: `discovered` is 10, `started` 6,
`finished{outcome="attributed"}` 4, `finished{outcome="failed"}` 1 and
`remaining` 5.

To read them with the pass metrics:

| What you see | The pass |
| --- | --- |
| `passes{status="no_work"}` counted and `discovered` 0 | Found nothing to process |
| `last_started` later than every `last_finished`, no `discovered` and no `last_progress` | Running, and discovery has not returned |
| `last_progress` recent and `remaining` falling | Processing and advancing |
| `last_started` later than every `last_finished`, gauges still arriving, `last_progress` old | Running and not advancing, in the stage that [`attribution.pass.running`](#stage-metrics) shows |
| `passes{status="failed", stage="discover"}` counted and no `discovered` | Discovery failed or did not complete: the amount of work is unknown |
| `finished{outcome="failed"}` above 0 after the pass ended | Ended with executions that got no valid result |
| `remaining` above 0 after the pass ended | Ended before it processed every execution, such as after an interrupt |
| No new samples, and `last_started` later than every `last_finished` | Stopped without reporting how the pass ended |

#### Stage metrics

With reporting and [metrics](#connector-metrics) on, Blueprint also records
the stage that each pass is in and how long each stage visit takes. The
stages are `discover`, `collect`, `attribute` and `output`, as
[Stages](./operational_status.md#stages) defines them.

| Metric | Type | Unit | Labels | Meaning |
| --- | --- | --- | --- | --- |
| `attribution.pass.running` | Gauge | `{pass}` | `installation`, `config`, `stage` | 1 for the stage that the running pass of the configuration is in, and 0 for the other stages. 0 for every stage after its `pass_finished` record |
| `attribution.stage.duration` | Histogram | `s` | `installation`, `config`, `stage` | Seconds of one stage visit: the discovery of a pass, or a stage that an execution entered |

On the built-in scrape endpoint they are `attribution_pass_running` and
`attribution_stage_duration_seconds_bucket`,
`attribution_stage_duration_seconds_sum` and
`attribution_stage_duration_seconds_count`.
`installation` and `config` are as for the [pass metrics](#pass-metrics).
Each configuration has 4 `running` series. The duration bucket bounds are
0.1, 0.5, 1, 2.5, 5, 10, 30, 60, 120, 300, 600, 1800 and 3600 seconds.

`attribution.pass.running` shows the stage that the heartbeats of the pass
report, as [Liveness and progress](./operational_status.md#liveness-and-progress)
gives it, from right after its `pass_started` record. With
`attribution.pass.last_progress.timestamp`, it shows where a pass that stopped
advancing waits.

`attribution.stage.duration` records the
[stage durations](./operational_status.md#stage-durations) of the records, in
seconds, one observation for each stage visit:

- `collect`, `attribute` and `output`: once for each of these stages that an
  execution entered, from the `stage_ms` of its `context_finished` record,
  right after that record.
- `discover`: once for each pass that ran, from the `stage_ms` of its
  `pass_finished` record, right after that record, also when discovery raised
  an error.

A record that cannot be built records nothing. Closing the outputs at the end
of a pass is in the `output` of the `pass_finished` record's `stage_ms`, not
in this histogram. Like a counter, the histogram adds up the visits of every
pass of the process; a new pass does not reset it.

#### Evidence metrics

With reporting and [metrics](#connector-metrics) on, Blueprint also counts how
the collection and the ingestion of each evidence source of each execution
ended. It updates these metrics right after each `evidence` and `ingestion`
record, with the values of that record; a record that cannot be built updates
none. With reporting off, Blueprint records none of them.

| Metric | Type | Unit | Labels | Meaning |
| --- | --- | --- | --- | --- |
| `attribution.evidence.collections` | Counter | `{collection}` | `installation`, `config`, `evidence_source`, `status`, `reason` | Collections of an evidence source, by how their `evidence` record says they ended |
| `attribution.evidence.last_collected.timestamp` | Gauge | `s` | `installation`, `config`, `evidence_source`, `status` | Unix time a collection of the evidence source last ended with this status |
| `attribution.evidence.ingestions` | Counter | `{ingestion}` | `installation`, `config`, `evidence_source`, `status` | Ingestions of the observations of an evidence source, by the status of their `ingestion` record |
| `attribution.evidence.last_ingested.timestamp` | Gauge | `s` | `installation`, `config`, `evidence_source`, `status` | Unix time an ingestion of the evidence source's observations last ended with this status |
| `attribution.evidence.observations` | Counter | `{observation}` | `installation`, `config`, `evidence_source`, `outcome` | Observations of the `ingestion` records, by what became of them |
| `attribution.evidence.entries` | Counter | `{entry}` | `installation`, `config`, `evidence_source`, `outcome` | Entries of the `ingestion` records, by what the Attribution Service did with them |

On the built-in scrape endpoint they are
`attribution_evidence_collections_total`,
`attribution_evidence_last_collected_timestamp_seconds`,
`attribution_evidence_ingestions_total`,
`attribution_evidence_last_ingested_timestamp_seconds`,
`attribution_evidence_observations_total` and
`attribution_evidence_entries_total`.

| Label | Value |
| --- | --- |
| `evidence_source` | The `evidence_source` of the record, such as `applog` |
| `status` | The status of the record, as [Record kinds](./operational_status.md#record-kinds) defines it |
| `reason` | The [reason code](./operational_status.md#reason-codes) of the `evidence` record, empty when it has none, as for the [pass metrics](#pass-metrics) |
| `outcome` | For `observations`: `not_sent` for the observations of a `not_sent` record; otherwise `invalid`, `rejected`, `duplicate` or `uncertain`, from the `observations_` count of that name, and `answered` for the others, which the Service answered. For `entries`: `accepted`, `filtered` or `dropped`, from the `entries_` count of that name |

`installation` and `config` are as for the [pass metrics](#pass-metrics), and
[Evidence and ingestion counts](./operational_status.md#evidence-and-ingestion-counts)
defines each count. The `outcome` values of `observations` add up to the
observations collected. An `ingestion` record adds its counts also when they
are 0, and adds nothing for an entry count that is `null`, so `entries` leaves
out the ingestions with an uncertain observation.
Each evidence source of a configuration has at most 4 `last_collected`, 5
`ingestions`, 5 `last_ingested`, 6 `observations` and 3 `entries` series, and
one `collections` series for each status and reason that occurred together.

These metrics count the outcome of each collection and ingestion; the
[connector metrics](#connector-metrics) count the requests behind them. Read
the counters and the pushed gauges as for the
[pass metrics](#pass-metrics), with `last_collected` and `last_ingested` in
place of `last_finished`.

### `[output.<name>]`

Outputs are named instances. The instance name is yours, such as `db`, `console`, or `primary`. The name `component` and names starting with `_` are reserved.

If you omit all output blocks, the blueprint prints one JSON object per verdict to stdout.

SQLite output:

```toml
[output.db]
component = "sqlite"

[output.db.sqlite]
path = "./attributions.db"
```


| Field  | Required | Meaning                                                                                         |
| ------ | -------- | ----------------------------------------------------------------------------------------------- |
| `path` | Yes      | SQLite database file path. Example: `./attributions.db`. Build fails with `MCAError` if absent. |


Stdout output:

```toml
[output.console]
component = "stdout"
```

Multiple outputs can be enabled together:

```toml
[output.console]
component = "stdout"

[output.db]
component = "sqlite"

[output.db.sqlite]
path = "./attributions.db"
```

Kafka output (requires `nvidia-attribution-blueprint[kafka]`; included in the
standard Blueprint Docker image):

```toml
[output.events]
component = "kafka"

[output.events.kafka]
bootstrap_servers = "localhost:9092"
topic = "attribution.run-results"
# For MSK SCRAM, enable these and provide credentials through the environment:
# security_protocol = "SASL_SSL"
# sasl_mechanism = "SCRAM-SHA-512"
# sasl_username_env = "ATTRIBUTION_KAFKA_USERNAME"
# sasl_password_env = "ATTRIBUTION_KAFKA_PASSWORD"
```

| Field | Default | Meaning |
| --- | --- | --- |
| `bootstrap_servers` | Required | Comma-separated Kafka broker addresses. |
| `topic` | Required | Existing result topic; provision it before running. |
| `event_type` | `com.nvidia.attribution.job.attributed.v1` | Result CloudEvent type. |
| `source` | `/attribution/blueprint` | Result CloudEvent source URI-reference. |
| `cluster` | Unset | Fallback when the execution context has no cluster. |
| `max_message_bytes` | `65536` (64 KiB) | Encoded event size limit in 1..1000000000 bytes. Increase for larger results; oversized events fail without truncation. |
| `delivery_timeout_seconds` | `30` | Delivery wait and client retry budget; must be finite and in (0, 2147483.647] seconds. |

Use the same [security settings as Kafka input](#ecakafka), including environment
variable references for SASL credentials, `ssl_ca_location` for a CA file,
`AWS_MSK_IAM` for Amazon MSK, and `OAUTHBEARER` for an OIDC token endpoint. Record overhead and broker/topic size limits
also apply.

For payload fields and delivery guarantees, see
[Kafka result events](output_schema.md#kafka-result-events).

## Log Collection

Log evidence is required for attribution. Logs must either be sent directly to
the Attribution Service or collected by Attribution Blueprint. Attribution
quality is usually poor without at least SYSLOG evidence. APPLOG is output from
workload processes, including application and framework messages. SYSLOG is
node-level operating-system, kernel, and GPU-driver output.

The supported log sources are:

- `applog`, application logs
- `syslog`, system logs

Every log connector sends one `entry_timeseries` entry per line. The entry
shape and the per-source rules for a missing timestamp or node are in
[Observation entry format](../../service/service-app/docs/api/observation-format.md).

The supported log components are:

- `local_file`, read files visible on the blueprint host
- `loki`, query Loki over HTTP
- `victorialogs`, query VictoriaLogs over HTTP using LogsQL
- `kubectl_logs`, collect Kubernetes pod logs for Kueue workloads

Prefer [pre-shaped entries](#pre-shaped-entries) for `local_file`: a path ending in `.jsonl` is read as observation entries, one JSON object per line, each carrying its own timestamp and node. Raw log files are also accepted, as the per-source sections below describe.

### Evidence Coverage


| Logs available to the Attribution Service | Expected coverage                                                                                                                                                                          | Main limitation                                                                                   |
| ----------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ | ------------------------------------------------------------------------------------------------- |
| APPLOG and SYSLOG                         | Recommended for the highest accuracy. SYSLOG provides node and GPU evidence, while APPLOG adds process and framework context plus more visibility into network and communication failures. | Coverage still depends on the events present in the collected logs.                               |
| SYSLOG only                               | Supports most GPU-related attributions from kernel, driver, and node events.                                                                                                               | Application context is absent, and network visibility is reduced.                                 |
| APPLOG only                               | Supports application and framework evidence, including network or communication failures reported in workload output.                                                                      | GPU and hardware attributions may be missed when the relevant evidence exists only in node logs.  |
| No logs                                   | Insufficient evidence for attribution.                                                                                                                                                     | Send logs directly to the Attribution Service or configure Attribution Blueprint to collect them. |


If logs are available for only some workload nodes, attribution has reduced
evidence coverage for the missing nodes and may be unable to assign node
responsibility accurately.

### Pre-shaped Entries

The most explicit way to feed `local_file`. Each line is one entry in the [Observation entry format](../../service/service-app/docs/api/observation-format.md), so the connector does not parse timestamps or infer nodes, and no per-node directories are needed. Works the same for `[log.applog.local_file]` and `[log.syslog.local_file]`:

```toml
[log.syslog.local_file]
paths = ["/data/{job_id}/syslog.jsonl"]
```

```json
{"ts": 1781135403000000000, "resources": [{"kind": "node", "hostname": "node-a"}], "body": "kernel: NVRM: Xid (PCI:0000:0f:00): 79, GPU has fallen off the bus."}
```

- Entries are forwarded as-is, with no timestamp or node rewriting and no time filtering
- Blank lines are ignored
- A file with a line that is not valid JSON is skipped, with a warning naming the file and line
- The service validates the entry shape and rejects the observation if an entry is malformed; per-source rules for `ts` and `resources` are in [Observation entry format](../../service/service-app/docs/api/observation-format.md)
- For `applog`, a `.jsonl` file inside a configured directory is read the same way; for `syslog`, the `.jsonl` file must be the configured path itself, and one found inside a node directory is skipped with a warning
- `max_bytes` and the path placeholders below apply as for raw files

### Local File APPLOG

Use this when SLURM `StdOut` and `StdErr` paths are on a filesystem mounted on the blueprint host.

```toml
[log.applog]
component = "local_file"

[log.applog.local_file]
paths = ["{std_out}", "{std_err}"]
```


| Field       | Required | Default | Meaning                                                                                                                         |
| ----------- | -------- | ------- | ------------------------------------------------------------------------------------------------------------------------------- |
| `paths`     | Yes      | none    | Path templates to read. Accepts a list or a single string.                                                                      |
| `max_bytes` | No       | `2GB`   | Per-file cap. Accepts an integer byte count or a size string such as `500MB` or `2G` (binary multiples, suffixes through `TB`). |


Supported placeholders include:


| Placeholder       | Meaning                                                                     |
| ----------------- | --------------------------------------------------------------------------- |
| `{std_out}`       | Resolved `StdOut` path from `sacct`.                                        |
| `{std_err}`       | Resolved `StdErr` path from `sacct`.                                        |
| `{job_id}`        | Job ID from the execution context. Falls back to the context ID when unset. |
| `{name}`          | SLURM job name.                                                             |
| `{user_name}`     | SLURM user.                                                                 |
| `{start_time_ns}` | Execution context start time in nanoseconds.                                |
| `{end_time_ns}`   | Execution context end time in nanoseconds.                                  |


Scheduler-specific placeholders such as `{array_id}` and `{attempt_index}` are not supported by the local file connector. Use `{std_out}` and `{std_err}` for SLURM output files; the SLURM execution context adapter resolves scheduler filename tokens before the local file connector sees them.

`max_bytes` caps each file by reading the last N bytes. This keeps large training logs from exhausting memory.

If a rendered path is a directory, every regular file directly inside it is read (non-recursive). Paths that do not exist are skipped silently; paths that exist but cannot be read are logged as warnings.

### Local File SYSLOG

Use this for static or mounted node syslogs. Each configured path is a base directory, and each execution-context node must have a matching child directory:

```text
/path/to/syslog/node-a/messages.log
/path/to/syslog/node-b/messages.log
```

```toml
[log.syslog]
component = "local_file"

[log.syslog.local_file]
paths = ["/path/to/syslog"]
```

For an execution context whose `nodes` are `["node-a", "node-b"]`, the connector reads regular files directly under `/path/to/syslog/node-a/` and `/path/to/syslog/node-b/`. Missing per-node directories are logged at debug level; the connector warns when no node directory is found under any configured base path. `max_bytes` behaves as for APPLOG (default `2GB`). Each emitted syslog observation uses `entry_timeseries`: one entry per line, dated from the line's own timestamp and tagged with the directory's node. Lines without a recognizable timestamp are dropped; see [Manually Collected Syslogs](use-cases/manually-collected-syslogs.md#syslog-file-format) for the accepted forms.

A path ending in `.jsonl` is read as [pre-shaped entries](#pre-shaped-entries) instead, with no per-node directories.

### Loki SYSLOG Or APPLOG

Use Loki when system logs or application logs are stored centrally.

Token authentication:

```toml
[log.syslog]
component = "loki"

[log.syslog.loki]
endpoint = "https://loki.example"
query_kwargs = { service_name = "slurm-cluster" }
node_label = "host_name"

[log.syslog.loki.auth]
type = "token"
token_env = "LOKI_TOKEN"
```

Then set the token before running:

```bash
export LOKI_TOKEN="..."
```

mTLS authentication:

```toml
[log.syslog]
component = "loki"

[log.syslog.loki]
endpoint = "https://loki.example"
query_kwargs = { service_name = "slurm-cluster" }

[log.syslog.loki.auth]
type = "mtls"
cert_path = "/etc/attribution/client.crt"
key_path = "/etc/attribution/client.key"
ca_cert_path = "/etc/attribution/ca.crt"
```

Fields:


| Field               | Required      | Meaning                                                                                                                           |
| ------------------- | ------------- | --------------------------------------------------------------------------------------------------------------------------------- |
| `endpoint`          | Yes           | Loki base URL.                                                                                                                    |
| `auth.type`         | Yes           | `token` or `mtls`.                                                                                                                |
| `auth.token_env`    | Yes for token | Environment variable that contains the bearer token.                                                                              |
| `auth.cert_path`    | Yes for mTLS  | Client certificate path.                                                                                                          |
| `auth.key_path`     | Yes for mTLS  | Client private key path.                                                                                                          |
| `auth.ca_cert_path` | No            | CA bundle path.                                                                                                                   |
| `auth.org_id`       | No            | Optional `X-Scope-OrgID` value.                                                                                                   |
| `query_kwargs`      | Usually       | Label values used by bundled LogQL templates.                                                                                     |
| `query`             | No            | Single custom LogQL template. Replaces the bundled templates for this source.                                                     |
| `queries`           | No            | List of custom LogQL templates. Replaces the bundled templates for this source. Takes precedence over `query` when both are set.  |
| `node_label`        | No            | Loki stream label used as the node name, and spliced into each query to scope it to the context's nodes. Defaults to `host_name`. |
| `timeout_seconds`   | No            | HTTP timeout. Defaults to `60.0`.                                                                                                 |


The bundled Loki templates are examples. If your labels are not `service_name`, `app`, or `host_name`, set `query`, `queries`, `query_kwargs`, and `node_label` for your environment.

Custom templates may use `{job_id}` (the provider `run_id`, falling back to the execution context `id`) and any `{key}` supplied in `query_kwargs`. Literal `{` and `}` in LogQL label selectors must be doubled (`{{`, `}}`). A template with any other named placeholder, such as a `{key}` missing from `query_kwargs`, is skipped with a warning, and the collector report is `partial` while another query returns; when every template is skipped, no query runs and the report is `error`.

LogQL queries are paginated backward in time, up to 20 responses of 5000
entries each; entries at a page boundary are deduplicated. The collector report
is `partial` with a reason when a query reaches the page limit, a full page
holds only entries that share one timestamp, or a later request fails after
entries have been fetched. It is also `partial` when a query fails and another
query returns. Available entries are retained. Only transport, HTTP and JSON
errors, including a response without a result list, count as a failed request.
If every attempted query fails, the first request error propagates. Refer to the
[upgrade guide](../../docs/blueprint-upgrading.md#loki-and-promql-partial-collection-reporting) for caller changes.

### VictoriaLogs SYSLOG Or APPLOG

Use VictoriaLogs to collect system or application logs with LogsQL. Authentication
is optional when the endpoint does not require it.

```toml
[log.syslog]
component = "victorialogs"

[log.syslog.victorialogs]
endpoint = "http://127.0.0.1:9428"
query_kwargs = { service_name = "example-cluster" }
limit = 5000
node_field = "host_name"
```

Configure APPLOG independently when it uses the same endpoint:

```toml
[log.applog]
component = "victorialogs"

[log.applog.victorialogs]
endpoint = "http://127.0.0.1:9428"
query_kwargs = { service_name = "example-cluster", app = "example-training" }
```

Fields:

| Field | Required | Meaning |
| --- | --- | --- |
| `endpoint` | Yes | VictoriaLogs base URL. |
| `timeout_seconds` | No | HTTP timeout. Defaults to `60.0`. |
| `limit` | No | Maximum records per query response. Defaults to `5000`; must be positive. |
| `max_pages` | No | Maximum responses per query. Defaults to `20`; must be a positive integer. Increase for larger collection windows, at the cost of more requests and memory. |
| `node_field` | No | Row field used as the node name and to scope each query to context nodes. Defaults to `host_name`; set to `""` to disable node filtering and row-based node lookup. |
| `auth.type` | No | Optional `token` or `mtls` authentication. Omit the entire `auth` block for an unauthenticated endpoint. |
| `auth.token_env` | For token | Environment variable containing the bearer token. |
| `auth.cert_path` | For mTLS | Client certificate path. |
| `auth.key_path` | For mTLS | Client private key path. |
| `auth.ca_cert_path` | No | CA bundle path for mTLS. |
| `query_kwargs` | Usually | Values used by the bundled LogsQL templates. |
| `cluster_from_context` | No | When `true`, a non-empty `cluster` on the execution context replaces `query_kwargs.cluster` for that context's `{cluster}` placeholder. Defaults to `false`. |
| `query` | No | One custom LogsQL template replacing the bundled templates for this source. |
| `queries` | No | Custom LogsQL template list replacing the bundled templates; takes precedence over `query`. |

The bundled templates target `service_name`, `app`, `slurm_job_id`, and `host_name`.
Templates may use `{job_id}` (the provider `run_id`, falling back to the execution context `id`) and any `{key}` supplied
in `query_kwargs`. LogsQL queries are paginated backward in time when a response
reaches `limit`; rows at a page boundary are deduplicated. The collector report is
`partial` with a reason when a template argument is missing while another query
returns a response, invalid response records or rows with invalid `_time` or
non-string `_msg` are skipped, the page budget is exhausted, a later request
fails after rows have been fetched, or a saturated response cannot advance past
one timestamp or has no parseable `_time`. Available
entries are retained. When every template is missing an argument, no query runs
and the report is `error`. Other configured queries still run after HTTP errors
or timeouts. If all attempted queries fail without a response, the first request
error propagates. A successful empty query combined with a failed query reports
partial coverage with no observations. Refer to the upgrade guide sections on
[partial collection reporting](../../docs/blueprint-upgrading.md#victorialogs-partial-collection-reporting)
and [query sets where no template renders](../../docs/blueprint-upgrading.md#loki-promql-and-victorialogs-query-sets-where-no-template-renders) for caller changes.

The bundled templates do not use `{cluster}`. A custom template can scope its
query to a cluster with `{cluster}` and a `cluster` entry in `query_kwargs`.
When one deployment receives execution contexts from several clusters, for
example through [`[eca.kafka]`](#ecakafka) events that carry `data.cluster`, set
`cluster_from_context = true` to query each context's own cluster:

```toml
[log.syslog.victorialogs]
endpoint = "http://127.0.0.1:9428"
query = 'cluster:="{cluster}" service_name:="{service_name}"'
query_kwargs = { cluster = "cluster-a", service_name = "example-service" }
cluster_from_context = true
```

A context with `cluster = "cluster-b"` is then queried with `cluster:="cluster-b"`.
A context without a `cluster`, or with an empty one, uses `query_kwargs.cluster`.
Enable the setting only when the context's `cluster` values match the values in
your log fields; see [Cluster From The Execution Context](#cluster-from-the-execution-context).

### HEALTH_CHECK

Use `[log.health_check]` for output from a node health check, such as a Slurm `HealthCheckProgram` or an epilog hook, that reports a node fault after the workload on it has ended. The service's `HEALTH_CHECK` source accepts these lines. The bundled rule set currently has no `HEALTH_CHECK` extractors, so the source only changes a verdict once rules exist for the messages your health check emits.

The source accepts the same `local_file` and `loki` components as `syslog`, with two differences:

- The default collection window is the execution context's interval plus ten minutes, matching the service's own `HEALTH_CHECK` window. A health check that logs a drain a few minutes after the job ends is still collected, and a yearless `Mon DD HH:MM:SS` timestamp on such a line is dated against that extended window rather than the job end.
- Collection runs once, when the context is attributed, and does not wait for the window to close. A line is collected only if it exists by then, so with [`[eca.kafka]`](#ecakafka), where a job-completion event can be attributed seconds after the job ends, run discovery late enough after job end for the health check to have logged. The Blueprint does not reprocess a context later.
- There are no bundled LogQL templates for this source. With `loki`, set `query` or `queries` to the selector your health check logs under; omitting both, setting an empty `queries` list, or giving a blank query is a configuration error.

```toml
[log.health_check]
component = "loki"

[log.health_check.loki]
endpoint = "https://loki.example"
query = '{{service_name="slurm-cluster", syslog_identifier="node-health-check"}}'
node_label = "host_name"

[log.health_check.loki.auth]
type = "token"
token_env = "LOKI_TOKEN"
```

With `local_file`, the layout is the same as [Local File SYSLOG](#local-file-syslog): each configured path is a base directory with one child directory per execution-context node, and every entry is tagged with that directory's node. The service can read a hostname only out of an RFC 3164 line, so this keeps ISO 8601 and RFC 5424 lines. Each line must carry its own timestamp; the service drops an undated `HEALTH_CHECK` entry.

```toml
[log.health_check]
component = "local_file"

[log.health_check.local_file]
paths = ["/path/to/health-check"]   # reads /path/to/health-check/<node>/*
```

### Kubectl Pod Logs

Use `kubectl_logs` to collect pod stdout as APPLOG or SYSLOG observations. It
reads `namespace` and `pod_names` from the execution context and runs
`kubectl logs` for each pod. Entries are attributed to the pod's node via the
context's `pod_nodes` mapping (pod name to node). The Kueue adapter populates all
three fields.

```toml
[log.applog]
component = "kubectl_logs"

[log.applog.kubectl_logs]
kubectl_path = "kubectl"
context = "prod-batch"
container = "trainer"
timestamps = false
previous = false
since_context_start = true
timeout_seconds = 60
```

Fields:


| Field                 | Required | Default         | Meaning                                                                                          |
| --------------------- | -------- | --------------- | ------------------------------------------------------------------------------------------------ |
| `kubectl_path`        | No       | `kubectl`       | Path to the `kubectl` binary.                                                                    |
| `kubeconfig`          | No       | kubectl default | Optional kubeconfig path.                                                                        |
| `context`             | No       | current context | Optional kubeconfig context name.                                                                |
| `container`           | No       | all containers  | Container name. When omitted, logs are read with `--all-containers=true`.                        |
| `timestamps`          | No       | `true`          | Include timestamps in `kubectl logs` output.                                                     |
| `previous`            | No       | `false`         | Read logs from a previous container instance.                                                    |
| `since_context_start` | No       | `false`         | Add `--since-time` using the execution context start time.                                       |
| `max_bytes_per_pod`   | No       | `16MB`          | Tail cap applied to each pod log: a positive integer byte count or a size string such as `16MB`. |
| `timeout_seconds`     | No       | `60`            | Timeout for each `kubectl logs` command.                                                         |


`timestamps`, `previous`, and `since_context_start` accept TOML booleans, or
the strings `true`/`false` (also `yes`/`no`/`1`/`0`) when set from the CLI or
environment.

For APPLOG, set `timestamps = false` when application lines already begin with
a rank prefix such as `[rank 0]`. The current raw-log parser expects that prefix
at the start of the line. A timestamp added by `kubectl` would appear first and
prevent rank parsing. This setting only controls the prefix added by `kubectl`;
the application log itself must still put its rank prefix first.

This connector does not use `{std_out}` or `{std_err}`. Those placeholders are
for local file log collection.

The Kueue adapter and `kubectl_logs` connector are configured independently.
Settings under `[eca.kueue]` are not inherited by
`[log.<source>.kubectl_logs]`. Repeat `kubeconfig` and `context` when both
components must use the same non-default values; `kubectl_path` applies only to
the log connector.

Omitting `max_bytes_per_pod` keeps the default 16 MiB cap. It does not disable
truncation. The current TOML configuration surface supports changing the cap,
but not disabling it entirely. A value that is not a positive size, such as `0`,
`-1` or `true`, is a configuration error.

Each pod's logs are read with one `kubectl logs` command. The collector report
is `partial` with a reason when a pod's output exceeds `max_bytes_per_pod`, or
when a command fails or times out and another pod is read. The logs of pods
whose command succeeds are retained. A pod deleted before its logs are read,
which kubectl answers with `NotFound`, counts as a failed command. With
`previous = true`, kubectl fails for a pod when a container it reads has no
previous terminated instance. That pod counts as read with no logs, like an
empty log, not as a failed command. Without `container`, kubectl reads every
container of the pod, including init and sidecar containers, so a pod adds no
observation when any of its containers has no previous terminated instance,
even if another one has. Set `container` to read one container's previous
instance. When every command fails or times out, the collector report is
`error`. In both cases, the reason counts the pods for each cause:

- `permission denied (Forbidden)` when the Kubernetes API forbids the read;
- `permission denied (Unauthorized)` when kubectl reports that you must be
  logged in to the server;
- `unable to get credentials` when kubectl's credential plugin fails;
- `connection to the server refused` or `unable to connect to the server` when
  kubectl reports that it cannot connect to the API server;
- `exited <code> (<reason>)` with the Kubernetes reason that kubectl prints,
  such as `NotFound`, or `exited <code>` when it prints none;
- `timed out after <seconds>s`;
- `kept the last <bytes> bytes (max_bytes_per_pod)`.

Each failed command logs a warning that names the pod and its cause. The reason
and the warning keep at most the Kubernetes reason from kubectl's error text. A
context with no `pod_names` or no `namespace` runs no command and still reports
`ok` with no observations.
Refer to the
[upgrade guide](../../docs/blueprint-upgrading.md#kubectl-pod-log-read-failures-and-capped-output) for caller changes.

## Metrics Collection

PromQL metrics are optional. Configure them when node metrics are available from Prometheus, Mimir, or a compatible endpoint.

```toml
[metrics.node_metrics]
component = "promql"

[metrics.node_metrics.promql]
endpoint = "https://mimir.example/prometheus"
cluster = "slurm-cluster"
step_seconds = 60

[metrics.node_metrics.promql.auth]
type = "token"
token_env = "MIMIR_TOKEN"
```

Fields:


| Field             | Required | Meaning                                                                                                                 |
| ----------------- | -------- | ----------------------------------------------------------------------------------------------------------------------- |
| `endpoint`        | Yes      | Prometheus-compatible HTTP API base URL.                                                                                |
| `cluster`         | Yes      | Cluster label value used by bundled PromQL templates.                                                                   |
| `cluster_from_context` | No | When `true`, a non-empty `cluster` on the execution context replaces `cluster` for that context's queries. Defaults to `false`. |
| `node_label`      | No       | Label containing node names, used in queries and results. Defaults to `net_host_name`.                                   |
| `cluster_label`   | No       | Label containing the cluster name, used in queries and results. Defaults to `s_cluster`.                                |
| `auth.type`       | No       | Optional. If present, `token` or `mtls`; same auth fields as Loki. Omit the `auth` block for unauthenticated endpoints. |
| `step_seconds`    | No       | Query step size. Defaults to `60`.                                                                                      |
| `timeout_seconds` | No       | HTTP timeout. Defaults to `60.0`.                                                                                       |
| `queries`         | No       | Custom named PromQL templates. These extend the bundled templates and override bundled templates with the same name.    |


Both `node_label` and `cluster_label` must match `^[a-zA-Z_][a-zA-Z0-9_]*$` (unquoted PromQL label names).

The bundled PromQL templates use the configured node and cluster labels. Returned
series must retain the node label. If an aggregation drops the cluster label,
the connector uses the queried cluster value for the observation.

When one deployment receives execution contexts from several clusters, for
example through [`[eca.kafka]`](#ecakafka) events that carry `data.cluster`, set
`cluster_from_context = true`. A context with `cluster = "cluster-b"` is then
queried with `{cluster_label}="cluster-b"`. A context without a `cluster`, or
with an empty one, uses the configured `cluster`, so `cluster` stays required.
The setting is also available as
`--connector metrics node_metrics promql cluster_from_context true` or
`NVAB_METRICS_NODE_METRICS_PROMQL_CLUSTER_FROM_CONTEXT=true`.

Each template may use `{name}` (the template's own name), `{cluster}` (the
queried cluster value), `{nodes}` (an RE2-escaped alternation of the context's node
names; use a backtick raw string, or double quotes only for hostnames without regex metacharacters),
`{node_label}`, and `{cluster_label}` (the configured label names).
Literal `{` and `}` in PromQL label selectors must be doubled (`{{`, `}}`).
A template with a named placeholder not listed here is skipped with a warning, and the
collector report is `partial` while another query returns; when every template
is skipped, no query runs and the report is `error`.
Existing custom queries with literal label names still work; use the label
placeholders when a query should follow the configured mapping. For example:

```toml
[metrics.node_metrics.promql.queries]
up = 'max by ({node_label}) ({name}{{{cluster_label}="{cluster}", {node_label}=~`{nodes}`}}) == 0'
```

The collector report is `partial` with a reason when a query fails and another
query returns. The series of the queries that returned are retained. A query
fails on a transport, HTTP or JSON error, or on a response without usable
success: a status other than `success`, a body that is not a JSON object, or a
success without a result list. If every attempted query fails, the first error
propagates. Refer to the
[upgrade guide](../../docs/blueprint-upgrading.md#loki-and-promql-partial-collection-reporting) for caller changes.

### Using VictoriaMetrics

VictoriaMetrics exposes the same `/api/v1/query_range` API as Prometheus, so use
the `promql` connector and the base URL of its query endpoint (for a single-node
deployment, `http://localhost:8428`). No separate client is needed. Omit the
`auth` block for a no-auth deployment. To map different metric labels:

```toml
[metrics.node_metrics]
component = "promql"

[metrics.node_metrics.promql]
endpoint = "http://localhost:8428"
cluster = "example-cluster"
node_label = "hostname"
cluster_label = "cluster"
```

The same mapping is available through
`--connector metrics node_metrics promql node_label hostname` and
`--connector metrics node_metrics promql cluster_label cluster` (or
`NVAB_METRICS_NODE_METRICS_PROMQL_NODE_LABEL` and
`NVAB_METRICS_NODE_METRICS_PROMQL_CLUSTER_LABEL`). See the complete
[VictoriaMetrics example](../examples/victoriametrics.toml), which uses a static
workload context; adjust its nodes and time window to match your data.

### Cluster From The Execution Context

The VictoriaLogs and PromQL connectors accept `cluster_from_context`. It is off
by default because only some execution-context adapters set `cluster`, and the
value must equal the field or label value in your telemetry. The Kafka adapter
copies `data.cluster` unchanged, and a static `contexts_path` file passes
through any `cluster` key. The Slurm, Kueue, and KAI adapters do not set it, so
their contexts always use the configured value. A context `cluster` that
contains a quote, backslash, or control character is rejected: the connector
reports an error for that context instead of querying another cluster.

## Connector Metrics

Connector metrics use the OpenTelemetry metrics API. They are off by default.
The API does nothing unless you configure an OpenTelemetry SDK.

| Metric | Type | Unit | Labels | Meaning |
| --- | --- | --- | --- | --- |
| `attribution.connector.requests` | Counter | `{request}` | `connector`, `operation` | Requests started |
| `attribution.connector.successes` | Counter | `{request}` | `connector`, `operation` | Requests that succeeded |
| `attribution.connector.errors` | Counter | `{request}` | `connector`, `operation`, `error.type` | Requests that failed |
| `attribution.connector.response.size` | Counter | `By` | `connector`, `operation` | Decoded response bytes received |
| `attribution.connector.request.duration` | Histogram | `s` | `connector`, `operation`, and `error.type` for a failed request | Time spent on each request |

The `error.type` value is the HTTP status code or the exception class name. An
exception or an HTTP status of 400 or higher counts as an error. HTTP retries
count once per client call.

| Connector | Operation |
| --- | --- |
| `loki` | `/loki/api/v1/query_range` |
| `victorialogs` | `/select/logsql/query` |
| `promql` | `/api/v1/query` or `/api/v1/query_range` |
| `kubernetes_daemon` | `/v1/placements` or `/v1/history` |
| `kubernetes` | HTTP method, such as `GET` |
| `slurm` | Command name `sacct` |
| `kubectl_logs` | Command name `logs` |
| `attribution_service` | Client method: `create_attributor`, `ingest_observation`, `get_attribution`, or `delete_attributor` |
| `kafka` | `produce` |

HTTP connectors use only the listed URL path suffixes. Other paths use the
uppercase HTTP method, so resource IDs do not become labels.
Response size measures the decoded body, not compressed bytes on the wire.
It includes the body of an error response.
Command calls measure encoded stdout. Streamed HTTP responses omit size.
Kafka output records no response size. Its `error.type` is
`KafkaDeliveryUncertainError` when a write gets no delivery report or a
`_MSG_TIMED_OUT` report, and `KafkaOutputError` for any other delivery report
error. For the cases, refer to
[delivery behavior](output_schema.md#delivery-behavior). Closing the output is
not measured; a record still pending at close belongs to a write that already
raised and was counted then.
Kubernetes watch and log-follow calls record no response size, because their bodies are streams that the metrics must not read.
The Kafka input consumer has its own metrics, described in
[Kafka Input Consumer Metrics](#kafka-input-consumer-metrics).
The `kubernetes-daemon` watch process is not measured because its watch streams are long-lived.

### Query Result Metrics

The Loki, VictoriaLogs, and PromQL connectors also record what each query
returned. These metrics have the same `connector` and `operation` labels as the
request metrics. A query is one template for one execution context, including
all of its pages.

| Metric | Type | Unit | Meaning |
| --- | --- | --- | --- |
| `attribution.connector.query.entries` | Histogram | `{entry}` | Log entries returned by one Loki or VictoriaLogs query, across its pages and before deduplication |
| `attribution.connector.query.pages` | Histogram | `{page}` | Requests issued by one Loki or VictoriaLogs query, including a final empty page |
| `attribution.connector.query.truncations` | Counter | `{query}` | Loki or VictoriaLogs queries that may have left entries unread, counted once per reason |
| `attribution.connector.query.series` | Histogram | `{series}` | Series returned by one successful PromQL query |

The truncation counter has a `reason` label. A query that matches several
reasons is counted once under each of them.

- `page_limit`: the query fetched its page budget of full pages (20 by default;
  VictoriaLogs reads it from `max_pages`). With the default `limit` of 5000, this
  is 100,000 entries. Entries older than the last page, and more entries at its
  oldest timestamp, may be missing from the observation. To avoid it, narrow the
  template query so that it matches fewer entries. For VictoriaLogs, you can
  also raise `limit` if your backend accepts larger responses, or raise
  `max_pages`.
- `missing_timestamp`: a full VictoriaLogs page had no parseable `_time` field,
  or held only malformed records, so the connector cannot request the next page.
- `timestamp_tie`: a full Loki or VictoriaLogs page held only entries with the
  newest timestamp the request could return. The connector cannot page within
  one timestamp, so more entries with that timestamp may be missing. To avoid
  it, narrow the template query; for VictoriaLogs you can also raise `limit`
  above the number of entries per timestamp.
- `request_error`: a Loki or VictoriaLogs request failed after earlier pages had
  succeeded. The query keeps the entries it has. If the first request fails, the
  query records nothing.

The same conditions are also reported as collection issues or warnings. A PromQL query whose API
status is not `success` records no series count; its request metrics record
the call. A scalar or string result also records no series count. A Loki
response without a result list fails its request; its request metrics record
the call.

### Built-in Scrape Endpoint

Install the `metrics` extra. The container image already includes it.
Set `ATTRIBUTION_METRICS_ADDR` to enable the endpoint in the Blueprint CLI:

```bash
uv pip install "nvidia-attribution-blueprint[metrics]"
ATTRIBUTION_METRICS_ADDR=0.0.0.0:9464 \
  nvidia-attribution-blueprint --config ./attribution-blueprint.toml
```

A Prometheus-compatible scraper can read `/metrics` at that address.
The address uses `host:port` form, or `[::1]:9464` for IPv6.
The endpoint is off when the variable is unset or empty.
A short-lived run exits after its last job. A scraper sees its metrics only
while that run is active. To keep a short run's final values, push them as
described in [Push to an OTLP Receiver](#push-to-an-otlp-receiver).

The table below gives the names that the scraper sees for the connector, query
result and push failure metrics. The [`[reporting]`](#reporting) and
[Kafka input consumer](#kafka-input-consumer-metrics) sections give the names
of their metrics. Request labels are `connector`, `operation`, and
`error_type` for failures. A label name with a dot, such as `error.type`, uses
an underscore. Histogram buckets also have the `le` label.
From OpenTelemetry SDK 1.43 on (Prometheus exporter 0.64b0), the exporter also
adds `otel_scope_name="attribution_blueprint"` to every `attribution_*` series,
and `otel_scope_version` and `otel_scope_schema_url` labels with empty values,
which Prometheus treats as absent. The endpoint
also serves series without them: `target_info`, and the `python_*` and, on
Linux, `process_*` series that the Prometheus client library adds for the
process. `target_info` is always 1, and its labels are the resource attributes.
With the [push](#push-to-an-otlp-receiver) on, they are the attributes that the
push sends. Without it, the OpenTelemetry SDK sets them. From OpenTelemetry SDK
1.43 on, they include a `service_instance_id`, by default a random one for each
process. `OTEL_RESOURCE_ATTRIBUTES` can set it as `service.instance.id`.

| OpenTelemetry metric | Prometheus name |
| --- | --- |
| `attribution.connector.requests` | `attribution_connector_requests_total` |
| `attribution.connector.successes` | `attribution_connector_successes_total` |
| `attribution.connector.errors` | `attribution_connector_errors_total` |
| `attribution.connector.response.size` | `attribution_connector_response_size_bytes_total` |
| `attribution.connector.request.duration` | `attribution_connector_request_duration_seconds_bucket`, `attribution_connector_request_duration_seconds_sum`, `attribution_connector_request_duration_seconds_count` |
| `attribution.connector.query.entries` | `attribution_connector_query_entries_bucket`, `attribution_connector_query_entries_sum`, `attribution_connector_query_entries_count` |
| `attribution.connector.query.pages` | `attribution_connector_query_pages_bucket`, `attribution_connector_query_pages_sum`, `attribution_connector_query_pages_count` |
| `attribution.connector.query.truncations` | `attribution_connector_query_truncations_total` |
| `attribution.connector.query.series` | `attribution_connector_query_series_bucket`, `attribution_connector_query_series_sum`, `attribution_connector_query_series_count` |
| `attribution.metrics.push.failures` | `attribution_metrics_push_failures_total` |

The scraper sees `attribution_metrics_push_failures_total` only when the
[push](#push-to-an-otlp-receiver) is also on.

### Push to an OTLP Receiver

Install the `metrics` extra. The container image already includes it.
Set `ATTRIBUTION_METRICS_OTLP_ENDPOINT` to the base URL of a receiver for the
OpenTelemetry Protocol (OTLP) over HTTP that accepts protobuf, such as an
OpenTelemetry Collector:

```bash
uv pip install "nvidia-attribution-blueprint[metrics]"
ATTRIBUTION_METRICS_OTLP_ENDPOINT=http://127.0.0.1:4318 \
  nvidia-attribution-blueprint --config ./attribution-blueprint.toml
```

Blueprint drops trailing slashes from the URL path and adds `/v1/metrics`
unless the path then ends with it. Use the receiver's own URL, not one that
redirects. In OpenTelemetry Python 1.45.2, the version in `blueprint/uv.lock`,
the exporter
[does not follow redirects](https://github.com/open-telemetry/opentelemetry-python/blob/v1.45.2/exporter/opentelemetry-exporter-http-transport/src/opentelemetry/exporter/http/transport/_requests.py#L97)
and
[counts a 3xx response as a success](https://github.com/open-telemetry/opentelemetry-python/blob/v1.45.2/exporter/opentelemetry-exporter-otlp-common/src/opentelemetry/exporter/otlp/common/http.py#L203),
so metrics sent to a redirecting URL are lost without an error. To check
delivery, run one short command and confirm that its metrics, such as
`attribution.connector.requests`, reach the receiver.

The push is off when the variable is unset or empty. A malformed URL stops
the command with exit code 2 before the run starts, and the message does not
repeat the URL. Only the
`nvidia-attribution-blueprint` command reads this variable; the Kubernetes
daemon keeps only its scrape endpoint.

The command pushes in the background every `OTEL_METRIC_EXPORT_INTERVAL`
milliseconds (60,000 by default), and once more when it ends, with anything
recorded since the last push, including after an error or Ctrl-C. The interval
must be a positive, finite number of milliseconds. Zero, a negative number,
`inf` or `nan` stops the command with exit code 2 before the run starts. The
SDK replaces a value that is not a number with the default and logs a warning.
The final push waits at most five seconds. A receiver that is down, refuses the
connection, or does not answer delays the exit by at most that time, and changes
neither the results, the outputs, nor the exit code. The OpenTelemetry SDK may
write its own messages about failed pushes to stderr. Some values can be lost:

- A command stopped by a signal such as `SIGTERM` or `SIGKILL` exits without
  the final push or the warning below, so values recorded since the last push
  are lost.
- Blueprint keeps no queue. A push that still fails after the exporter's own
  retries is dropped, and with deltas its increments are lost, except the
  push failure count described below.

Blueprint counts each push that fails in the counter
`attribution.metrics.push.failures` (unit `{push}`), which exists only when the
push is on. The next push that succeeds carries the count to the receiver,
including the failures of every push dropped since the last success. While a
receiver stays down, every interval sends a push, which carries the count. No
later push can carry a failure of the last push. When the last
push fails, or is still sending when the command exits, Blueprint logs a warning
whose message starts with `the last metrics push`, and keeps the exit code. To
confirm that pushes reach the receiver, use the delivery check earlier in this
section.

The exporter applies the standard `OTEL_EXPORTER_OTLP_HEADERS` (put credentials
here, not in the URL), certificate, client key, client certificate, compression
and timeout settings, and their `OTEL_EXPORTER_OTLP_METRICS_` forms, as well as
`OTEL_METRIC_EXPORT_INTERVAL` and `OTEL_EXPORTER_OTLP_METRICS_TEMPORALITY_PREFERENCE`.
`OTEL_EXPORTER_OTLP_ENDPOINT` and `OTEL_EXPORTER_OTLP_METRICS_ENDPOINT` neither
turn the push on nor redirect it.

Pushed metrics carry the resource attribute
`service.name=attribution-blueprint`, which `OTEL_SERVICE_NAME` replaces, and
the attributes in `OTEL_RESOURCE_ATTRIBUTES`. Blueprint adds no attribute that
changes per process or run, such as the SDK's random `service.instance.id`, so
a receiver that sums deltas adds every run with the same attributes to the same
series. Installations that push to the same receiver must each set a different
`service.namespace` (or `OTEL_SERVICE_NAME`), such as
`OTEL_RESOURCE_ATTRIBUTES=service.namespace=site-a`, or their values are summed
together. Prometheus forms its `job` label from these two attributes; another
attribute keeps installations apart there only if the receiver promotes it to a
label. Never put a per-run value, such as a job ID, in these settings: it
would start new series for every run. The supported setup assumes that runs
with the same resource attributes do not overlap in time. Overlapping runs can
deliver points out of order, and a receiver that converts deltas may drop them:
the OpenTelemetry Collector's
[`deltatocumulative` processor](https://github.com/open-telemetry/opentelemetry-collector-contrib/tree/main/processor/deltatocumulativeprocessor)
drops a point that is not newer than the last one it added to the series, or
that starts before the series started.

Counters and histograms are pushed as deltas, because each run is a new process
whose cumulative values would restart at zero. A receiver that stores them in
Prometheus must convert deltas to cumulative values, for example with the
`deltatocumulative` processor. For a receiver that accepts only cumulative
values, set `OTEL_EXPORTER_OTLP_METRICS_TEMPORALITY_PREFERENCE=cumulative`; each
run's counters then start at zero, so the results are right only when runs with
the same attributes that push to the same receiver do not overlap.

From OpenTelemetry SDK 1.32 on, a push sends the bucket bounds that Blueprint
sets for each histogram. With SDK 1.30, it sends the SDK default bounds, 0 to
10000, and with SDK 1.31, the bounds of the Blueprint histogram that first
records a value, for every histogram. With
`OTEL_EXPORTER_OTLP_METRICS_DEFAULT_HISTOGRAM_AGGREGATION=base2_exponential_bucket_histogram`,
it sends exponential buckets instead.

The push can run beside the scrape endpoint. Use either this push or the
`opentelemetry-instrument` setup below, not both: only the first meter provider
set in a process receives measurements.

### Other OpenTelemetry Exporters

Install `opentelemetry-distro` and an exporter, such as
`opentelemetry-exporter-otlp`. Run the Blueprint command with
`opentelemetry-instrument`. Do not combine this setup with the built-in scrape
endpoint or the push. Leave `ATTRIBUTION_METRICS_ADDR` and
`ATTRIBUTION_METRICS_OTLP_ENDPOINT` unset.

```bash
uv pip install opentelemetry-distro opentelemetry-exporter-otlp
OTEL_SERVICE_NAME=attribution-blueprint \
OTEL_METRICS_EXPORTER=otlp \
OTEL_EXPORTER_OTLP_ENDPOINT=http://127.0.0.1:4317 \
  opentelemetry-instrument nvidia-attribution-blueprint --config ./attribution-blueprint.toml
```

### Kafka Input Consumer Metrics

The `eca.kafka` consumer records these metrics for `discover()` and the
long-lived `open_consumer()` and `open_raw_consumer()` lifecycles described in
[Kafka consumption and acknowledgements](kafka_lifecycle.md). The `lag` and
`position.lag` gauges are reported only by long-lived consumers. A `discover()`
run reads to the end of its partitions and closes, so it has no ongoing lag.

| Metric | Type | Unit | Labels | Meaning |
| --- | --- | --- | --- | --- |
| `attribution.kafka.consumer.consumed` | Counter | `{record}` | `topic`, `partition`, `consumer_group` | Records read from the broker |
| `attribution.kafka.consumer.accepted` | Counter | `{record}` | `topic`, `partition`, `consumer_group` | Valid records returned by `poll()` or added to a `discover()` batch |
| `attribution.kafka.consumer.raw.delivered` | Counter | `{record}` | `topic`, `partition`, `consumer_group` | Undecoded records returned by `poll_raw()`, including malformed payloads and tombstones |
| `attribution.kafka.consumer.skipped` | Counter | `{record}` | `topic`, `partition`, `consumer_group`, `reason` | Records skipped as `filtered` or `malformed` |
| `attribution.kafka.consumer.acknowledged` | Counter | `{record}` | `topic`, `partition`, `consumer_group` | Receipts acknowledged for the first time |
| `attribution.kafka.consumer.commits` | Counter | `{commit}` | `topic`, `partition`, `consumer_group` | Offset commits that the broker confirmed |
| `attribution.kafka.consumer.commit.errors` | Counter | `{commit}` | `topic`, `partition`, `consumer_group`, `error.type` | Offset commits that failed or have an uncertain outcome |
| `attribution.kafka.consumer.errors` | Counter | `{error}` | `topic`, `consumer_group`, `error.type` | Errors returned by a poll, other than end of partition |
| `attribution.kafka.consumer.rebalances` | Counter | `{partition}` | `topic`, `partition`, `consumer_group`, `change` | Partitions `assigned`, `revoked`, or `lost` in rebalance callbacks |
| `attribution.kafka.consumer.lag` | Gauge | `{record}` | `topic`, `partition`, `consumer_group` | High watermark minus the committed offset |
| `attribution.kafka.consumer.position.lag` | Gauge | `{record}` | `topic`, `partition`, `consumer_group` | High watermark minus the consumer's fetch position |
| `attribution.kafka.consumer.unacknowledged` | Gauge | `{record}` | `topic`, `partition`, `consumer_group` | Records returned by `poll()` or `poll_raw()` that the caller has not acknowledged |
| `attribution.kafka.consumer.oldest_unacknowledged.age` | Gauge | `s` | `topic`, `partition`, `consumer_group` | Time since the earliest unacknowledged record was returned by `poll()` or `poll_raw()`, or 0 |

`consumer_group` is the configured `group_id`. For a commit error, `error.type`
is the exception class name. For a poll error, it is the Kafka error name, such
as `_TRANSPORT`.

Gauges report only the partitions that the consumer currently owns, and stop
when the consumer closes. The connector computes them from state that the
polling thread publishes, and never contacts the broker when the metrics are
read:

- The high watermark is the client's cached value from its latest fetch. The
  fetch position is the client's local position. The connector refreshes both
  while the owner thread polls, at most once every 5 seconds.
- The committed offset starts at the group's committed offset, which the
  polling thread reads from the broker once after it receives the partition.
  After the consumer commits, it is the offset of that commit. If the group has
  no committed offset for the partition, `lag` is omitted until the consumer
  commits. If the broker lookup fails, the next refresh retries it.

The connector commits only the acknowledged prefix of each partition, so one
slow record holds back every later commit in its partition. When
`oldest_unacknowledged.age` keeps growing while `lag` grows and `position.lag`
stays low, the consumer is reading records but a delivered record is still
waiting for its acknowledgement. If the consumer restarts, Kafka replays every
record after the committed offset.

The built-in scrape endpoint renders these names:

| OpenTelemetry metric | Prometheus name |
| --- | --- |
| `attribution.kafka.consumer.consumed` | `attribution_kafka_consumer_consumed_total` |
| `attribution.kafka.consumer.accepted` | `attribution_kafka_consumer_accepted_total` |
| `attribution.kafka.consumer.raw.delivered` | `attribution_kafka_consumer_raw_delivered_total` |
| `attribution.kafka.consumer.skipped` | `attribution_kafka_consumer_skipped_total` |
| `attribution.kafka.consumer.acknowledged` | `attribution_kafka_consumer_acknowledged_total` |
| `attribution.kafka.consumer.commits` | `attribution_kafka_consumer_commits_total` |
| `attribution.kafka.consumer.commit.errors` | `attribution_kafka_consumer_commit_errors_total` |
| `attribution.kafka.consumer.errors` | `attribution_kafka_consumer_errors_total` |
| `attribution.kafka.consumer.rebalances` | `attribution_kafka_consumer_rebalances_total` |
| `attribution.kafka.consumer.lag` | `attribution_kafka_consumer_lag` |
| `attribution.kafka.consumer.position.lag` | `attribution_kafka_consumer_position_lag` |
| `attribution.kafka.consumer.unacknowledged` | `attribution_kafka_consumer_unacknowledged` |
| `attribution.kafka.consumer.oldest_unacknowledged.age` | `attribution_kafka_consumer_oldest_unacknowledged_age_seconds` |

For example, this PromQL expression finds partitions in which a delivered
record has waited for its acknowledgement for more than one hour:

```promql
max by (topic, partition, consumer_group) (attribution_kafka_consumer_oldest_unacknowledged_age_seconds) > 3600
```

## Environment Variables

Every TOML value can be set with an `NVAB_` environment variable. Examples:

```bash
export NVAB_ATTRIBUTION_SERVICE_URL="http://127.0.0.1:8000"
export NVAB_ECA="slurm"
export NVAB_ECA_SLURM_CLUSTER_TZ="UTC"
export NVAB_OUTPUT_DB="sqlite"
export NVAB_OUTPUT_DB_SQLITE_PATH="./attributions.db"
```

CLI values still win over environment variables.

**Warning:** Env vars override TOML, and CLI flags override env vars. A stale `NVAB_`* in your shell will silently win against your config file. Run `env | grep NVAB_` before debugging unexpected config behavior.

Unknown `NVAB_`-prefixed variables are logged as warnings and ignored, so unrelated `NVAB_` variables from other tooling do not abort a run.

The stderr log level is controlled by the `ATTRIBUTION_LOG_LEVEL` environment variable (default `INFO`). This is a plain environment variable, not an `NVAB_` config key.

`ATTRIBUTION_METRICS_ADDR` enables the Blueprint CLI scrape endpoint at `host:port`; unset or empty keeps it off.

`ATTRIBUTION_METRICS_OTLP_ENDPOINT` turns on the Blueprint CLI's OTLP metrics push to that URL; unset or empty keeps it off. Like `ATTRIBUTION_METRICS_ADDR`, it is a plain environment variable, not an `NVAB_` config key.

## Config Checks

List valid config keys:

```bash
uv run --project blueprint --frozen nvidia-attribution-blueprint --connector help
uv run --project blueprint --frozen nvidia-attribution-blueprint --connector eca slurm help
uv run --project blueprint --frozen nvidia-attribution-blueprint --connector eca kueue help
uv run --project blueprint --frozen nvidia-attribution-blueprint --connector log syslog loki help
uv run --project blueprint --frozen nvidia-attribution-blueprint --connector log applog kubectl_logs help
uv run --project blueprint --frozen nvidia-attribution-blueprint --connector metrics node_metrics promql help
uv run --project blueprint --frozen nvidia-attribution-blueprint --connector output db sqlite help
```

Smoke-test a config without selecting any jobs:

```bash
uv run --project blueprint --frozen nvidia-attribution-blueprint --config ./attribution-blueprint.toml
```

With `slurm`, `kueue`, or `kai`, and no `ids` or `start_time` set in the TOML or `NVAB_` environment variables, the command builds the configured connectors and exits with zero verdicts. It does not scan the cluster, call the attribution service, or write results.

`static` and `kafka` take no runtime selectors, so with them the command is a normal run: it attributes every execution context the adapter returns and writes the verdicts to the configured outputs. `kafka` commits the consumed offsets before attribution.

## Web UI Flags

The read-side dashboard, `nvidia-attribution-blueprint-web`, is a separate binary that reads the SQLite database written by the `sqlite` output. It takes no TOML or `NVAB_` configuration.


| Flag     | Required | Default     | Meaning                                  |
| -------- | -------- | ----------- | ---------------------------------------- |
| `--db`   | Yes      | none        | Path to the attribution SQLite database. |
| `--host` | No       | `127.0.0.1` | Listen address.                          |
| `--port` | No       | `8080`      | Listen port.                             |


The web binary needs the optional `web` extra (FastAPI and uvicorn) and a built
front-end bundle. The helper script `blueprint/scripts/webui.sh` builds the
front-end and starts the server in one step, and is the recommended entry point.
To run the binary directly once the front-end is built:

```bash
uv run --project blueprint --extra web nvidia-attribution-blueprint-web --db ./attributions.db
```

The front-end build needs pnpm (or `corepack pnpm`) and Node.js 20.19 or later
within version 20, 22.13 or later within version 22, or 24 or later. The build
writes the bundle to `blueprint/src/attribution_blueprint/webui/static/`, and
Git does not track that directory. To build only the bundle, run these commands
on a host that has Node.js and pnpm:

```bash
pnpm --dir blueprint/src/attribution_blueprint/webui/frontend install --frozen-lockfile
pnpm --dir blueprint/src/attribution_blueprint/webui/frontend build
```

On a host without Node.js, copy the built `static/` directory to the same path.
Build the assets from the same Git revision as the server, and build and copy
them again each time you update the checkout.
Then start the server with `blueprint/scripts/webui.sh --no-build`, or run the
binary directly with the `uv run` command above.
