#!/usr/bin/env bash
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
#
# Start the reference monitoring stack with one command:
#   ./up.sh path/to/expectations.yaml [runbook-base-url]
# It checks and renders the expectations into ./rules, creates a Grafana admin password if none exists, and
# starts the stack. Run it again after changing the expectations.
set -euo pipefail
cd "$(dirname "$0")"
expectations=${1:?usage: ./up.sh path/to/expectations.yaml [runbook-base-url]}
runbooks=${2:-https://github.com/dsx-ai-factory/attribution/blob/main/blueprint/deploy/observability/runbooks}
nvidia-attribution-monitoring "$expectations" --out-dir rules --runbook-url "$runbooks"
mkdir -p "${ATTRIBUTION_RECORDS_DIR:-./records}"
if [ ! -s "${GRAFANA_ADMIN_PASSWORD_FILE:-./grafana-admin-password}" ]; then
	umask 077
	head -c 24 /dev/urandom | base64 >"${GRAFANA_ADMIN_PASSWORD_FILE:-./grafana-admin-password}"
	echo "Grafana admin password written to ${GRAFANA_ADMIN_PASSWORD_FILE:-./grafana-admin-password}"
fi
docker compose up -d
echo "Grafana: http://127.0.0.1:3000  Prometheus: http://127.0.0.1:9090  Alertmanager: http://127.0.0.1:9093"
