# Attribute Kueue Workloads

Use this workflow to attribute Kubernetes Jobs, JobSets, single plain Pods, or
pod groups that Kueue admitted. Attribution Blueprint reads the Kueue Workload,
resolves its Job, JobSet, or Pod owners, and builds Pod placement from live Pods
and any configured historical sources. The included configuration also collects
application logs with
`kubectl logs` and queries Loki for node-system logs.

The files for this use case are:

- [examples/kueue](../../examples/kueue/README.md), the runnable and fully
  commented configuration
- [kueue-sample-output.md](./kueue-sample-output.md), representative healthy
  and unhealthy results

To run the Blueprint inside the cluster instead of from an operator host, see
[Run the Blueprint in a cluster](./in-cluster.md).

## Prerequisites

The blueprint host must have:

- network access to a running Attribution Service
- `kubectl` access to the target cluster
- `get` access to Kueue Workloads and Jobs, `list` access to Pods, and, for
  JobSet-owned Workloads, `list` access to Jobs. Time-range discovery also
  needs `list` access to Workloads, across all namespaces when
  `eca.kueue.namespace` is unset.

Confirm the served Workload API version and access:

```bash
kubectl api-versions | grep '^kueue.x-k8s.io/'
kubectl auth can-i get workloads.kueue.x-k8s.io -n team-a
kubectl auth can-i get jobs.batch -n team-a
kubectl auth can-i list pods -n team-a
# JobSet-owned Workloads or time-range discovery:
kubectl auth can-i list jobs.batch -n team-a
kubectl auth can-i list workloads.kueue.x-k8s.io -n team-a
# Time-range discovery without eca.kueue.namespace:
kubectl auth can-i list workloads.kueue.x-k8s.io --all-namespaces
```

The adapter reads `kueue.x-k8s.io/v1beta1` by default. If the cluster does not
serve `v1beta1`, set `eca.kueue.workload_api_version` to
`kueue.x-k8s.io/<version>`, and set `integrations.kueue.workloadVersion` to the
bare `<version>` when you deploy `kubernetes-daemon`.

Optional capabilities require:

- permission to run `kubectl logs` for the workload pods
- network access and credentials for Loki when collecting node syslogs
- network access to `kubernetes-daemon` or Prometheus when either
  fallback placement source is configured
- `list` access to Kubernetes Events for the best-effort placement fallback

Without `kubernetes-daemon`, the Kueue Workload must still exist when
attribution runs. With the daemon's Kueue integration and
`placement_records_enabled = true`, the adapter can also attribute a deleted
Workload from the daemon's retained history. In either case, run attribution
before its owned Pods are deleted when application logs are required:
Pod and node identity can be recovered, but no source can restore `kubectl logs`
for a deleted Pod.

Pod Placement sources are merged in this order: live Pods, `kubernetes-daemon`,
and Prometheus metrics. If Pod or node names are still missing, the
adapter makes a best-effort recovery from short-lived Kubernetes Events.
Event recovery is a heuristic: it parses human-readable Event messages, which
have no versioned schema.

Loki configuration requires an auth block. The included configuration uses
mTLS, so its client certificate and private key must exist on the blueprint
host and be readable by the account running the CLI.

## Identify the Kueue Workload

The CLI accepts Kueue Workload names, not the names of the owning Job or
JobSet. Set these shell variables to the target values:

```bash
KUBECONFIG_PATH="/CHANGE_ME_PATH/kubeconfig"
KUBE_CONTEXT="CHANGE_ME_KUBECTL_CONTEXT"
NAMESPACE="CHANGE_ME_NAMESPACE"
WORKLOAD="CHANGE_ME_KUEUE_WORKLOAD"
```

Confirm the Workload exists and inspect its owner and terminal conditions:

```bash
kubectl --kubeconfig "${KUBECONFIG_PATH}" \
  --context "${KUBE_CONTEXT}" \
  --namespace "${NAMESPACE}" \
  get workload "${WORKLOAD}" \
  --output yaml
```

