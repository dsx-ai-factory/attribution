# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import json
import socket
import threading
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from loguru import logger

from attribution_blueprint.build_info import installed_version
from attribution_blueprint.kubernetes.daemon.health import HealthState
from attribution_blueprint.kubernetes.daemon.models import ResourceSnapshot
from attribution_blueprint.kubernetes.daemon.store import PlacementStore


class _IPv6HTTPServer(ThreadingHTTPServer):
    """The API server for an IPv6 address such as ``::1``; ThreadingHTTPServer listens on IPv4 only."""

    address_family = socket.AF_INET6


def serve_api(
    state: HealthState,
    evidence_store: PlacementStore,
    port: int,
    namespace: str,
    *,
    cluster_id: str = "default",
    host: str = "0.0.0.0",
) -> ThreadingHTTPServer:
    version = installed_version()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            parsed = urlparse(self.path)
            if parsed.path == "/livez":
                status, body = 200, {"status": "live"}
            elif parsed.path == "/readyz":
                ready = state.ready()
                status, body = (200 if ready else 503), {
                    "status": "ready" if ready else "not-ready",
                    "version": version,
                    "disabledWatches": state.disabled_watch_status(),
                }
            elif parsed.path == "/v1/history":
                query = parse_qs(parsed.query)
                requested_namespace = (query.get("namespace") or [""])[0]
                kind = (query.get("kind") or [""])[0]
                name = (query.get("name") or [None])[0]
                start_value = (query.get("start") or [None])[0]
                end_value = (query.get("end") or [None])[0]
                try:
                    start = _aware_datetime(start_value)
                    end = _aware_datetime(end_value)
                    if start is not None and end is not None and start > end:
                        raise ValueError
                except (TypeError, ValueError):
                    status, body = 400, {
                        "error": "start/end must be aware ISO-8601 values"
                    }
                    self._write_response(status, body)
                    return
                if not requested_namespace or not kind:
                    status, body = 400, {
                        "error": "namespace and kind are required"
                    }
                elif requested_namespace != namespace:
                    status, body = 403, {
                        "error": f"this daemon only serves namespace {namespace!r}, got {requested_namespace!r}"
                    }
                else:
                    try:
                        controller_uids = evidence_store.list_history_controller_uids(
                            cluster_id,
                            requested_namespace,
                            kind,
                            name=name,
                            start=start,
                            end=end,
                        )
                        histories = []
                        # Coverage and gaps are scoped to (cluster_id, namespace)
                        coverage = (
                            _coverage_response(
                                state,
                                evidence_store,
                                cluster_id,
                                requested_namespace,
                            )
                            if controller_uids
                            else None
                        )
                        for controller_uid in controller_uids:
                            snapshots = evidence_store.list_snapshots_for_controller(
                                cluster_id,
                                requested_namespace,
                                controller_uid,
                            )
                            histories.append(
                                _history_response(
                                    requested_namespace,
                                    snapshots,
                                    _placements_for_snapshots(
                                        evidence_store,
                                        snapshots,
                                    ),
                                    coverage,
                                )
                            )
                        status, body = 200, {"items": histories}
                    except Exception:
                        logger.exception("execution history discovery failed")
                        status, body = 500, {
                            "error": "execution history discovery failed"
                        }
            elif parsed.path == "/v1/placements":
                query = parse_qs(parsed.query)
                requested_namespace = (query.get("namespace") or [""])[0]
                resource_uid = (query.get("resource_uid") or [""])[0]
                if not requested_namespace or not resource_uid:
                    status, body = 400, {"error": "namespace and resource_uid are required"}
                elif requested_namespace != namespace:
                    status, body = 403, {
                        "error": f"this daemon only serves namespace {namespace!r}, got {requested_namespace!r}"
                    }
                else:
                    try:
                        records = evidence_store.list_for_resource(
                            requested_namespace,
                            resource_uid,
                        )
                        status, body = 200, {"items": [record.to_resource() for record in records]}
                    except Exception:
                        logger.exception("placement lookup failed")
                        status, body = 500, {"error": "placement lookup failed"}
            else:
                status, body = 404, {"status": "not-found"}

            self._write_response(status, body)

        def _write_response(self, status, body):
            payload = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format, *args):
            return

    server_class = _IPv6HTTPServer if ":" in host else ThreadingHTTPServer
    server = server_class((host, port), Handler)
    threading.Thread(target=server.serve_forever, name="kubernetes-daemon-api-server", daemon=True).start()
    return server


def _aware_datetime(value: str | None) -> datetime | None:
    if value is None:
        return None
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError("timestamp must be timezone-aware")
    return parsed


def _history_response(
    namespace: str,
    snapshots: list[ResourceSnapshot],
    placements: list[dict],
    coverage: dict,
) -> dict:
    return {
        "namespace": namespace,
        "snapshots": [_snapshot_response(snapshot) for snapshot in snapshots],
        "placements": placements,
        "coverage": coverage,
    }


def _snapshot_response(snapshot: ResourceSnapshot) -> dict:
    result = {
        "apiVersion": snapshot.api_version,
        "kind": snapshot.kind,
        "metadata": {
            "namespace": snapshot.namespace,
            "name": snapshot.name,
            "uid": snapshot.uid,
            "resourceVersion": snapshot.resource_version,
            "ownerReferences": [
                {
                    "apiVersion": owner.api_version,
                    "kind": owner.kind,
                    "name": owner.name,
                    "uid": owner.uid,
                    "controller": owner.controller,
                }
                for owner in snapshot.owner_references
            ],
        },
        "eventType": snapshot.event_type,
        "observedAt": snapshot.observed_at,
    }
    if snapshot.selected_metadata is not None:
        result["selectedMetadata"] = snapshot.selected_metadata
    if snapshot.source_timestamp is not None:
        result["sourceTimestamp"] = snapshot.source_timestamp
    if snapshot.status is not None:
        result["status"] = snapshot.status
    return result


def _placements_for_snapshots(
    evidence_store: PlacementStore,
    snapshots: list[ResourceSnapshot],
) -> list[dict]:
    pod_uids = sorted(
        {
            snapshot.uid
            for snapshot in snapshots
            if snapshot.kind == "Pod"
        }
    )
    records = {
        record.pod_uid: record
        for pod_uid in pod_uids
        if (record := evidence_store.get_by_pod_uid(pod_uid)) is not None
    }
    return [
        records[pod_uid].to_resource()
        for pod_uid in sorted(records)
    ]


def _coverage_response(
    state: HealthState,
    evidence_store: PlacementStore,
    cluster_id: str,
    namespace: str,
) -> dict:
    return {
        "sources": [
            {
                "sourceName": item.source_name,
                "apiVersion": item.api_version,
                "kind": item.kind,
                "coverageStartedAt": item.coverage_started_at,
                "resourceVersion": item.resource_version,
                "checkpointedAt": item.checkpointed_at,
            }
            for item in evidence_store.list_watch_coverages(
                cluster_id,
                namespace,
            )
        ],
        "gaps": [
            {
                "sourceName": item.source_name,
                "apiVersion": item.api_version,
                "kind": item.kind,
                "reason": item.reason,
                "startResourceVersion": item.start_resource_version,
                "startedAt": item.started_at,
                "detectedAt": item.detected_at,
                "endResourceVersion": item.end_resource_version,
                "recoveredAt": item.recovered_at,
            }
            for item in evidence_store.list_coverage_gaps(
                cluster_id,
                namespace,
            )
        ],
        "disabledWatches": state.disabled_watch_status(),
    }
