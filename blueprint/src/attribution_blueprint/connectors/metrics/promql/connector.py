# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import json
import re
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from math import ceil

import requests
from loguru import logger
from requests import RequestException

from attribution_blueprint.connectors import request_failure_reason
from attribution_blueprint.connectors.auth import Auth
from attribution_blueprint.connectors.cluster import query_cluster
from attribution_blueprint.connectors.metrics.promql.client import (
    DEFAULT_CLUSTER_LABEL,
    DEFAULT_COMPONENT_LABEL,
    DEFAULT_NODE_LABEL,
    DEFAULT_STEP_SECONDS,
    PrometheusMetricEntry,
    PromQLQueryClient,
    PromQLStatusError,
    nodes_regex,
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

DEFAULT_NODE_CHUNK_SIZE = 100
DEFAULT_LOOKAHEAD_SECONDS = 300
# Concurrent queries per batch; enough to overlap network latency without
# hammering the backend.
_MAX_IN_FLIGHT = 4
_NS = 10**9  # PromQL sample times are unix seconds; `ts` is nanoseconds
_LABEL_IDENTIFIER = re.compile(r"[a-zA-Z_][a-zA-Z0-9_]*")

__all__ = ["PrometheusMetricEntry", "PromQLMetricsConnector", "DEFAULT_NODE_LABEL", "DEFAULT_STEP_SECONDS"]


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


class _ClusterQueriesFailed(Exception):
    """Every batch query for one cluster failed; `cause` is the first failure."""

    def __init__(self, cause: Exception):
        super().__init__(str(cause))
        self.cause = cause


class PromQLMetricsConnector:
    """Collector for a Prometheus-compatible backend, including VictoriaMetrics.

    Each instance handles exactly one Source. For multiple Sources from the same
    backend, instantiate per Source — failure isolation lives at the instance
    boundary. Templates are bundled with the connector; the customer supplies a
    cluster name and (optionally) a templates dict to extend or override.

    `collect(context)` queries per context. `collect_batch(contexts)` queries the
    union of a batch's nodes once per template (chunked, concurrent, best
    effort) and slices the samples per context by node and time.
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
        node_chunk_size: int = DEFAULT_NODE_CHUNK_SIZE,
        lookahead_seconds: int = DEFAULT_LOOKAHEAD_SECONDS,
        node_label: str = DEFAULT_NODE_LABEL,
        cluster_label: str = DEFAULT_CLUSTER_LABEL,
        exclude_devices: str | None = None,
        component_label: str = DEFAULT_COMPONENT_LABEL,
        session: requests.Session | None = None,
    ):
        source_templates = (
            bundled_templates(source, filter_by_cluster=filter_by_cluster)
            if templates is None
            else templates.get(source)
        )
        if source_templates is None:
            raise ValueError(f"no templates registered for source {source}")
        if step_seconds <= 0:
            raise ValueError(f"step_seconds must be positive, got {step_seconds}")
        if node_chunk_size <= 0:
            raise ValueError(f"node_chunk_size must be positive, got {node_chunk_size}")
        if lookahead_seconds < 0:
            raise ValueError("lookahead_seconds must not be negative")
        for setting, label in (("node_label", node_label), ("cluster_label", cluster_label)):
            if not isinstance(label, str) or _LABEL_IDENTIFIER.fullmatch(label) is None:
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
        self._node_chunk_size = node_chunk_size
        self._lookahead = timedelta(seconds=lookahead_seconds)
        self._client = PromQLQueryClient(
            endpoint=endpoint,
            auth=auth,
            timeout_seconds=timeout_seconds,
            node_label=node_label,
            cluster_label=cluster_label,
            component_label=component_label,
            session=session,
        )
        self._session = self._client._session

    @property
    def source(self) -> Source:
        return self._source

    def collect(self, context: ExecutionContext) -> list[Observation]:
        """Render queries and combine samples into one observation, or none without nodes/data.

        Missing template keys are logged and skipped. When every template in a non-empty set is skipped, raises
        MCAError. When every rendered query fails, raises the first request or status error. Otherwise, a failed
        query or skipped template raises PartialCollectionError with the available observations.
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
        cluster = query_cluster(context, self._cluster, from_context=self._cluster_from_context)
        rendered, issues = self._render(nodes, cluster, self._templates)
        entries: list[PrometheusMetricEntry] = []
        first_error: Exception | None = None
        answered = 0
        for name, query in rendered:
            # One failed query leaves the others' evidence usable; the collection is then partial, not ok.
            try:
                entries.extend(self._query_template(name, query, start, end, cluster))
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
        observations = self._observation(context, entries)
        if issues:
            raise PartialCollectionError("; ".join(issues), observations)
        return observations

    def collect_batch(self, contexts: Sequence[ExecutionContext]) -> dict[str, list[Observation] | Exception]:
        """Query the union of the batch's nodes once per template and cluster, and slice per context.

        When every queried cluster fails, raise the first failure, as a batch
        with one cluster always has. When only some clusters fail, the healthy
        ones keep their observations and each context of a failed cluster maps
        to an exception naming that cluster.
        """
        by_cluster: dict[str, list[ExecutionContext]] = {}
        for ctx in contexts:
            cluster = query_cluster(ctx, self._cluster, from_context=self._cluster_from_context)
            by_cluster.setdefault(cluster, []).append(ctx)
        result: dict[str, list[Observation] | Exception] = {}
        failed: dict[str, Exception] = {}
        any_cluster_succeeded = False
        for cluster, group in by_cluster.items():
            try:
                observations, queried = self._collect_batch_for_cluster(group, cluster)
            except _ClusterQueriesFailed as exc:
                failed[cluster] = exc.cause
                error = RuntimeError(f"promql batch collection failed for cluster {cluster!r}: {exc.cause}")
                result.update({str(ctx["id"]): error for ctx in group})
                continue
            any_cluster_succeeded = any_cluster_succeeded or queried
            result.update(observations)
        if failed and not any_cluster_succeeded:
            raise next(iter(failed.values()))
        return result

    def _collect_batch_for_cluster(
        self, contexts: list[ExecutionContext], cluster: str
    ) -> tuple[dict[str, list[Observation] | Exception], bool]:
        """Collect one cluster's contexts; return their observations and whether any query ran.

        Raises `_ClusterQueriesFailed` when every query for the cluster fails.
        """
        if not contexts:
            return {}, False
        windows = {
            str(ctx["id"]): (
                assert_aware(ctx["start_time"], "start_time"),
                assert_aware(ctx["end_time"], "end_time") + self._lookahead,
            )
            for ctx in contexts
        }
        nodes = sorted({node for ctx in contexts for node in (ctx.get("nodes") or []) if node})
        if not nodes:
            logger.info(
                f"promql batch cluster={cluster!r}: jobs={len(contexts)} queries=0 failed=0 series=0 (no nodes)"
            )
            return {str(ctx["id"]): [] for ctx in contexts}, False
        start = min(window[0] for window in windows.values())
        end = max(window[1] for window in windows.values())
        chunks = [
            nodes[offset : offset + self._node_chunk_size] for offset in range(0, len(nodes), self._node_chunk_size)
        ]
        range_templates = {
            name: tmpl for name, tmpl in self._templates.items() if not isinstance(tmpl, RawSampleTemplate)
        }
        raw_templates = {name: tmpl for name, tmpl in self._templates.items() if isinstance(tmpl, RawSampleTemplate)}
        queries = [query for chunk in chunks for query in self._render(chunk, cluster, range_templates)[0]]
        entries, failures = self._query_batch(queries, start, end, cluster)
        series = len({(entry["metric"], entry["node"], tuple(sorted(entry["labels"].items()))) for entry in entries})
        logger.info(
            f"promql batch cluster={cluster!r}: jobs={len(contexts)} queries={len(queries)} "
            f"failed={len(failures)} series={series}"
        )
        range_answered = len(queries) > len(failures)
        any_answered = range_answered
        first_error = failures[0] if failures else None
        result: dict[str, list[Observation] | Exception] = {}
        for ctx in contexts:
            ctx_id = str(ctx["id"])
            window_start, window_end = windows[ctx_id]
            nodes = [node for node in (ctx.get("nodes") or []) if node]
            ctx_nodes = {node.lower() for node in nodes}
            start_s = int(window_start.timestamp())
            end_s = int(window_end.timestamp())
            selected = [
                entry
                for entry in entries
                if entry["node"].lower() in ctx_nodes and start_s <= entry["timestamp"] <= end_s
            ]
            if not raw_templates or not nodes:
                result[ctx_id] = self._observation(ctx, selected)
                continue
            # Raw processors use the exact job bounds, excluding batch lookahead.
            raw_queries, issues = self._render(nodes, cluster, raw_templates)
            raw_entries, raw_failures = self._query_batch(
                raw_queries, window_start, assert_aware(ctx["end_time"], "end_time"), cluster
            )
            raw_answered = len(raw_queries) > len(raw_failures)
            any_answered = any_answered or raw_answered
            errors = [*failures, *raw_failures]
            if errors:
                first_error = first_error or errors[0]
            if errors and not (raw_answered or range_answered):
                result[ctx_id] = errors[0]
                continue
            observations = self._observation(ctx, [*selected, *raw_entries])
            issues.extend(str(error) for error in errors)
            result[ctx_id] = PartialCollectionError("; ".join(issues), observations) if issues else observations
        if first_error is not None and not any_answered:
            raise _ClusterQueriesFailed(first_error)
        return result, any_answered

    def _render(
        self, nodes: list[str], cluster: str, templates: Mapping[str, str | RawSampleTemplate]
    ) -> tuple[list[tuple[str, str]], list[str]]:
        """Render templates for the nodes and cluster.

        Args:
            nodes: Nodes to include in each query.
            cluster: Cluster to include in each query.
            templates: Queries to render.

        Returns:
            Rendered queries and one issue per skipped template.

        Raises:
            MCAError: Every configured query template is missing an argument.
        """
        rendered: list[tuple[str, str]] = []
        issues: list[str] = []
        regex = nodes_regex(nodes)
        for name, tmpl in templates.items():
            try:
                rendered.append(
                    (
                        name,
                        (tmpl.query if isinstance(tmpl, RawSampleTemplate) else tmpl).format(
                            name=name,
                            cluster=cluster,
                            nodes=regex,
                            node_label=self._node_label,
                            cluster_label=self._cluster_label,
                        ),
                    )
                )
            except KeyError as e:
                logger.warning(f"promql template {name!r} missing kwarg {e}; skipping")
                issues.append(f"template {name!r} is missing {e}")
        if rendered == [] and issues != []:
            raise MCAError(f"no promql query template rendered: {'; '.join(issues)}")
        return rendered, issues

    def _query_batch(
        self, queries: list[tuple[str, str]], start: datetime, end: datetime, cluster: str
    ) -> tuple[list[PrometheusMetricEntry], list[Exception]]:
        """Run the queries concurrently; return the samples of those that succeeded and the failures of the rest."""
        failures: list[Exception] = []

        def run(item: tuple[str, str]) -> list[PrometheusMetricEntry]:
            name, query = item
            try:
                return self._query_template(name, query, start, end, cluster)
            except Exception as exc:
                logger.warning(f"promql batch cluster={cluster!r} query {name!r} failed: {exc}")
                failures.append(exc)
                return []

        if len(queries) <= 1:
            pages = [run(item) for item in queries]
        else:
            with ThreadPoolExecutor(max_workers=min(_MAX_IN_FLIGHT, len(queries))) as executor:
                pages = list(executor.map(run, queries))
        return [entry for page in pages for entry in page], failures

    def _query_template(
        self, name: str, query: str, start: datetime, end: datetime, cluster: str
    ) -> list[PrometheusMetricEntry]:
        """Query one template with the API that matches its sample type."""
        template = self._templates[name]
        if isinstance(template, RawSampleTemplate):
            return self._query_raw_samples(
                name, query, processor=template.processor, start=start, end=end, cluster=cluster
            )
        samples = self._client.query_range(
            name, query, start, end, step_seconds=self._step, cluster=cluster, raise_on_status=True
        )
        return [sample for sample in samples if not self._is_excluded_device(sample["labels"])]

    def _observation(self, context: ExecutionContext, entries: list[PrometheusMetricEntry]) -> list[Observation]:
        if not entries:
            return []
        return [
            {
                "context": {
                    "time_interval": {"start": context["start_time"], "end": context["end_time"]},
                    "source": self._source,
                },
                "body": json.dumps([_timeseries_entry(entry) for entry in entries]),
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
        result = self._client.query_raw_samples(name, query, ceil(end_s))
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
