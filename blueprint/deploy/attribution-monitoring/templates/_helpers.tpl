{{/* SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. */}}
{{/* SPDX-License-Identifier: Apache-2.0 */}}

{{- define "attribution-monitoring.labels" -}}
app.kubernetes.io/name: attribution-monitoring
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
helm.sh/chart: {{ .Chart.Name }}-{{ .Chart.Version }}
{{- end }}

{{- define "attribution-monitoring.collectorSelector" -}}
app.kubernetes.io/name: attribution-monitoring
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/component: collector
{{- end }}

{{- /* metadata labels of a ServiceMonitor or PodMonitor: chart labels plus monitorLabels */}}
{{- define "attribution-monitoring.monitorLabels" -}}
{{ include "attribution-monitoring.labels" . }}
{{- with .Values.monitorLabels }}
{{ toYaml . }}
{{- end }}
{{- end }}

