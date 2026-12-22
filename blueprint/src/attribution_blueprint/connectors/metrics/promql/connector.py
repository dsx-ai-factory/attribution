# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import json
import re
from collections.abc import Mapping
from datetime import datetime
from math import ceil
from typing import NotRequired, TypedDict

from loguru import logger
from requests import RequestException

from attribution_blueprint.connectors import request_failure_reason, without_tracebacks
from attribution_blueprint.connectors.auth import Auth
from attribution_blueprint.connectors.cluster import query_cluster
from attribution_blueprint.connectors.metrics.promql.client import (
    PrometheusClient,
    PromQLStatusError,
    re2_escape,
)
from attribution_blueprint.connectors.metrics.promql.raw_samples import RawSampleProcessor, RawSampleTemplate
from attribution_blueprint.connectors.metrics.promql.templates import bundled_templates
from attribution_blueprint.exceptions import MCAError, PartialCollectionError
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
        filter_by_cluster: bool = True,
        auth: Auth | None = None,
        source: Source = Source.NODE_METRICS,
        templates: Mapping[Source, Mapping[str, str | RawSampleTemplate]] | None = None,
        timeout_seconds: float = 60.0,
        step_seconds: int = DEFAULT_STEP_SECONDS,
        node_label: str = DEFAULT_NODE_LABEL,
        cluster_label: str = DEFAULT_CLUSTER_LABEL,
        exclude_devices: str | None = None,
    ):
        source_templates = (
            bundled_templates(source, filter_by_cluster=filter_by_cluster)
            if templates is None
            else templates.get(source)
        )
        if source_templates is None:
            raise ValueError(f"no templates registered for source {source}")
        for setting, label in (("node_label", node_label), ("cluster_label", cluster_label)):
            if not isinstance(label, str) or not _LABEL_IDENTIFIER.fullmatch(label):
                raise MCAError(f"promql.{setting}={label!r} must match [a-zA-Z_][a-zA-Z0-9_]*")
        self._exclude_devices: re.Pattern[str] | None = None
        if exclude_devices is not None and exclude_devices != "":
            if not isinstance(exclude_devices, str):
                raise MCAError(f"promql.exclude_devices={exclude_devices!r} must be a regex string")
            try:
                self._exclude_devices = re.compile(exclude_devices)
            except re.error as e:
                raise MCAError(f"promql.exclude_devices={exclude_devices!r} is not a valid regex: {e}") from e
        self._source = source
        self._templates = source_templates
        self._endpoint = endpoint.rstrip("/")
        self._cluster = cluster
        self._cluster_from_context = cluster_from_context
        self._node_label = node_label
        self._cluster_label = cluster_label
        self._timeout = timeout_seconds
        self._step = step_seconds
        self._auth = auth
        self._client = PrometheusClient(
            endpoint=endpoint,
            auth=auth,
            timeout_seconds=timeout_seconds,
        )
        # Kept as an alias for callers that inspect the configured session.
        self._session = self._client.session
        # collect() reads each query's whole result, so truncated stays False.
        self.not_queried, self.truncated = False, False
        self.first_failure: Exception | None = None

    @property
    def source(self) -> Source:
        return self._source

    def collect(self, context: ExecutionContext) -> list[Observation]:
        """Render queries and combine samples into one observation, or none without nodes/data.

        Missing template keys are logged and skipped; MCAError is raised when every template of a non-empty set is
        skipped. When every rendered query fails with RequestException or PromQLStatusError, the first failure
        propagates; otherwise such a failure or a skipped template raises PartialCollectionError with the
        observations. Time-validation, context-cluster and sample-conversion exceptions propagate.

        Each call first resets ``first_failure``, and keeps ``not_queried`` True until it sends a query. It then sets
        ``first_failure`` to the error of the first query that failed while another query answered.
        """
        self.not_queried, self.first_failure = True, None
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
        skipped_templates = 0
        for name, tmpl in self._templates.items():
            try:
                query = (tmpl.query if isinstance(tmpl, RawSampleTemplate) else tmpl).format(
                    name=name,
                    cluster=cluster,
                    nodes=nodes_regex,
                    node_label=self._node_label,
                    cluster_label=self._cluster_label,
                )
            except KeyError as e:
                logger.warning(f"promql template {name!r} missing kwarg {e}; skipping")
                issues.append(f"template {name!r} is missing {e}")
                skipped_templates += 1
                continue
            self.not_queried = False
            # One failed query leaves the others' evidence usable; the collection is then partial, not ok.
            try:
                if isinstance(tmpl, RawSampleTemplate):
                    samples.extend(
                        self._query_raw_samples(
                            name, query, processor=tmpl.processor, start=start, end=end, cluster=cluster
                        )
                    )
                else:
                    samples.extend(self._query_range(name, query, start_s, end_s, cluster))
            except (RequestException, PromQLStatusError) as e:
                reason = request_failure_reason(e) if isinstance(e, RequestException) else e.reason
                detail = f": {e.detail}" if isinstance(e, PromQLStatusError) and e.detail else ""
                logger.warning(f"promql query {name!r} failed: {reason}{detail}")
                issues.append(f"query {name!r}: {reason}")
                first_error = first_error or e
                continue
            answered += 1

        if skipped_templates and skipped_templates == len(self._templates):
            raise MCAError(f"no promql query template rendered: {'; '.join(issues)}")
        if first_error is not None and answered == 0:
            raise first_error
        self.first_failure = without_tracebacks(first_error)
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

    def _is_excluded_device(self, labels: Mapping[str, str]) -> bool:
        if self._exclude_devices is None:
            return False
        device = labels.get(DEFAULT_COMPONENT_LABEL)
        return isinstance(device, str) and self._exclude_devices.fullmatch(device) is not None

    def _query_raw_samples(
        self, name: str, query: str, *, processor: RawSampleProcessor, start: datetime, end: datetime, cluster: str
    ) -> list[PrometheusMetricEntry]:
        """Fetch a raw range vector and format the processor's selected points."""
        end_s = end.timestamp()
        # Include the last partial second; the processor receives the exact job bounds.
        result = self._client.query(name=name, query=query, timestamp=ceil(end_s), raise_on_status=True)
        return [
            {
                "timestamp": int(time_s),
                "value": str(value),
                "metric": name,
                "labels": labels,
                "node": node,
                "cluster": labels.get(self._cluster_label) or cluster,
            }
            for labels, time_s, value in processor(
                result,
                start_s=start.timestamp(),
                end_s=end_s,
                node_label=self._node_label,
                cluster_label=self._cluster_label,
            )
            if (node := labels.get(self._node_label)) and not self._is_excluded_device(labels)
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
            if self._is_excluded_device(labels):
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