The Workload should have a controller owner reference to a `Job`, a `JobSet`,
or one `Pod`. The Workload of a pod group instead has one owner reference for
each member `Pod`, and none of them is a controller. Attribution Blueprint uses
the owners to find pods, node placement, exit codes, and GPU requests.
Unsupported owners can produce a context without pod evidence.

Kueue removes the Workload of a single plain Pod or a pod group when its Pods
are deleted. To attribute a single plain Pod or a pod group after the deletion,
run `kubernetes-daemon` before the Pods start so that the daemon retains the
Workload and Pod history.

## Configure the Use Case

Edit
[examples/kueue/attribution-blueprint.kueue.toml](../../examples/kueue/attribution-blueprint.kueue.toml)
and replace every `CHANGE_ME` value.

Baseline settings:

| Entry | When needed | Value |
|---|---|---|
| `attribution.service_url` | Every run | Base URL of the Attribution Service. |
| `workload.gpus_per_node` | For correct rank-to-node mapping | GPUs, or training ranks, allocated per node. |
| `eca.component` | Every Kueue run | `kueue`, which selects Kueue Workload discovery. |
| `eca.kueue.kubeconfig` | When the kubectl default is not suitable | Kubeconfig file for the target cluster. |
| `eca.kueue.context` | When the current context is not suitable | Kubeconfig context for the target cluster. |
| `eca.kueue.namespace` | For bare Workload names | Namespace containing the target Workload. Explicit `namespace/name` IDs do not require it. |

Optional evidence and output settings:

| Entry | When needed | Value |
|---|---|---|
| `log.applog.component` | To collect Pod logs | `kubectl_logs`. |
| `log.applog.kubectl_logs.kubeconfig` | When the kubectl default is not suitable | The same kubeconfig file used for discovery. |
| `log.applog.kubectl_logs.context` | When the current context is not suitable | The same kubeconfig context used for discovery. |
| `log.applog.kubectl_logs.timestamps` | For application-provided rank prefixes | `false`, so kubectl does not insert a timestamp before the rank prefix. |
| `log.syslog.component` | To collect node-system evidence | `loki`. |
| `log.syslog.loki.endpoint` | When Loki is enabled | Base URL of the Loki service. |
| `log.syslog.loki.query` | When Loki is enabled | LogQL selector for journal streams from the target cluster. |
| `log.syslog.loki.auth.*` | When Loki is enabled | An authentication block; the example uses an mTLS certificate and key. |
| `output.db.component` | For the persisted sample-output workflow | `sqlite`. |
| `output.db.sqlite.path` | When SQLite output is enabled | Location of the result database. |

The doubled braces in the `query` value are intentional. They produce literal
LogQL braces after template rendering. When pods provide node names, the Loki
connector injects an additional regular-expression filter for those nodes. It
uses the default `host_name` stream label as the node name, so the Loki streams
must provide `host_name` values that exactly match Kubernetes node names.

Set `workload.gpus_per_node` to the workload's actual per-node GPU allocation.
The blueprint assumes one training rank per GPU and uses this value to build the
rank-to-node mapping sent to the Attribution Service. Omitting it silently uses
the default of four GPUs per node.

