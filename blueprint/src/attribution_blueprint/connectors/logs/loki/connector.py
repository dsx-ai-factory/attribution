# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import json
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import requests
from loguru import logger
from requests.exceptions import InvalidJSONError, RequestException

from attribution_blueprint.connectors import request_failure_reason
from attribution_blueprint.connectors.auth import Auth, credential_identity
from attribution_blueprint.connectors.logs import DEFAULT_TIME_INTERVAL, log_observation, unix_ns
from attribution_blueprint.connectors.logs.envelope import extract_body_and_node as _extract_body_and_node
from attribution_blueprint.connectors.logs.loki.client import (
    DEFAULT_MAX_PAGES,
    LokiEntry,
    LokiQueryBudgetExceeded,
    LokiQueryClient,
    datetime_to_nanoseconds,
)
from attribution_blueprint.connectors.logs.loki.range_cache import LokiRangeCache
from attribution_blueprint.connectors.logs.loki.templates import TEMPLATES
from attribution_blueprint.exceptions import MCAError, PartialCollectionError
from attribution_blueprint.telemetry import MeteredSession, QueryTruncation, record_paginated_query
from attribution_blueprint.types import (
    ExecutionContext,
    NodeResource,
    Observation,
    ReplicaResource,
    Source,
    TimeseriesEntry,
    assert_aware,
    context_run_id,
)

DEFAULT_LIMIT = 5000
DEFAULT_NODE_LABEL = "host_name"
QUERY_PATH = "/loki/api/v1/query_range"
DEFAULT_NODE_CHUNK_SIZE = 50
# Concurrent queries per batch; enough to overlap network latency without
# hammering the backend.
_MAX_IN_FLIGHT = 4

# Cap on cached entries materialized per query when extending a context's slice
# into the deep past. Without it, a long context on a cluster-wide query pulls
# every cached line back to its start, and a batch of them exhausts memory.
_MAX_CACHED_ENTRIES = 50_000


def _entry_node(entry: LokiEntry) -> str:
    """Return an entry's node lowercased, matching the per-context slice key."""
    node = entry["node"]
    return node.lower() if isinstance(node, str) else ""


# RE2 metacharacters (https://github.com/google/re2/wiki/Syntax). Unlike
# Python re, RE2 rejects unrecognized escape sequences (e.g. `\-`), so
# re.escape() can't be used for Loki — it backslashes too many characters.
_RE2_METAS = frozenset(r".\+*?()[]{}|^$")


def _re2_escape(s: str) -> str:
    return "".join("\\" + c if c in _RE2_METAS else c for c in s)


# Hard cap on requests per query, across all of its 30-minute windows, so a
# pathologically chatty query can't run forever. Every request counts, empty
# windows included, so 500 pages cover 250 hours of a quiet job; at
# DEFAULT_LIMIT=5000 a chatty one stops after 2.5M entries.
MAX_PAGES = DEFAULT_MAX_PAGES
# Why a collection is truncated, for each way a query can leave entries unread.
_TRUNCATION_REASONS = {
    QueryTruncation.PAGE_LIMIT: "a query reached MAX_PAGES={max_pages}",
    QueryTruncation.REQUEST_ERROR: "a later page request failed, so entries in its time range may be unread",
    QueryTruncation.TIMESTAMP_TIE: "a full page shares one timestamp, so entries at that timestamp may be unread",
}


