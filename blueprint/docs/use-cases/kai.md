# Attribute KAI PodGroups

The KAI execution-context adapter discovers PodGroups owned by Kubernetes
`Job`, `JobSet`, `LeaderWorkerSet`, `PyTorchJob`, `RayJob`, `Deployment`, or
`DynamoGraphDeployment` resources. It validates owner UIDs, joins member Pods,
and uses the owner lifecycle to report completion, failure, timeout,
cancellation, and end time.

To run the Blueprint inside the cluster instead of from an operator host, see
[Run the Blueprint in a cluster](./in-cluster.md).

## Prerequisites

The Kubernetes identity used by the Blueprint needs `get` and `list` access to
KAI PodGroups, `list` access to Pods, `get` access to the owner kind of each
PodGroup it reads when that kind is supported, and, for JobSets, `list` access
to `batch/v1` Jobs. A time-range pass reads every PodGroup in the namespace,
including PodGroups outside the window. When the owner lookup, or the Job list
for a JobSet owner, returns `403 Forbidden`, the adapter logs a warning and
skips that PodGroup, or takes it only from retained history, so other readable
workloads in the same pass are still attributed. It then marks discovery
incomplete, and the command exits with code 1. Grant the missing access.

A 404 that does not name the object, or a PodGroup or owner kind matched at
more than one cached API version, can come from API discovery that the
Blueprint cached before a KAI or owner CRD upgrade removed a version. On the
first such read in a configuration, the Blueprint refreshes that discovery from
the server and, if that succeeds, retries the read once, at a version that the
kind's API group serves. A PodGroup lookup by ID, or an owner lookup, that still
gets such a 404 is handled as for a `403 Forbidden` above. If discovery, even
after a refresh, lists the kind at no version or at several, the read fails
with `Kubernetes resource discovery failed for '<Kind>'`. Retained history is
then used where it exists and discovery is marked incomplete; the run fails
when the read has no retained history to fall back on, and for an owner lookup.
In each of these cases, the command exits with code 1. Then confirm the
PodGroup CRD and access:

```bash
kubectl get crd podgroups.scheduling.run.ai \
  -o jsonpath='{.spec.versions[?(@.served==true)].name}{"\n"}'
kubectl auth can-i get podgroups.scheduling.run.ai -n team-a
kubectl auth can-i list podgroups.scheduling.run.ai -n team-a
kubectl auth can-i list pods -n team-a
kubectl auth can-i get jobs.batch -n team-a
# Additional owner kinds when present in the namespace:
kubectl auth can-i get jobsets.jobset.x-k8s.io -n team-a
kubectl auth can-i list jobs.batch -n team-a
kubectl auth can-i get leaderworkersets.leaderworkerset.x-k8s.io -n team-a
kubectl auth can-i get pytorchjobs.kubeflow.org -n team-a
kubectl auth can-i get rayjobs.ray.io -n team-a
kubectl auth can-i get deployments.apps -n team-a
kubectl auth can-i get dynamographdeployments.nvidia.com -n team-a
```

Use the served PodGroup version for
`integrations.kai.podGroupVersion` when deploying `kubernetes-daemon`.

## Configure and run

Configure the adapter with:

```toml
[eca]
component = "kai"

[eca.kai]
namespace = "CHANGE_ME_NAMESPACE"
kubeconfig = "CHANGE_ME_KUBECONFIG"
context = "CHANGE_ME_CONTEXT"
```

Use `<namespace>/<podgroup-name>` for ID discovery. Time-range discovery
requires `eca.kai.namespace`.

```bash
uv run --project blueprint --frozen nvidia-attribution-blueprint \
  --config ./attribution-blueprint.toml \
  --connector eca kai ids "team-a/podgroup-a"
```

## Recover Pod placement after deletion

The baseline adapter uses live Pods only. If Pods are deleted before
attribution runs, the resulting context can have missing `nodes` or
`pod_names`. Retained placement recovery through `kubernetes-daemon` currently
covers `Job` and `JobSet` owners; other owner kinds use live Pods only.

### Deploy kubernetes-daemon with the KAI integration enabled

Install one daemon per workload namespace as described in the
[daemon reference](../../src/attribution_blueprint/kubernetes/daemon/docs/README.md),
with `integrations.kai.enabled=true`, before submitting workloads.

### Configure the adapter's endpoint

```toml
[eca.kai]
namespace = "team-a"
placement_records_enabled = true

[eca.kai.kubernetes_daemon]
endpoint = "http://attribution-kubernetes-daemon.team-a.svc:8080"
timeout_seconds = 10
```

`endpoint` is required when this section is present; `timeout_seconds`
defaults to `10`. The chart serves plain HTTP without authentication; `auth`
only configures requests to a terminating proxy, and `mtls` requires an HTTPS
proxy endpoint. Daemon reads are fail-closed: when
`placement_records_enabled = true`, attribution fails if the endpoint cannot
be read.

### Verify recovery

For a Pod observed and associated before deletion, a validation run should
return the same Pod UID and node with
`pod_placements[].source = "kubernetes_daemon"`. For node-loss validation,
`nodeFailureReason` must be observed before deletion. The daemon reference
defines retention and recovery limits.

## Current Scope

- Supported owners: Kubernetes `batch/v1` Jobs, `jobset.x-k8s.io` JobSets,
  `leaderworkerset.x-k8s.io` LeaderWorkerSets, `kubeflow.org` PyTorchJobs,
  `ray.io` RayJobs, `apps/v1` Deployments, and `nvidia.com`
  DynamoGraphDeployments.
- Supported normalized states: `RUNNING`, `COMPLETED`, `FAILED`, `TIMEOUT`,
  `CANCELLED`, and `NODE_FAIL`.
- Job deadlines are forwarded from `activeDeadlineSeconds`; for JobSets, the
  shortest verified child deadline and earliest child failure reason are used.
- `PREEMPTED`, `EVICTED`, and `REQUEUED` are not detected yet.
- For `Job` and `JobSet` owners, started contexts represent canonical
  scheduling attempts split by PodGroup allocation boundaries and JobSet
  restart generations; unscheduled `Job`/`JobSet` PodGroups and other
  supported owner kinds retain their UID-based live identity.
- Hierarchical PodGroups are handled at the top-owner level;
  subgroup-specific attempt semantics are not inferred.

With retained history enabled, deleted `Job` and `JobSet` PodGroup attempts
can be discovered while the required Pod, Job, JobSet, and PodGroup
snapshots remain within the daemon retention and continuous-watch coverage
windows. Other owner kinds require the PodGroup and its owning workload
resource to exist when discovery runs.
