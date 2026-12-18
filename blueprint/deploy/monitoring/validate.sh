#!/usr/bin/env bash
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

set -euo pipefail
monitoring_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
export MONITORING_SERVICE_TARGET=127.0.0.1:8000
export COMPOSE_PROFILES=""
compose=(docker compose -f "${monitoring_dir}/compose.yaml")
"${compose[@]}" config --quiet
"${compose[@]}" --profile demo config --quiet
# Read the image pins from Compose; do not maintain another version list.
collector_image="$("${compose[@]}" config --format json | python3 -c 'import json,sys; print(json.load(sys.stdin)["services"]["collector"]["image"])')"
prometheus_image="$("${compose[@]}" config --format json | python3 -c 'import json,sys; print(json.load(sys.stdin)["services"]["prometheus"]["image"])')"
loki_image="$("${compose[@]}" config --format json | python3 -c 'import json,sys; print(json.load(sys.stdin)["services"]["loki"]["image"])')"
docker run --rm --network none -e MONITORING_SERVICE_TARGET \
    -v "${monitoring_dir}/collector.yaml:/config.yaml:ro" \
    "${collector_image}" validate --config=/config.yaml
docker run --rm --network none --entrypoint promtool \
    -v "${monitoring_dir}/prometheus.yaml:/prometheus.yaml:ro" -v "${monitoring_dir}/rules:/rules:ro" \
    "${prometheus_image}" check config /prometheus.yaml
docker run --rm --network none --entrypoint promtool \
    -v "${monitoring_dir}/rules:/rules:ro" \
    "${prometheus_image}" test rules /rules/blueprint-passes.test.yaml
docker run --rm --network none --entrypoint promtool \
    -v "${monitoring_dir}/scrape-service.yaml:/prometheus.yaml:ro" \
    "${prometheus_image}" check config /prometheus.yaml
docker run --rm --network none \
    -v "${monitoring_dir}/loki.yaml:/loki.yaml:ro" \
    "${loki_image}" -config.file=/loki.yaml -verify-config
# Validate the Collector configuration that the Kubernetes chart renders, with and without logs.
chart_dir="$(cd "${monitoring_dir}/../attribution-monitoring" && pwd)"
docker run --rm --network none -v "${chart_dir}:/chart:ro" alpine/helm:3.19.0 \
    lint --strict /chart --set daemon.enabled=true --set collector.lokiEndpoint=http://loki:3100/otlp
rendered="$(mktemp -d)"
trap 'rm -rf "${rendered}"' EXIT
for loki in "" "http://loki:3100/otlp"; do
    docker run --rm --network none -v "${chart_dir}:/chart:ro" alpine/helm:3.19.0 \
        template rel /chart --set "collector.lokiEndpoint=${loki}" \
        --show-only templates/collector-configmap.yaml \
        | uv run --project "${monitoring_dir}/../.." --frozen --extra dev python -c \
            'import sys,yaml; print(yaml.safe_load(sys.stdin)["data"]["config.yaml"])' \
        > "${rendered}/config.yaml"
    docker run --rm --network none -v "${rendered}/config.yaml:/config.yaml:ro" \
        "${collector_image}" validate --config=/config.yaml
done
