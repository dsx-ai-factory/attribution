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

It needs the Prometheus Operator CRDs (Prometheus Operator 0.72 or later) and
Prometheus 2.48 or later. On your Prometheus resource, set
`tsdb.outOfOrderTimeWindow` to at least `1m` and at least four times
`collector.interval` (`1m` with the default;
`prometheus.prometheusSpec.tsdb.outOfOrderTimeWindow` in kube-prometheus-stack),
so it stores a late push. A window that is set but too short for the time the
Collector shows a pushed sample (twice `collector.interval`, at least 30
seconds) makes Prometheus fail whole Collector scrapes; refer to
[the reference setup](../monitoring/README.md#collect-blueprint-metrics) for why.

```bash
helm install attribution-monitoring blueprint/deploy/attribution-monitoring \
  --namespace attribution --create-namespace \
  --set monitorLabels.release=kube-prometheus-stack \
  --set collector.lokiEndpoint=http://loki-gateway.loki.svc/otlp
```

Set `monitorLabels` to whatever your Prometheus uses to select monitors. The
install notes print the endpoints to set on Blueprint
(`ATTRIBUTION_METRICS_OTLP_ENDPOINT`) and, when logs are on, the Service
(`OTEL_EXPORTER_OTLP_ENDPOINT`).

The Collector's OTLP ports take plain, unauthenticated traffic. ClusterIP keeps
them inside the cluster, but any pod there can reach them, so restrict them
with a NetworkPolicy on shared clusters.

The Collector runs one replica on purpose: totals live in its memory, so a
restart starts them again, and replicas would split them. Refer to
[the reference setup](../monitoring/README.md#collect-blueprint-metrics) for
what the conversion can lose, and for the signals, their meaning, the
[alerts](../monitoring/README.md#alert-on-blueprint-passes) and the
[dashboard](../monitoring/README.md#view-blueprint-passes). Jobs
`attribution-service` and `attribution-collector` match that setup; the
daemon's is `kubernetes-daemon`. The Collector target has the fixed `instance`
`attribution-collector` and no `pod` label, so a replaced pod keeps one series
per configuration. After an upgrade from a chart without them, the
[dashboard](../monitoring/README.md#view-blueprint-passes) can show the larger
value of the old and the new series for up to a day.

Removal: `helm uninstall` deletes only these objects. Metrics already in
Prometheus and logs in Loki stay until their own retention removes them.
