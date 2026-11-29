# Alert: AttributionDaemonNotReady

**Severity: page**

Source: Prometheus metrics.

## What the alert means

The Kubernetes daemon of an installation reports that it is not ready:
`attribution_daemon_ready` is `0` for every daemon of that `installation` and
`cluster`. The gauge is `1` exactly when the daemon's `/readyz` endpoint would
answer ready, which requires every configured initial list to complete and
required storage writes to succeed.

While the daemon is not ready, it can miss Pod placements. Kueue and KAI
configurations with `placement_records_enabled` read the daemon fail-closed,
so their passes can fail discovery.

What the alert does not mean:

- A disabled optional watch, such as the JobSet watch when the JobSet API is
  not installed, does not make the daemon not ready.
- A daemon that cannot be scraped raises
  [component-down](component-down.md), not this alert.

## Parameters

| Parameter | Value |
| --- | --- |
| Source | Prometheus |
| Expression | `max by (installation, cluster) (attribution_daemon_ready) == 0`, also matching the name with a `_ratio` suffix that some collectors add. The daemon labels the gauge with `cluster` and `namespace`; your scrape must add `installation`. |
| Window | None. The rule reads the current gauge. |
| Evaluation interval (tier) | The tier's `interval`. With the default tiers, 1 minute for `M5` and 5 minutes otherwise. |
| Pending (`for`) | `(consecutive_checks - 1) × interval` of the tier. With the default tiers, 2 minutes (`M5`), 10 minutes (`M4`), 15 minutes (`M3`), 20 minutes (`M2`, `M1`, `M0`). A `tiers` entry in the expectations can change these values. |
| Labels | `severity="page"`, `installation`, `cluster`, `owner`, `tier`. |
| Deduplication key | `attribution:<installation>:<cluster>:daemon-not-ready` |
| Expectation fields | `tier`, `maintenance`, `retired`. |

## Steps

1. Read the daemon's readiness and its related gauges:

   ```promql
   attribution_daemon_ready{installation="<installation>", cluster="<cluster>", namespace="<namespace>"}
   attribution_daemon_watches_disabled{installation="<installation>", cluster="<cluster>", namespace="<namespace>"}
   attribution_daemon_coverage_gaps{installation="<installation>", cluster="<cluster>", namespace="<namespace>"}
   ```

2. Request `/readyz` on the daemon. The body gives `status` (`ready` or
   `not-ready`) and `disabledWatches`. For example, start a port forward in
   one terminal; it runs until you stop it:

   ```bash
   kubectl -n <namespace> port-forward <daemon-pod> 18080:8080
   ```

   In a second terminal, request the endpoint, then stop the port forward
   with Ctrl+C in the first terminal:

   ```bash
   curl -sS http://127.0.0.1:18080/readyz
   ```

3. Read the daemon's logs and Pod events:

   ```bash
   kubectl -n <namespace> logs <daemon-pod>
   kubectl -n <namespace> describe pod <daemon-pod>
   ```

   - The initial list does not complete: check that the daemon's service
     account may list Pods, Jobs and each enabled JobSet or scheduler API,
     such as with `kubectl auth can-i list pods --as=system:serviceaccount:<namespace>:<account>`.
   - Storage writes fail: check the volume. Without a persistent volume claim
     or a storage class, the StatefulSet stays pending. A database from an
     earlier, incompatible schema is rejected; delete it or its volume claim
     as the daemon's guidance says. Deleting the claim deletes all retained
     evidence.
   - The Pod restarts: read the previous logs with `kubectl logs --previous`.

4. Check the effect on attribution: look for `discovery_incomplete` in
   [pass-failing](pass-failing.md) for Kueue and KAI configurations of the
   installation. Placements of Pods that were created and deleted while the
   daemon was not ready cannot be recovered later.

5. Escalate to the cluster administrator for missing permissions, storage
   classes or a failing Kubernetes API server. Include the `/readyz` body and
   the log lines around the first failure.

## Confirm recovery

`attribution_daemon_ready` returns `1` for the installation and cluster, and
`/readyz` answers with HTTP status 200 and `status` `ready`. The alert
resolves at the next evaluation.

## Maintenance and retired installations

During a maintenance window, the rule excludes the installation with
`unless on(installation) attribution:maintenance`, which covers a planned
daemon upgrade. A retired installation never raises this alert.
