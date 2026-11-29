#!/usr/bin/env bash
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
#
# Start the reference monitoring stack with one command:
#   ./up.sh path/to/expectations.yaml [runbook-base-url]
# It checks and renders the expectations into ./rules, creates a Grafana admin password if none exists, and
# starts the stack. Run it again after changing the expectations or the environment; it reloads the rules.
set -euo pipefail
expectations=${1:?usage: ./up.sh path/to/expectations.yaml [runbook-base-url]}
# Resolve a relative path against the caller's directory before changing to this one.
case $expectations in /*) ;; *) expectations="$PWD/$expectations" ;; esac
runbooks=${2:-https://github.com/dsx-ai-factory/attribution/blob/main/blueprint/deploy/observability/runbooks}
cd "$(dirname "$0")"
nvidia-attribution-monitoring "$expectations" --out-dir rules --runbook-url "$runbooks"
mkdir -p "${ATTRIBUTION_RECORDS_DIR:-./records}"
password_file=${GRAFANA_ADMIN_PASSWORD_FILE:-./grafana-admin-password}
if [ ! -s "$password_file" ]; then
	(umask 077 && head -c 24 /dev/urandom | base64 >"$password_file")
	echo "Grafana admin password written to $password_file"
fi
# Compose mounts the password file with its host owner and mode, and Grafana runs as its own user. Let the
# file's group read it, add Grafana to that group, and keep it closed to everyone else.
chmod 640 "$password_file"
GRAFANA_SECRET_GID=$(stat -c %g "$password_file" 2>/dev/null || stat -f %g "$password_file")
export GRAFANA_SECRET_GID
# A Prometheus that was already running keeps its old rules until it is told to reload them.
running=$(docker compose ps -q --status running prometheus)
docker compose up -d
if [ -n "$running" ]; then docker compose kill -s SIGHUP prometheus; fi
echo "Grafana: http://127.0.0.1:3000  Prometheus: http://127.0.0.1:9090  Alertmanager: http://127.0.0.1:9093"