If node syslogs are unavailable, remove the complete `[log.syslog]`,
`[log.syslog.loki]`, and `[log.syslog.loki.auth]` sections. Pod-log attribution
can still run, but hardware diagnoses that depend on kernel logs, including
XID-149.4, will not be available unless the same evidence appears elsewhere.
See [Evidence Coverage](../CONFIGURATION.md#evidence-coverage) for the accuracy
tradeoffs when APPLOG or SYSLOG is unavailable.

Relative paths in the configuration are resolved from the shell's current
working directory, not from the directory containing the TOML file.

The Kueue adapter and pod-log connector do not inherit configuration from each
other. Repeat non-default `kubeconfig` and `context` values in both sections.
`kubectl_path` applies only to the pod-log connector; the Kueue adapter uses the
Kubernetes Python API client.

The current service parser expects an APPLOG rank prefix at the start of a raw
log line. `kubectl --timestamps=true` inserts its timestamp before that prefix,
which prevents rank parsing and can prevent application rules from matching.
The example therefore sets `timestamps = false`. This setting only controls
the prefix added by `kubectl`; the application log itself must still put its
rank prefix first.

### Recover Pod placement after deletion

`kubernetes-daemon` and Prometheus sources are optional. The baseline adapter
can use live Pods and the final Kubernetes Events fallback without either
source.

#### Kubernetes daemon

Build and publish the daemon image as described in the
[daemon reference](../../src/attribution_blueprint/kubernetes/daemon/docs/README.md).
Then, before submitting workloads, install one daemon in the workload
namespace with the Kueue integration enabled:

```bash
helm upgrade --install attribution blueprint/deploy/kubernetes-daemon \
  --namespace team-a \
  --set image.repository=registry.example/kubernetes-daemon \
  --set image.tag=VERSION \
  --set integrations.kueue.enabled=true \
  --set integrations.kueue.workloadVersion=v1beta1
```

Then configure the adapter:

```toml
[eca.kueue]
namespace = "team-a"
placement_records_enabled = true

[eca.kueue.kubernetes_daemon]
endpoint = "http://attribution-kubernetes-daemon.team-a.svc:8080"
timeout_seconds = 10
```

Daemon reads are fail-closed. Recovery requires the Pod and scheduler
relationship to be observed before their evidence disappears; see the daemon
reference for retention and recovery limits.

#### Prometheus metrics

The adapter can recover placement from retained `kube_pod_info` and
`kube_pod_labels` metrics. Configure `kube-state-metrics` to expose the controller
Job UID:

```yaml
metricLabelsAllowlist:
  - pods=[batch.kubernetes.io/controller-uid]
```

Then configure the Prometheus-compatible endpoint:

```toml
[eca.kueue.prometheus_metrics]
endpoint = "https://prometheus.example"
cluster = "prod-batch"
cluster_label = "cluster"
lookback_padding_seconds = 300
batch_size = 20
```

`cluster` and `cluster_label` are optional for a single-cluster endpoint but
must be set together for a shared backend. Authentication is optional and
supports token and mTLS.

When configured, Prometheus placement is always queried and merged; it is not
limited to Workloads whose live placement appears incomplete. Query failures
are fail-open: the adapter logs a warning and continues with other sources.
Prometheus restores placement only, not Pod logs, exit status, or node-loss
conditions.

## Verify Data Access

Confirm that the adapter can read the Workload and that pods still exist:

```bash
kubectl --kubeconfig "${KUBECONFIG_PATH}" \
  --context "${KUBE_CONTEXT}" \
  --namespace "${NAMESPACE}" \
  get workload "${WORKLOAD}" \
  --output json

kubectl --kubeconfig "${KUBECONFIG_PATH}" \
  --context "${KUBE_CONTEXT}" \
  --namespace "${NAMESPACE}" \
  get pods \
  --output wide
```

The second command lists every pod in the namespace. Use the Workload owner and
pod labels to confirm which pods belong to the workload. For a Job, Kubernetes
uses `batch.kubernetes.io/controller-uid`. For a JobSet, the adapter uses
`jobset.sigs.k8s.io/jobset-name`. For a single plain Pod, the adapter uses the
Pod name and UID in the Workload owner reference. For a pod group, the adapter
uses the `kueue.x-k8s.io/pod-group-name` label, which equals the Workload name,
and the Pod UIDs in the Workload owner references. A pod group that sets
`kueue.x-k8s.io/pod-group-name` only as an annotation has no such label, so
the live Pod lookup finds no Pods.

To verify daemon recovery, query `kubernetes-daemon` with the exact Workload UID
and name. Run `port-forward` in its own terminal (it stays in the foreground),
with `KUBECONFIG_PATH`, `KUBE_CONTEXT`, and `NAMESPACE` set there too, then
query it from another:

```bash
kubectl --kubeconfig "${KUBECONFIG_PATH}" \
  --context "${KUBE_CONTEXT}" \
  --namespace "${NAMESPACE}" \
  port-forward service/attribution-kubernetes-daemon 18080:8080
```

```bash
WORKLOAD_UID="$(kubectl --kubeconfig "${KUBECONFIG_PATH}" \
  --context "${KUBE_CONTEXT}" \
  --namespace "${NAMESPACE}" \
  get workload "${WORKLOAD}" \
  --output jsonpath='{.metadata.uid}')"

curl -fsS \
  "http://127.0.0.1:18080/v1/placements?namespace=${NAMESPACE}&resource_uid=${WORKLOAD_UID}"
curl -fsS \
  "http://127.0.0.1:18080/v1/history?namespace=${NAMESPACE}&kind=Workload&name=${WORKLOAD}"
```

`/v1/placements` returns retained Pod placement. `/v1/history` returns the
retained Workload history that discovery uses when the live Workload is gone.
The UID lookup needs the live Workload, so save the UID before deletion; after
deletion, use the `/v1/history` query, which takes the name. For a single plain
Pod or a pod group, `/v1/placements` returns no items for the Workload UID; the
`/v1/history` reply includes the Pod placement.

To verify Prometheus recovery, confirm this query returns the target Job UID
after at least one kube-state-metrics scrape:

```promql
kube_pod_labels{
  namespace="CHANGE_ME_NAMESPACE",
  label_batch_kubernetes_io_controller_uid="CHANGE_ME_JOB_UID"
}
```

## Run Attribution

From the bundle root, create the output directory and run the CLI:

```bash
mkdir -p .attribution-kueue/observations

uv sync --project blueprint --frozen
uv run --project blueprint --frozen nvidia-attribution-blueprint \
  --config blueprint/examples/kueue/attribution-blueprint.kueue.toml \
  --connector eca kueue ids "${NAMESPACE}/${WORKLOAD}" \
  --dump-observations .attribution-kueue/observations
```

The command performs these steps:

1. Reads the Kueue Workload and derives its state and execution interval.
2. Follows the Job, JobSet, or Pod owner and discovers pods, nodes, and GPU
   requests.
3. Collects application logs from all containers in each pod.
4. Queries Loki over the same interval, scoped to the discovered nodes.
5. Sends the normalized workload and observations to the Attribution Service.
6. Prints the CLI summary and stores the result in
   `.attribution-kueue/attributions.db`.

To process several Workloads, pass a comma-separated list:

```bash
uv run --project blueprint --frozen nvidia-attribution-blueprint \
  --config blueprint/examples/kueue/attribution-blueprint.kueue.toml \
  --connector eca kueue ids \
  "${NAMESPACE}/workload-a,${NAMESPACE}/workload-b"
```

Missing Workload names are skipped unless `kubernetes-daemon` retained their
history. If no supplied names resolve, the CLI
reports `0 execution contexts discovered`.

A 404 that does not name the Workload can come from API discovery that the
Blueprint cached before a Kueue upgrade removed the Workload API version. On
the first such 404 in a configuration, the Blueprint refreshes that discovery
from the server and, if that succeeds, retries the read once. A Workload lookup
that still gets such a 404 is skipped or taken from retained history as above,
but the adapter logs a warning and marks discovery incomplete. If discovery
does not list `eca.kueue.workload_api_version`, even after a refresh, the read
fails with `Kubernetes resource discovery failed for 'Workload'`. History that
`kubernetes-daemon` retained is then used where it exists and discovery is
marked incomplete; the run fails when the read has no retained history to fall
back on. In each of these cases, the command exits with code 1.
Confirm the served version as in [Prerequisites](#prerequisites), then set
`eca.kueue.workload_api_version` to it.

For time-range discovery with optional node filtering, see
[the Kueue configuration reference](../CONFIGURATION.md#ecakueue).

## Interpret the Result

See [Kueue sample output](./kueue-sample-output.md) for complete, annotated
examples. A successful CLI run and a healthy workload are different concepts:

- `Attribution complete: 1/1 execution contexts succeeded` means the pipeline
  obtained and wrote a result.
- `terminal_state=pass`, `sub_domain=none`, and `root_symptom=the process completes` indicate a healthy
  workload result. This can come from recognized completion evidence in the
  collected application log or, when no stronger symptoms exist, the
  service-facing `COMPLETED` state.
- `terminal_state=fail`, `sub_domain=hardware`, and an XID root symptom indicate an unhealthy workload
  even when the attribution pipeline itself completed successfully.

With `kubernetes-daemon` retained history, each admission of a Workload, and
each JobSet restart, is a separate execution context with its own result. A
Workload that was preempted or requeued and then admitted again can therefore
report `2/2` or more. Without retained history, only the latest attempt is
reported. The `attempt=` value
in the summary is `kueue:v1:<workload-uid>:<digest>`, or
`kueue:pre:v1:<workload-uid>` for a Workload that was never admitted.

When the CLI warns that verdicts "may have incomplete scheduler history",
`kubernetes-daemon` did not observe the whole attempt. For example, it was
installed after the attempt started or a watch had a gap. Attempt boundaries
and placement for that result can be incomplete.

Kueue derives `FINISHED_SUCCEEDED` from a `Finished=True` condition with reason
`Succeeded`. The adapter normalizes it to the service-facing state `COMPLETED`
and preserves the original value as `kueue_state` in `raw_scheduler_json`. For
`FINISHED_FAILED`, the adapter uses the direct Job or JobSet child Job reason
to normalize the service-facing state to `TIMEOUT` or `FAILED`. Legacy
`NodeLost` pod status and `DisruptionTarget=True` with
`DeletionByPodGC` normalize the state to `NODE_FAIL`, even if Kueue remains
`ADMITTED`. `kubernetes-daemon` records can preserve this node-loss evidence
and the failed node after Pod deletion. Prometheus placement alone cannot restore
Pod-status evidence or derive `NODE_FAIL`. The adapter also normalizes
`EVICTED_PREEMPTED` and
`PREEMPTED` to the service-facing state `PREEMPTED`, and
`EVICTED_NODEFAILURES` to `NODE_FAIL`. A native `Requeued=True` condition uses
the existing service state `REQUEUED`. Other eviction reasons (queue
stopped, admission check failed, pods-ready timeout, deactivated, ...)
normalize to the generic service state `EVICTED`, which produces
`Incomplete Info` without stronger evidence. SQLite writes the service-facing state to
`execution_context.status`. Scheduler state and the attribution verdict answer
different questions, so inspect both. When no meaningful failure symptoms are
present, the Attribution Service recognizes `COMPLETED` as successful and
produces the fallback symptom `the process completes`.

## Troubleshooting

### No execution contexts are discovered

Confirm the kubeconfig context, namespace, and Kueue Workload name. A bare
Workload name requires `eca.kueue.namespace`; an explicit
`namespace/workload-name` reference is unambiguous.

### Pod-log observation count is zero

Confirm that owned pods still exist and that `kubectl logs` is authorized. The
adapter supports standard Job and JobSet ownership, and a Workload that one
plain Pod or a pod group owns. Pod garbage collection or
an unsupported owner can leave no pod names for the log connector. The adapter
can recover Pod names from `kubernetes-daemon` records, retained Prometheus metrics, or
Kubernetes Events, but `kubectl logs` still returns `NotFound` after the Pod
object is deleted. For a plain Pod or a pod group, only `kubernetes-daemon`
records apply, because the Prometheus and Events recovery needs a Job owner. When
`kubectl logs` returns `NotFound` or is denied for
every pod, the `KubectlLogsConnector` report has `status="error"`, and its
`reason` counts the pods for each cause, such as `exited 1 (NotFound)` or
`permission denied (Forbidden)`.

### Loki returns no syslog observations

Check the endpoint, mTLS files, cluster selector, and the default `host_name`
node label. The `host_name` value must exist on Loki streams and match the
Kubernetes node names discovered from pods. A connector report with `status="ok"` and
`observation_count=0` means the request completed but returned no evidence.

### Only the end of a pod log is present

The pod output exceeded the default 16 MiB per-pod limit, and the
`KubectlLogsConnector` report has `status="partial"`. The connector retains
the trailing bytes because crash symptoms commonly appear near the end. Add the
optional `max_bytes_per_pod` setting when a different limit is required.
Removing the setting keeps the 16 MiB default and does not disable the cap.

For every Kueue connector option, see
[Configuration](../CONFIGURATION.md#ecakueue).
