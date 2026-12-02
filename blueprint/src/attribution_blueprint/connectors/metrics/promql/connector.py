# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import json
import math
import re
from typing import NotRequired, TypedDict

from loguru import logger
from requests import RequestException

from attribution_blueprint.connectors import request_failure_reason
from attribution_blueprint.connectors.auth import Auth
from attribution_blueprint.connectors.cluster import query_cluster
from attribution_blueprint.connectors.metrics.promql.client import (
    PrometheusClient,
    PromQLStatusError,
    promql_string,
    re2_escape,
)
from attribution_blueprint.connectors.metrics.promql.templates import TEMPLATES
from attribution_blueprint.exceptions import MCAError, PartialCollectionError
from attribution_blueprint.topology import DomainEvidence, domain_identifier
from attribution_blueprint.types import (
    ExecutionContext,
    Observation,
    Source,
    TimeseriesEntry,
    assert_aware,
)

DEFAULT_STEP_SECONDS = 60
DEFAULT_NODE_LABEL = "net_host_name"
DEFAULT_CLUSTER_LABEL = "s_cluster"
DEFAULT_COMPONENT_LABEL = "device"
_NS = 10**9  # PromQL sample times are unix seconds; `ts` is nanoseconds
_LABEL_IDENTIFIER = re.compile(r"[a-zA-Z_][a-zA-Z0-9_]*")


class PrometheusMetricEntry(TypedDict):
    timestamp: int
    value: str
    metric: str
    labels: dict[str, str]
    node: str
    component: NotRequired[str]
    cluster: NotRequired[str]


def _render_metric_body(metric: PrometheusMetricEntry) -> str:
    """Render one sample as the line the service's node-metric rules match.

    The rules read only the `metric_name: <name>, metric_value: <value>` pair; the
    remaining fields keep the line identical to what other producers emit.
    """
    raw_value = metric.get("value", 0)
    metric_value: int | float
    if isinstance(raw_value, str):
        try:
            metric_value = int(raw_value)
        except ValueError:
            metric_value = float(raw_value)
    else:
        metric_value = raw_value

    labels = metric.get("labels", {})
    # Extract component information - preserve empty strings, only None if truly missing
    component = metric.get("component")
    if component is None:
        component = labels.get("device")
    # Extract cluster information - preserve empty strings, only None if truly missing
    cluster = metric.get("cluster")
    if cluster is None:
        cluster = labels.get("s_cluster")

    return (
        f"time: {metric['timestamp']}, metric_name: {metric['metric']}, metric_value: {metric_value}, "
        f"threshold: {metric.get('threshold')}, cluster: {cluster}, node: {metric['node']}, component: {component}"
    )


def _timeseries_entry(sample: PrometheusMetricEntry) -> TimeseriesEntry:
    return {
        # `ts` is what the service filters on; the body's `time:` (seconds) is never
        # parsed, it only keeps the line identical to other producers' output.
        "ts": sample["timestamp"] * _NS,
        "resources": [{"kind": "node", "hostname": sample["node"]}],
        "body": _render_metric_body(sample),
    }