class LokiConnector:
    """Collector that fetches one Source from a Loki backend.

    Each instance handles exactly one Source. To serve both SYSLOG and APPLOG
    from the same backend, instantiate twice — failure isolation per Source
    lives at the instance boundary.

    `collect(context)` queries per context. `collect_batch(contexts)` fetches
    one window for a whole batch and slices the result per context by node and
    time. Both read through `LokiQueryClient` (bounded, bisected, forward
    requests), optionally through a `LokiRangeCache` so overlapping windows
    only fetch the five-minute buckets they lack. With a cache and a trailing
    `batch_window_hours`, each context is still sliced over its whole window:
    the part before the fetched window comes from buckets earlier batches
    stored, so a long workload gains coverage with every pass at no extra
    query. The orchestrator uses `collect_batch` when `[collection] mode =
    "batch"`.
    """

    def __init__(
        self,
        *,
        endpoint: str,
        auth: Auth,
        source: Source,
        query_kwargs: dict[str, str],
        templates: dict[Source, list[str] | str] = TEMPLATES,
        timeout_seconds: float = 60.0,
        limit: int = DEFAULT_LIMIT,
        node_label: str | None = DEFAULT_NODE_LABEL,
        batch_window_hours: float = 0.0,
        batch_node_filter: bool = False,
        node_chunk_size: int = DEFAULT_NODE_CHUNK_SIZE,
        range_cache: LokiRangeCache | None = None,
        session: requests.Session | None = None,
        clock: Callable[[], datetime] | None = None,
    ):
        if source not in templates:
            raise ValueError(f"no templates registered for source {source}")
        if batch_window_hours < 0:
            raise ValueError(f"batch_window_hours must not be negative, got {batch_window_hours}")
        if node_chunk_size <= 0:
            raise ValueError(f"node_chunk_size must be positive, got {node_chunk_size}")
        self._source = source
        # The v1 design spec types templates as dict[Source, str] (one query
        # per source). The blueprint extends this to a list so a single
        # Source can carry multiple ORed queries — see the bundled SYSLOG
        # set. Accept either shape so customers following the PDF aren't
        # broken when they pass a string.
        tmpl_val = templates[source]
        self._templates = [tmpl_val] if isinstance(tmpl_val, str) else list(tmpl_val)
        self._query_kwargs = query_kwargs
        # Retained so the CLI override path can inherit endpoint/auth/etc.
        # from a TOML-built instance when only some Loki flags are passed.
        self._endpoint = endpoint.rstrip("/")
        self._auth = auth
        self._timeout = timeout_seconds
        self._limit = limit
        # When set, the connector splices `<node_label>=~"n1|n2|..."` into
        # each query's first label selector to keep per-ExecutionContext
        # fetches scoped to that ExecutionContext's nodes, and reads each
        # entry's node from that label. Set to None for cluster-wide queries.
        self._node_label = node_label
        self._session = MeteredSession("loki", (QUERY_PATH,)) if session is None else session
        kwargs = auth.request_kwargs()
        if "headers" in kwargs:
            self._session.headers.update(kwargs["headers"])
        if "cert" in kwargs:
            self._session.cert = kwargs["cert"]
        if "verify" in kwargs:
            self._session.verify = kwargs["verify"]
        # Batch mode only: a positive value trims each context to its trailing
        # window before slicing; 0 keeps the whole context window, as
        # `collect` does.
        self._batch_window = timedelta(hours=batch_window_hours) if batch_window_hours > 0 else None
        self._batch_node_filter = batch_node_filter
        self._node_chunk_size = node_chunk_size
        self._range_cache = range_cache
        self._clock = clock if clock is not None else (lambda: datetime.now(timezone.utc))
        # Query-affecting settings that scope cached buckets; the credential
        # digest keeps tenants apart without storing secrets.
        self._cache_config: dict[str, object] = {
            "endpoint": self._endpoint,
            "limit": limit,
            "node_label": node_label,
            "source": source.value,
            "credential_identity": credential_identity(auth),
        }
        self._client = LokiQueryClient(
            endpoint=self._endpoint,
            auth=auth,
            timeout_seconds=timeout_seconds,
            limit=limit,
            max_pages=MAX_PAGES,
            node_label=node_label,
            session=session,
        )

    @property
    def source(self) -> Source:
        return self._source

    def collect(self, context: ExecutionContext) -> list[Observation]:
        """Combine the values the configured queries return into one observation, or none when they return no value.

        Raises:
            MCAError: Every configured query template is missing an argument, so no query ran.
            PartialCollectionError: Paging or a configured query was incomplete; retains available observations.
            RequestException: Every attempted query failed without returning a response.
        """
        # The service requires aware datetimes; reject naive at the boundary
        # rather than propagating them into the wire and triggering a 500.
        start = assert_aware(context["start_time"], "start_time")
        end = assert_aware(context["end_time"], "end_time")
        if self._source == Source.HEALTH_CHECK:
            end = DEFAULT_TIME_INTERVAL[Source.HEALTH_CHECK](context)["end"]
        # Exact nanoseconds; Loki's end is exclusive, so end_time plus 1 ns keeps an entry at end_time, as
        # VictoriaLogs does.
        start_ns = unix_ns(start)
        end_ns = unix_ns(end) + 1
        nodes = context.get("nodes") or []

        all_streams: list[dict] = []
        issues: list[str] = []
        first_error: Exception | None = None
        answered = 0
        truncations: set[QueryTruncation] = set()
        skipped_templates = 0
        for index, tmpl in enumerate(self._templates):
            try:
                query = tmpl.format(
                    job_id=context_run_id(context),
                    **self._query_kwargs,
                )
            except KeyError as e:
                logger.warning(f"loki template missing kwarg {e}; skipping query")
                issues.append(f"query {index} is missing {e}")
                skipped_templates += 1
                continue

            query = self._inject_node_filter(query, nodes)
            # One failed query leaves the others' evidence usable; the collection is then partial, not ok.
            try:
                streams, query_truncations = self._query_paginated(query, start_ns, end_ns)
            except RequestException as e:
                reason = request_failure_reason(e)
                logger.warning(f"loki query {index} failed: {reason}")
                issues.append(f"query {index}: {reason}")
                first_error = first_error or e
                continue
            answered += 1
            truncations |= query_truncations
            all_streams.extend(streams)

        if skipped_templates != 0 and skipped_templates == len(self._templates):
            raise MCAError(f"no loki query template rendered: {'; '.join(issues)}")
        if first_error is not None and answered == 0:
            raise first_error
        observations = (
            [log_observation(source=self._source, entries=self._entries(all_streams), context=context)]
            if all_streams
            else []
        )
        # Entries a query may have left unread come first in the reason, then the queries that failed.
        reasons = [_TRUNCATION_REASONS[truncation].format(max_pages=MAX_PAGES) for truncation in sorted(truncations)]
        if reasons or issues:
            raise PartialCollectionError("; ".join([*reasons, *issues]), observations)
        return observations

    def _entries(self, streams: list[dict]) -> list[TimeseriesEntry]:
        # Multi-template runs and pagination can produce duplicate streams
        # (same labels, overlapping values). Coalesce by label set and dedup
        # (timestamp, line) pairs before encoding so the service doesn't
        # double-count.
        streams = self._merge_streams(streams)
        # One entry per stream value. Node and pod labels ride along as
        # per-entry resources only when the stream carries them.
        timeseries: list[TimeseriesEntry] = []
        for stream in streams:
            labels = stream.get("stream") or {}
            stream_node = labels.get(self._node_label) if self._node_label else None
            replica = labels.get("pod")
            for ts, line in stream.get("values") or []:
                try:
                    timestamp = int(ts)
                except (TypeError, ValueError):
                    continue
                body, node = _extract_body_and_node(line, stream_node)
                entry: TimeseriesEntry = {"body": body, "ts": timestamp}
                resources: list[NodeResource | ReplicaResource] = []
                if node is not None:
                    resources.append({"kind": "node", "hostname": node})
                if replica is not None:
                    resources.append({"kind": "replica", "name": replica})
                if resources:
                    entry["resources"] = resources
                timeseries.append(entry)
        return timeseries

    @staticmethod
    def _merge_streams(streams: list[dict]) -> list[dict]:
        merged: dict[tuple, dict] = {}
        seen: dict[tuple, set[tuple]] = {}
        for stream in streams:
            labels = stream.get("stream", {}) or {}
            key = tuple(sorted(labels.items()))
            if key not in merged:
                merged[key] = {"stream": dict(labels), "values": []}
                seen[key] = set()
            for entry in stream.get("values", []) or []:
                if len(entry) < 2:
                    continue
                pair = (entry[0], entry[1])
                if pair in seen[key]:
                    continue
                seen[key].add(pair)
                merged[key]["values"].append(entry)
        return list(merged.values())

    def _query_paginated(self, query: str, start_ns: int, end_ns: int) -> tuple[list[dict], set[QueryTruncation]]:
        """Walk Loki's query_range backward in time until the result is unsaturated.

        Loki returns entries newest-first and caps at `limit` per response, so a
        single call silently drops the tail for high-volume windows. We re-issue
        with `end` set to the oldest returned timestamp plus 1ns (Loki's end is
        exclusive, so that timestamp is read again), until a page comes back
        under the cap, a full page covers only the window start's timestamp, a
        later request fails, or we hit MAX_PAGES.

        POST keeps the LogQL out of the URL (Loki's GET path caps at ~8 KiB and
        a long `host_name=~"n1|n2|..."` regex for multi-node attempts blows past it).

        Returns the streams, and each reason the walk may have left entries unread: MAX_PAGES stopped it, a
        full page shared one timestamp, or a request after the first page failed.

        Raises:
            RequestException: The first page failed, leaving no entries from this query.
        """
        out: list[dict] = []
        cur_end = end_ns
        entries = 0
        truncations: set[QueryTruncation] = set()
        for pages in range(1, MAX_PAGES + 1):
            try:
                streams = self._read_page(query, start_ns, cur_end)
            except RequestException as error:
                # The pages already read stay usable; without one, the query failed.
                if not out:
                    raise
                logger.warning(f"loki: a later page failed for query={query[:80]!r}: {request_failure_reason(error)}")
                truncations.add(QueryTruncation.REQUEST_ERROR)
                break
            entry_count = sum(len(s.get("values", []) or []) for s in streams)
            if entry_count == 0:
                break
            out.extend(streams)
            entries += entry_count
            if entry_count < self._limit:
                break
            oldest_ns = min(int(ts) for s in streams for ts, _ in (s.get("values", []) or []))
            # Loki's end is exclusive, so ending at the oldest timestamp plus 1 ns reads that timestamp again and
            # the entries a full page cut there, including at the window start, are not skipped; the repeated ones
            # are merged in _merge_streams.
            next_end = oldest_ns + 1
            if next_end >= cur_end:
                # The whole page shares one timestamp: reading it again would return the same page.
                logger.warning(f"loki: possible truncation at ts={oldest_ns} for query={query[:80]!r}")
                truncations.add(QueryTruncation.TIMESTAMP_TIE)
                if oldest_ns <= start_ns:
                    # Nothing older than the window start is left to read.
                    break
                next_end = oldest_ns
            cur_end = next_end
        else:
            logger.warning(
                f"loki: hit MAX_PAGES={MAX_PAGES} for query={query[:80]!r}; "
                f"older entries before ts={cur_end} may be truncated"
            )
            truncations.add(QueryTruncation.PAGE_LIMIT)
        record_paginated_query("loki", QUERY_PATH, entries=entries, pages=pages, truncations=truncations)
        return out, truncations

    def _read_page(self, query: str, start_ns: int, end_ns: int) -> list[dict]:
        """Read one page of a range query, newest entries first.

        Raises:
            RequestException: The request, its HTTP status or its JSON failed, or the response has no result list.
        """
        response = self._session.post(
            f"{self._endpoint}{QUERY_PATH}",
            data={"query": query, "start": start_ns, "end": end_ns, "limit": self._limit},
            timeout=self._timeout,
        )
        response.raise_for_status()
        payload = response.json()
        response_data = payload.get("data") if isinstance(payload, dict) else None
        result = response_data.get("result") if isinstance(response_data, dict) else None
        if not isinstance(result, list):
            # A response without a result list is malformed: the page's entries are missing, not empty.
            raise InvalidJSONError("the response has no result list", response=response)
        return result

    def collect_batch(self, contexts: Sequence[ExecutionContext]) -> dict[str, list[Observation]]:
        """Fetch one window for the batch and slice it per context.

        Each context receives the lines from its nodes inside its window
        (trimmed to `batch_window_hours` when set). Templates that reference
        `{job_id}` cannot share a query, so they fall back to per-context
        `collect`.
        """
        contexts = list(contexts)
        if not contexts:
            return {}
        if self._source == Source.HEALTH_CHECK or any("{job_id}" in tmpl for tmpl in self._templates):
            return {str(ctx["id"]): self.collect(ctx) for ctx in contexts}
        windows = {str(ctx["id"]): self._context_window(ctx) for ctx in contexts}
        fetch_start = min(window[0] for window in windows.values())
        fetch_end = max(window[1] for window in windows.values())
        queries = self._batch_queries(contexts)
        entries = self._query_batch(queries, fetch_start, fetch_end)
        if self._range_cache is not None:
            # Extend the batch's window back to its earliest context start with
            # buckets earlier batches stored, reading the batch's nodes once;
            # nothing before `fetch_start` is fetched.
            batch_start = min(assert_aware(ctx["start_time"], "start_time") for ctx in contexts)
            if batch_start < fetch_start:
                all_nodes = {node.lower() for ctx in contexts for node in (ctx.get("nodes") or []) if node}
                earlier = self._cached_entries(queries, batch_start, fetch_start, all_nodes)
                if earlier:
                    entries = self._merge_entries([entries, earlier])
        result: dict[str, list[Observation]] = {}
        for ctx in contexts:
            ctx_id = str(ctx["id"])
            window_start, window_end = windows[ctx_id]
            nodes = {node.lower() for node in (ctx.get("nodes") or []) if node}
            if self._range_cache is not None:
                context_start = assert_aware(ctx["start_time"], "start_time")
                if context_start < window_start:
                    window_start = context_start
            start_ns = datetime_to_nanoseconds(window_start)
            end_ns = datetime_to_nanoseconds(window_end)
            selected = [
                entry
                for entry in entries
                if entry["node"] is not None
                and entry["node"].lower() in nodes
                and start_ns <= entry["timestamp"] <= end_ns
            ]
            result[ctx_id] = (
                [self._observation(selected, {**ctx, "start_time": window_start, "end_time": window_end})]
                if selected
                else []
            )
        return result

    def _cached_entries(self, queries: list[str], start: datetime, end: datetime, nodes: set[str]) -> list[LokiEntry]:
        """Return cached entries for `queries` on `nodes` inside `[start, end)` without fetching.

        Node-scoped: only the requested nodes' lines are materialized, so a batch
        pins memory proportional to its nodes, not the cluster. The cap keeps the
        newest `_MAX_CACHED_ENTRIES` per query and reading stops there.
        """
        assert self._range_cache is not None
        now = self._clock()
        pages = [
            self._range_cache.read(
                query=query,
                config=self._cache_config,
                start=start,
                end=end,
                nodes=nodes,
                timestamp=lambda entry: entry["timestamp"],
                now=now,
                node_of=_entry_node,
                max_entries=_MAX_CACHED_ENTRIES,
            )
            for query in queries
        ]
        return self._merge_entries(pages)

    def _context_window(self, context: ExecutionContext) -> tuple[datetime, datetime]:
        start = assert_aware(context["start_time"], "start_time")
        end = assert_aware(context["end_time"], "end_time")
        if self._batch_window is not None:
            start = max(start, end - self._batch_window)
        return start, end

    def _batch_queries(self, contexts: list[ExecutionContext]) -> list[str]:
        """Render batch queries and apply node filters when configured.

        Args:
            contexts: Contexts whose nodes can scope the queries.

        Returns:
            Rendered queries, split into node chunks when needed.

        Raises:
            MCAError: Every configured query template is missing an argument.
        """
        rendered: list[str] = []
        issues: list[str] = []
        for index, tmpl in enumerate(self._templates):
            try:
                rendered.append(tmpl.format(**self._query_kwargs))
            except KeyError as e:
                logger.warning(f"loki template missing kwarg {e}; skipping query")
                issues.append(f"query {index} is missing {e}")
        if rendered == [] and issues != []:
            raise MCAError(f"no loki query template rendered: {'; '.join(issues)}")
        if not (self._batch_node_filter and self._node_label):
            return rendered
        nodes = sorted({node for ctx in contexts for node in (ctx.get("nodes") or []) if node})
        chunks = [
            nodes[offset : offset + self._node_chunk_size] for offset in range(0, len(nodes), self._node_chunk_size)
        ]
        return (
            [self._inject_node_filter(query, chunk) for query in rendered for chunk in chunks] if chunks else rendered
        )

    def _query_batch(
        self, queries: list[str], start: datetime, end: datetime, *, newest_first: bool = False
    ) -> list[LokiEntry]:
        """Run every query over one window; merge, dedup, and order the entries."""

        def run(query: str) -> list[LokiEntry]:
            try:
                return self._query_range(query, start, end, newest_first=newest_first)
            except LokiQueryBudgetExceeded as exc:
                logger.warning(f"loki query {query[:80]!r} truncated: {exc}; keeping {len(exc.entries)} entries")
                return list(exc.entries)

        if len(queries) <= 1:
            pages = [run(query) for query in queries]
        else:
            with ThreadPoolExecutor(max_workers=min(_MAX_IN_FLIGHT, len(queries))) as executor:
                pages = list(executor.map(run, queries))
        return self._merge_entries(pages)

    @staticmethod
    def _merge_entries(pages: Sequence[Sequence[LokiEntry]]) -> list[LokiEntry]:
        """Union entry lists, dropping duplicates by (labels, timestamp, body), in timestamp order."""
        seen: set[tuple[str, int, str]] = set()
        merged: list[LokiEntry] = []
        for page in pages:
            for entry in page:
                key = (json.dumps(entry["labels"], sort_keys=True), entry["timestamp"], entry["body"])
                if key in seen:
                    continue
                seen.add(key)
                merged.append(entry)
        merged.sort(key=lambda entry: entry["timestamp"])
        return merged

    def _query_range(
        self, query: str, start: datetime, end: datetime, *, newest_first: bool = False
    ) -> list[LokiEntry]:
        """Read one inclusive window through the range cache when one is configured."""
        if self._range_cache is None:
            return self._client.query_range(query, start, end, newest_first=newest_first)

        def fetch_missing(rendered: str, range_start: datetime, range_end: datetime) -> list[LokiEntry]:
            range_end_ns = datetime_to_nanoseconds(range_end)
            entries = self._client.query_range(rendered, range_start, range_end, newest_first=newest_first)
            return [entry for entry in entries if entry["timestamp"] < range_end_ns]

        return self._range_cache.query(
            query=query,
            config=self._cache_config,
            start=start,
            end=end + timedelta(microseconds=1),
            inclusive_end_ns=datetime_to_nanoseconds(end),
            fetch=fetch_missing,
            timestamp=lambda entry: entry["timestamp"],
            now=self._clock(),
            node_of=_entry_node,
        )

    def _observation(self, entries: list[LokiEntry], context: ExecutionContext) -> Observation:
        # Every source emits the shared timeseries format, syslog included, so
        # batch slicing and single collection produce the same observation.
        # Node and pod labels ride along as per-entry resources only when the
        # stream carries them.
        timeseries: list[TimeseriesEntry] = []
        for entry in entries:
            line, node = _extract_body_and_node(entry["body"], entry["node"])
            item: TimeseriesEntry = {"body": line, "ts": entry["timestamp"]}
            resources: list[NodeResource | ReplicaResource] = []
            if node is not None:
                resources.append({"kind": "node", "hostname": node})
            replica = entry["labels"].get("pod")
            if replica is not None:
                resources.append({"kind": "replica", "name": replica})
            if resources != []:
                item["resources"] = resources
            timeseries.append(item)
        return log_observation(source=self._source, entries=timeseries, context=context)

    def _inject_node_filter(self, query: str, nodes: list[str]) -> str:
        """Inject `<node_label>=~"<n1|n2|...>"` into every top-level stream
        selector of `query`. Hostnames are RE2-escaped so dots in FQDNs
        don't accidentally broaden the match. Inner `{` / `}` that
        appear inside string literals (double-quoted or backtick-quoted)
        are ignored — stream selectors don't nest in LogQL, but selector
        values may legally contain braces.

        Limitation: this parser tracks selector context by counting `{`/`}`
        outside string literals only; any LogQL pipeline stage that uses a
        second brace-block syntax (`| label_format {...}`, `| json {...}`,
        etc.) will trigger a spurious second injection. Customer templates
        must use the stream-selector position for label-filter braces only.

        Note: Python's re.escape() is too aggressive for RE2 — it backslashes
        hyphens, which RE2 rejects as 'invalid char escape' (hyphens are
        regex-special only inside character classes). Escape only the RE2
        metacharacters that can appear in valid hostnames here.
        """
        if not self._node_label or not nodes:
            return query
        nodes_regex = "|".join(_re2_escape(n) for n in nodes)
        filter_expr = f', {self._node_label}=~"{nodes_regex}"'
        out: list[str] = []
        i = 0
        in_selector = False
        in_dq = False
        in_bq = False
        while i < len(query):
            ch = query[i]
            if in_dq:
                out.append(ch)
                if ch == "\\" and i + 1 < len(query):
                    out.append(query[i + 1])
                    i += 2
                    continue
                if ch == '"':
                    in_dq = False
                i += 1
            elif in_bq:
                out.append(ch)
                if ch == "`":
                    in_bq = False
                i += 1
            elif ch == '"' and in_selector:
                in_dq = True
                out.append(ch)
                i += 1
            elif ch == "`" and in_selector:
                in_bq = True
                out.append(ch)
                i += 1
            elif ch == "{" and not in_selector:
                in_selector = True
                out.append(ch)
                i += 1
            elif ch == "}" and in_selector:
                out.append(filter_expr)
                out.append(ch)
                in_selector = False
                i += 1
            else:
                out.append(ch)
                i += 1
        return "".join(out)
