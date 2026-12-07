<!--
SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
SPDX-License-Identifier: Apache-2.0
-->

# attribution-monitoring chart

Connects NVIDIA Attribution to monitoring you already run on Kubernetes: the
Prometheus Operator (for example kube-prometheus-stack) and, for logs, Loki. It
does not install Prometheus, Grafana, Loki, the Attribution Service or Blueprint.

It creates:

- A ServiceMonitor for the Attribution Service's `/metrics` (`service.*`).
- A PodMonitor for the Kubernetes daemon's metrics, off by default (`daemon.*`).
  Set `metrics.enabled` in the daemon chart too.
- One Collector, on by default (`collector.*`). Blueprint pushes its metrics to
  it, and it turns their deltas into totals that Prometheus scrapes. With
  `collector.lokiEndpoint` set, it also forwards the Service's logs to Loki.
  Its Service is ClusterIP only.

```bash
helm install attribution-monitoring blueprint/deploy/attribution-monitoring \
  --namespace attribution \
  --set monitorLabels.release=kube-prometheus-stack \
  --set collector.lokiEndpoint=http://loki-gateway.loki.svc/otlp
```

Set `monitorLabels` to whatever your Prometheus uses to select monitors. The
install notes print the endpoints to set on Blueprint
(`ATTRIBUTION_METRICS_OTLP_ENDPOINT`) and the Service
(`OTEL_EXPORTER_OTLP_ENDPOINT`).

The Collector runs one replica on purpose: totals live in its memory, so a
restart starts them again, and replicas would split them. Refer to
[the reference setup](../monitoring/README.md#collect-blueprint-metrics) for
what the conversion can lose, and for the signals and their meaning. Jobs are
named `attribution-service` and `kubernetes-daemon`, as in that setup.

Removal: `helm uninstall` deletes only these objects. Metrics already in
Prometheus and logs in Loki stay until their own retention removes them.