class PromQLMetricsConnector:
    """Collector for a Prometheus-compatible backend, including VictoriaMetrics.

    Each instance handles exactly one Source. For multiple Sources from the same
    backend, instantiate per Source — failure isolation lives at the instance
    boundary. Templates are bundled with the connector; the customer supplies a
    cluster name and (optionally) a templates dict to extend or override. With
    `cluster_from_context`, a non-empty context `cluster` replaces the configured
    cluster for that context's queries.
    """

    def __init__(
        self,
        *,
        endpoint: str,
        cluster: str,
        cluster_from_context: bool = False,
        auth: Auth | None = None,
        source: Source = Source.NODE_METRICS,
        templates: dict[Source, dict[str, str]] = TEMPLATES,
        timeout_seconds: float = 60.0,
        step_seconds: int = DEFAULT_STEP_SECONDS,
        node_label: str = DEFAULT_NODE_LABEL,
        cluster_label: str = DEFAULT_CLUSTER_LABEL,
        nvl_domain_enabled: bool = True,
        nvl_domain_query: str | None = None,
        nvl_domain_label: str = "DCGM_FI_DEV_FABRIC_CLUSTER_UUID",
        nvl_domain_device_label: str = "UUID",
    ):
        if source not in templates:
            raise ValueError(f"no templates registered for source {source}")
        for setting, label in (
            ("node_label", node_label), ("cluster_label", cluster_label),
            ("nvl_domain_label", nvl_domain_label), ("nvl_domain_device_label", nvl_domain_device_label),
        ):
            if not isinstance(label, str) or not _LABEL_IDENTIFIER.fullmatch(label):
                raise MCAError(f"promql.{setting}={label!r} must match [a-zA-Z_][a-zA-Z0-9_]*")
        self._source = source
        self._templates = templates[source]
        self._endpoint = endpoint.rstrip("/")
        self._cluster = cluster
        self._cluster_from_context = cluster_from_context
        self._node_label = node_label
        self._cluster_label = cluster_label
        self._nvl_domain_enabled = nvl_domain_enabled
        self._nvl_domain_query = nvl_domain_query
        self._nvl_domain_label = nvl_domain_label
        self._nvl_domain_device_label = nvl_domain_device_label
        self._nvl_domain_source = f"promql:{id(self)}"
        if nvl_domain_query is not None and (not isinstance(nvl_domain_query, str) or not nvl_domain_query.strip()):
            raise MCAError("promql.nvl_domain_query must be a non-empty query template")
        self._timeout = timeout_seconds
        self._step = step_seconds
        if step_seconds <= 0:
            raise MCAError("promql.step_seconds must be positive")
        self._auth = auth
        self._client = PrometheusClient(
            endpoint=endpoint,
            auth=auth,
            timeout_seconds=timeout_seconds,
        )
        # Kept as an alias for callers that inspect the configured session.
        self._session = self._client.session

    @property
    def source(self) -> Source:
        return self._source

    @property
    def nvl_domain_discovery_enabled(self) -> bool:
        return self._nvl_domain_enabled

    def collect_nvl_domain_evidence(self, context: ExecutionContext) -> list[DomainEvidence]:
        """Read physical identity without depending on a particular metric family.

        A raw range selector retains storage sample times and metric names.
        It avoids lookback, expression retiming, and cross-family collisions.
        """
        nodes = [node for node in context.get("nodes", []) if node]
        if not self._nvl_domain_enabled or not nodes:
            return []
        start = assert_aware(context["start_time"], "start_time").timestamp()
        end = assert_aware(context["end_time"], "end_time").timestamp()
        cluster = query_cluster(context, self._cluster, from_context=self._cluster_from_context)
        nodes_regex = "|".join(re2_escape(node) for node in nodes)
        if self._nvl_domain_query is None:
            query = (
                "{" + f"{self._cluster_label}={promql_string(cluster)},"
                f"{self._node_label}=~{promql_string(nodes_regex)},"
                f'{self._nvl_domain_label}!=""' + "}"
            )
        else:
            query = self._nvl_domain_query.format(
                cluster=cluster, nodes=nodes_regex, node_label=self._node_label,
                cluster_label=self._cluster_label,
            ).strip()
            if not re.fullmatch(r"(?:[a-zA-Z_:][a-zA-Z0-9_:]*)?(?:\{.*\})?", query, flags=re.DOTALL):
                raise MCAError("promql.nvl_domain_query must be a raw metric selector")
            scope = (
                f"{self._cluster_label}={promql_string(cluster)},"
                f"{self._node_label}=~{promql_string(nodes_regex)}"
            )
            if query.endswith("}"):
                prefix = query[:-1].rstrip().rstrip(",")
                query = prefix + ("" if prefix.endswith("{") else ",") + scope + "}"
            else:
                query += "{" + scope + "}"
        duration = math.ceil(end - start) + 1
        if duration <= 0:
            return []
        series = self._client.query(
            name="nvl_domain_discovery", query=f"{query}[{duration}s]", timestamp=end,
        )
        observed: dict[tuple[str, str, str], set[float]] = {}
        for item in series:
            if not isinstance(item, dict) or not isinstance(item.get("metric"), dict):
                continue
            labels = item.get("metric", {})
            node = labels.get(self._node_label)
            device = labels.get(self._nvl_domain_device_label)
            if (
                not isinstance(node, str) or not node or not isinstance(device, str) or not device
                or labels.get(self._cluster_label, cluster) != cluster
            ):
                continue
            domain = domain_identifier(
                labels.get(self._nvl_domain_label, ""),
                require_uuid=self._nvl_domain_label == "DCGM_FI_DEV_FABRIC_CLUSTER_UUID",
            ) or ""
            for original, _ in item.get("values", []):
                try:
                    timestamp = float(original)
                except (ValueError, TypeError):
                    continue
                if math.isfinite(timestamp) and start <= timestamp <= end:
                    observed.setdefault((node, domain, device), set()).add(timestamp)
        return [
            DomainEvidence(
                node, domain, device, source=self._nvl_domain_source,
                sample_times=frozenset(times), max_age_seconds=2 * self._step,
            )
            for (node, domain, device), times in observed.items()
        ]

    def collect(self, context: ExecutionContext) -> list[Observation]:
        """Render queries and combine samples into one observation, or none without nodes/data.

        Missing template keys are logged and skipped; query, time-validation,
        context-cluster and sample-conversion exceptions propagate.
        """
        # Drop empty strings: `re.escape("")` is `""`, which would render the
        # selector as `net_host_name=~""` and match every series in the cluster.
        nodes = [n for n in (context.get("nodes") or []) if n]
        if not nodes:
            return []
        # Reject naive datetimes; the service rejects them and parsing them
        # into Unix epoch silently anchors to the blueprint host's local TZ.
        start = assert_aware(context["start_time"], "start_time")
        end = assert_aware(context["end_time"], "end_time")
        start_s = int(start.timestamp())
        end_s = int(end.timestamp())
        cluster = query_cluster(context, self._cluster, from_context=self._cluster_from_context)
        samples: list[PrometheusMetricEntry] = []
        # Escape RE2 metacharacters without escaping hyphens. Bundled templates
        # place this regex in a backtick raw string to preserve its backslashes.
        nodes_regex = "|".join(re2_escape(n) for n in nodes)
        issues: list[str] = []
        first_error: Exception | None = None
        answered = 0
        for name, tmpl in self._templates.items():
            try:
                query = tmpl.format(
                    name=name,
                    cluster=cluster,
                    nodes=nodes_regex,
                    node_label=self._node_label,
                    cluster_label=self._cluster_label,
                )
            except KeyError as e:
                logger.warning(f"promql template {name!r} missing kwarg {e}; skipping")
                issues.append(f"template {name!r} is missing {e}")
                continue
            # One failed query leaves the others' evidence usable; the collection is then partial, not ok.
            try:
                samples.extend(self._query_range(name, query, start_s, end_s, cluster))
            except (RequestException, PromQLStatusError) as e:
                reason = request_failure_reason(e) if isinstance(e, RequestException) else e.reason
                detail = f": {e.detail}" if isinstance(e, PromQLStatusError) and e.detail else ""
                logger.warning(f"promql query {name!r} failed: {reason}{detail}")
                issues.append(f"query {name!r}: {reason}")
                first_error = first_error or e
                continue
            answered += 1

        if first_error is not None and answered == 0:
            raise first_error
        observations = self._observations(context, samples)
        if issues:
            raise PartialCollectionError("; ".join(issues), observations)
        return observations

    def _observations(self, context: ExecutionContext, samples: list[PrometheusMetricEntry]) -> list[Observation]:
        if not samples:
            return []
        return [
            {
                "context": {
                    "time_interval": {"start": context["start_time"], "end": context["end_time"]},
                    "source": self._source,
                },
                "body": json.dumps([_timeseries_entry(sample) for sample in samples]),
            }
        ]

    def _query_range(
        self, name: str, query: str, start_s: int, end_s: int, queried_cluster: str
    ) -> list[PrometheusMetricEntry]:
        """Fetch and map range samples, skipping missing node labels and invalid timestamps.

        A response without usable success, including a success without a result list, raises PromQLStatusError;
        transport, HTTP and JSON failures raise RequestException. Series without a node label and points with invalid
        timestamps are skipped.
        """
        result = self._client.query_range(
            name=name,
            query=query,
            start=start_s,
            end=end_s,
            step=self._step,
            raise_on_status=True,
        )
        out: list[PrometheusMetricEntry] = []
        for series in result:
            labels = series.get("metric", {}) or {}
            node = labels.get(self._node_label)
            if not node:
                # A node_metrics entry must declare its node; the service never
                # parses one out of a metric body. Aggregations that drop
                # the node label are unattributable; skip rather than emit
                # unscoped points.
                continue
            # Templates that aggregate (e.g. `max by (<node label>) (...)`)
            # drop the cluster label, so fall back to the queried
            # cluster — the value is known either way.
            cluster = labels.get(self._cluster_label) or queried_cluster
            component = labels.get(DEFAULT_COMPONENT_LABEL)
            for ts, val in series.get("values", []) or []:
                try:
                    timestamp = int(float(ts))
                except (TypeError, ValueError):
                    continue
                entry: PrometheusMetricEntry = {
                    "timestamp": timestamp,
                    "value": str(val),
                    "metric": name,
                    "labels": labels,
                    "node": node,
                }
                if cluster:
                    entry["cluster"] = cluster
                if component:
                    entry["component"] = component
                out.append(entry)
        return out
