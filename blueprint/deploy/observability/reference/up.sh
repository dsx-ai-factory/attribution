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
# Loki reads its rules from a directory per tenant, mounted as a directory: a mounted file keeps showing the
# version Loki started with once the file is replaced, and a renamed file in a mounted directory does not.
mkdir -p rules/loki/fake
mv -f rules/attribution-loki-rules.yaml rules/loki/fake/attribution.yaml
mkdir -p "${ATTRIBUTION_RECORDS_DIR:-./records}"
password_file=${GRAFANA_ADMIN_PASSWORD_FILE:-./grafana-admin-password}
if [ ! -s "$password_file" ]; then
	(umask 077 && head -c 24 /dev/urandom | base64 >"$password_file")
	echo "Grafana admin password written to $password_file"
fi
# Compose mounts the password file with its host owner and mode, so Grafana runs as the file's owner and reads
# it without opening the file to a group or to other users. Its image lets any user write its data.
GRAFANA_UID=$(stat -c %u "$password_file" 2>/dev/null || stat -f %u "$password_file")
if [ "$GRAFANA_UID" = 0 ]; then
	echo "error: $password_file is owned by root; Grafana would run as root. Use a file another user owns." >&2
	exit 1
fi
export GRAFANA_UID
# A Prometheus that was already running keeps its old rules until it is told to reload them. One that Compose
# creates or recreates reads them at start, and a signal could reach it before it handles one.
before=$(docker compose ps -q --status running prometheus)
docker compose up -d
after=$(docker compose ps -q --status running prometheus)
if [ -n "$before" ] && [ "$before" = "$after" ]; then docker compose kill -s SIGHUP prometheus; fi
echo "Grafana: http://127.0.0.1:3000  Prometheus: http://127.0.0.1:9090  Alertmanager: http://127.0.0.1:9093"
