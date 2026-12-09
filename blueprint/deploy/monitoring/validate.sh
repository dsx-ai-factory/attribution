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
# The TLS overlay needs these only to render; nothing starts.
MONITORING_TLS_DIR=/nonexistent MONITORING_OTLP_TOKEN=validate-only \
    "${compose[@]}" -f "${monitoring_dir}/compose.tls.yaml" --profile demo config --quiet
# Read the image pins from Compose; do not maintain another version list.
collector_image="$("${compose[@]}" config --format json | python3 -c 'import json,sys; print(json.load(sys.stdin)["services"]["collector"]["image"])')"
prometheus_image="$("${compose[@]}" config --format json | python3 -c 'import json,sys; print(json.load(sys.stdin)["services"]["prometheus"]["image"])')"
loki_image="$("${compose[@]}" config --format json | python3 -c 'import json,sys; print(json.load(sys.stdin)["services"]["loki"]["image"])')"
docker run --rm --network none -e MONITORING_SERVICE_TARGET \
    -v "${monitoring_dir}/collector.yaml:/config.yaml:ro" \
    "${collector_image}" validate --config=/config.yaml
docker run --rm --network none -e MONITORING_SERVICE_TARGET -e MONITORING_OTLP_TOKEN=validate-only \
    -v "${monitoring_dir}/collector.yaml:/config.yaml:ro" \
    -v "${monitoring_dir}/collector-tls.yaml:/tls.yaml:ro" \
    "${collector_image}" validate --config=/config.yaml --config=/tls.yaml
docker run --rm --network none --entrypoint promtool \
    -v "${monitoring_dir}/prometheus.yaml:/prometheus.yaml:ro" \
    "${prometheus_image}" check config /prometheus.yaml
docker run --rm --network none --entrypoint promtool \
    -v "${monitoring_dir}/scrape-service.yaml:/prometheus.yaml:ro" \
    "${prometheus_image}" check config /prometheus.yaml
docker run --rm --network none \
    -v "${monitoring_dir}/loki.yaml:/loki.yaml:ro" \
    "${loki_image}" -config.file=/loki.yaml -verify-config
