# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import json
from collections.abc import Mapping
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from loguru import logger
from nvidia_attribution_client import ApiException, AttributorInfoV2, ObservationV2, Scheduler
from pydantic import ValidationError

from attribution_blueprint.connectors.attribution import (
    AttributionConnector,
    AttributorConflictError,
    ObservationConflictError,
    ObservationRejectedError,
)
from attribution_blueprint.connectors.batch import (
    DEFAULT_BATCH_WINDOW_HOURS,
    supports_batch_collection,
    time_bounded_batches,
)
from attribution_blueprint.connectors.execution_contexts import ExecutionContextAdapter
from attribution_blueprint.connectors.logs import LogConnector
from attribution_blueprint.connectors.metrics import MetricsConnector
from attribution_blueprint.connectors.outputs import OutputConnector
from attribution_blueprint.exceptions import PartialCollectionError
from attribution_blueprint.observer import NO_REPORTING, PassObserver
from attribution_blueprint.operations import Stage
from attribution_blueprint.result import ConnectorReport, IngestionReport, enrich_attribution_result, service_outcome
from attribution_blueprint.taxonomy import taxonomy_for_service_value

# Scheduler identities the service accepts on `workload.scheduler`, taken from
# the generated client so the values are not retyped here.
_SUPPORTED_WORKLOAD_SCHEDULERS = frozenset(s.value for s in Scheduler if s is not Scheduler.EMPTY)

# Bounds persisted ingestion reasons; transport errors, which keep their own text, can be long.
_MAX_REASON_CHARS = 500

_RUN_STATS = ("attempted", "started", "attributed", "succeeded", "failed", "conflicted")


def _service_timezone_name(start: datetime, end: datetime, configured: str | None = None) -> str:
    """Return the IANA timezone key required by Attribution Service v2.

    Args:
        start: Timezone-aware workload start timestamp.
        end: Timezone-aware workload end timestamp.
        configured: Optional explicit IANA timezone key.

    Returns:
        A validated IANA timezone key.

    Raises:
        ValueError: If fixed offsets lose regional/DST identity or cannot be
            represented by an IANA timezone key.
    """
    if configured is not None and configured != "":
        try:
            return ZoneInfo(configured).key
        except (TypeError, ZoneInfoNotFoundError) as exc:
            raise ValueError(f"ctx['timezone'] must be a valid IANA timezone key, got {configured!r}") from exc

    tzinfo = start.tzinfo
    if isinstance(tzinfo, ZoneInfo):
        return tzinfo.key

    start_offset = start.utcoffset()
    end_offset = end.utcoffset()
    if start_offset is None or end_offset is None:
        raise ValueError("execution context timestamps must have a defined UTC offset")
    if start_offset != end_offset:
        raise ValueError(
            "execution context spans a UTC offset change without an IANA timezone; "
            "set [eca.slurm] cluster_tz or ctx['timezone']"
        )

    total_seconds = int(start_offset.total_seconds())
    if total_seconds == 0:
        return "UTC"
    hours, remainder = divmod(abs(total_seconds), 3600)
    if remainder != 0:
        raise ValueError(
            f"UTC offset {start_offset} cannot be represented by an IANA fixed-offset zone; "
            "set ctx['timezone'] to the workload's IANA timezone key"
        )
    # POSIX Etc/GMT signs are inverted: UTC-7 is Etc/GMT+7.
    sign = "-" if total_seconds > 0 else "+"
    candidate = f"Etc/GMT{sign}{hours}"
    try:
        ZoneInfo(candidate)
    except ZoneInfoNotFoundError as exc:
        raise ValueError(
            f"UTC offset {start_offset} has no IANA fixed-offset zone; "
            "set ctx['timezone'] to the workload's IANA timezone key"
        ) from exc
    return candidate


class AttributionOrchestrator:
    """Orchestrates discovery -> evidence collection -> service submission -> output."""

    def __init__(
        self,
        execution_context_adapters: list[ExecutionContextAdapter],
        log_connectors: list[LogConnector],
        metrics_connectors: list[MetricsConnector],
        attribution: AttributionConnector,
        outputs: list[OutputConnector],
        dump_observations_dir: Path | None = None,
        gpus_per_node: int | None = None,
        observer: PassObserver = NO_REPORTING,
        collection_mode: str = "context",
        batch_window_hours: float = DEFAULT_BATCH_WINDOW_HOURS,
        batch_max_contexts: int | None = None,
    ):
        self.execution_context_adapters = execution_context_adapters
        self.log_connectors = log_connectors
        self.metrics_connectors = metrics_connectors
        self.attribution = attribution
        self.outputs = outputs
        self.dump_observations_dir = dump_observations_dir
        self.gpus_per_node = gpus_per_node
        self.observer = observer
        # "context" keeps the one-query-per-context flow. "batch" groups the
        # discovered contexts into time-bounded batches and lets collectors
        # that implement `collect_batch` fetch each batch once.
        self.collection_mode = collection_mode
        self.batch_window_hours = batch_window_hours
        self.batch_max_contexts = batch_max_contexts
        # Per-run counters surfaced via `last_run_stats` so callers can decide
        # whether to exit non-zero. `succeeded` counts contexts whose verdict
        # reached at least one output sink. `conflicted` counts contexts rejected
        # because another session already exists, without producing a verdict.
        # `started` counts contexts whose processing began, `attributed` those whose
        # processing ended with a valid result, and `failed` those that ended without
        # one, other than conflicts.
        self.last_run_stats: dict[str, int] = dict.fromkeys(_RUN_STATS, 0)
        self.last_run_summaries: list[dict[str, str]] = []
        # `last_run_discovery_complete` says whether the run's discovery completed,
        # for callers and the observer: False until discovery returns with no
        # adapter reporting `discovery_incomplete`.
        self.last_run_discovery_complete: bool = False

    def analyze(
        self,
        *,
        ids: list[str] | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        nodelist: list[str] | None = None,
    ) -> list[dict]:
        """Run one pass, and tell the observer when it starts and when it ends.

        Each pass first sets every ``last_run_stats`` key to 0, ``last_run_summaries`` to an empty list and
        ``last_run_discovery_complete`` to False. The observer learns of any exception that ends the pass, such as an
        error, a KeyboardInterrupt or a SystemExit, before the caller does.
        """
        self.last_run_stats = dict.fromkeys(_RUN_STATS, 0)
        self.last_run_summaries = []
        self.last_run_discovery_complete = False
        try:
            self.observer.pass_started()
            results = self._run_pass(ids=ids, since=since, until=until, nodelist=nodelist)
        except BaseException as error:  # whatever ends the pass, the observer reports it, and the caller then gets it
            self.observer.pass_finished(
                self.last_run_stats, discovery_complete=self.last_run_discovery_complete, error=error
            )
            raise
        self.observer.pass_finished(self.last_run_stats, discovery_complete=self.last_run_discovery_complete)
        return results

    def _run_pass(
        self,
        *,
        ids: list[str] | None,
        since: datetime | None,
        until: datetime | None,
        nodelist: list[str] | None,
    ) -> list[dict]:
        contexts = []
        for eca in self.execution_context_adapters:
            if ids is not None:
                contexts.extend(eca.discover_by_ids(ids))
            elif since is None and until is None and nodelist is None:
                contexts.extend(eca.discover())
            else:
                contexts.extend(eca.discover_by_time_range(since, until, nodelist))

        collectors = [*self.log_connectors, *self.metrics_connectors]
        results: list[dict] = []

        # Each context is processed in a single try/except so any failure —
        # including in attributor creation or info building — keeps the batch
        # moving.
        self.last_run_stats["attempted"] = len(contexts)
        self.last_run_discovery_complete = not any(eca.discovery_incomplete for eca in self.execution_context_adapters)
        try:
            for batch in self.context_batches(contexts):
                if self.collection_mode == "batch":
                    self.observer.entered(Stage.COLLECT)
                precollected = self.collect_batch(batch, collectors)
                for ctx in batch:
                    self.last_run_stats["started"] += 1
                    self.observer.entered(Stage.COLLECT)
                    try:
                        processed = self._process_one(ctx, collectors, precollected)
                    except AttributorConflictError as e:
                        summary = {
                            **_summarize_context(ctx),
                            "status": "conflicted",
                            "attributor_id": e.attributor_id,
                        }
                        self.last_run_stats["conflicted"] += 1
                        self.last_run_summaries.append(summary)
                        logger.warning(f"attribution conflict for ctx {summary['context_id']}: {e}")
                        continue
                    except Exception as e:
                        logger.warning(f"processing failed for ctx {ctx.get('id', '?')}: {_without_response_body(e)}")
                        self.last_run_stats["failed"] += 1
                        continue
                    if processed is None:
                        self.last_run_stats["failed"] += 1
                        continue
                    result, output_succeeded = processed
                    results.append(result)
                    self.last_run_summaries.append(_summarize_result(ctx, result))
                    self.last_run_stats["attributed"] += 1
                    if output_succeeded:
                        self.last_run_stats["succeeded"] += 1
        finally:
            self._close_outputs()

        return results

    def context_batches(self, contexts: list[dict]) -> list[list[dict]]:
        """Split discovered contexts into collection batches.

        Context mode keeps discovery order in one batch. Batch mode orders by
        end time and bounds each batch by `batch_window_hours` (0 disables the
        time bound) and `batch_max_contexts`.
        """
        if not contexts:
            return []
        if self.collection_mode != "batch":
            return [list(contexts)]
        window = timedelta(hours=self.batch_window_hours) if self.batch_window_hours > 0 else None
        batches = time_bounded_batches(contexts, window=window, max_contexts=self.batch_max_contexts)
        logger.info(f"collection: {len(contexts)} contexts in {len(batches)} batch(es)")
        return batches

    def collect_batch(
        self, contexts: list[dict], collectors: list
    ) -> dict[int, Mapping[str, list[dict] | Exception] | Exception]:
        """Run `collect_batch` once per batch-capable collector.

        Returns per-collector results keyed by the collector's position in
        `collectors`: a mapping of context id to observations (or to the
        exception that failed that context alone), or the exception the
        collector raised. Collectors without `collect_batch`, and every
        collector in context mode, are absent and run per context instead.
        """
        precollected: dict[int, Mapping[str, list[dict]] | Exception] = {}
        if self.collection_mode != "batch" or not contexts:
            return precollected
        for index, collector in enumerate(collectors):
            if not supports_batch_collection(collector):
                continue
            source = getattr(collector, "source", "?")
            try:
                result = collector.collect_batch(list(contexts))
            except Exception as e:
                logger.warning(f"batch collector {source} failed for {len(contexts)} contexts: {e}")
                precollected[index] = e
                continue
            # A collector reports a per-context failure by mapping the id to an exception.
            precollected[index] = {
                str(ctx_id): observations if isinstance(observations, Exception) else list(observations)
                for ctx_id, observations in result.items()
            }
        return precollected

    def _process_one(
        self,
        ctx: dict,
        collectors: list,
        precollected: Mapping[int, Mapping[str, list[dict] | Exception] | Exception] | None = None,
    ) -> tuple[dict, bool] | None:
        # Scheduler accounting can record an end before the start. Telemetry
        # cannot be attributed to that window, and swapping or clamping the
        # bounds would invent one, so skip the context before any collection.
        if ctx["end_time"] < ctx["start_time"]:
            logger.error(
                f"skipping ctx {ctx.get('id', '?')}: end_time {ctx['end_time'].isoformat()} "
                f"is before start_time {ctx['start_time'].isoformat()}"
            )
            return None
        # Collect before opening a session so collection/dump failures cannot
        # strand a newly created handle. A duplicate may still do this work.
        connector_reports: list[ConnectorReport] = []
        batches: list[tuple[ConnectorReport, list[dict]]] = []
        for index, collector in enumerate(collectors):
            batch_result = precollected.get(index) if precollected else None
            if batch_result is not None:
                collected = (
                    batch_result if isinstance(batch_result, Exception) else batch_result.get(str(ctx["id"]), [])
                )
                if isinstance(collected, PartialCollectionError):
                    observations = collected.observations
                    connector_reports.append(_connector_report(collector, "partial", str(collected), len(observations)))
                elif isinstance(collected, Exception):
                    observations = []
                    connector_reports.append(_connector_report(collector, "error", str(collected), 0))
                else:
                    observations = list(collected)
                    connector_reports.append(_connector_report(collector, "ok", "", len(observations)))
                batches.append((connector_reports[-1], observations))
                continue
            status, reason = "ok", ""
            try:
                collected = collector.collect(ctx)
            except PartialCollectionError as error:
                collected = error.observations
                status, reason = "partial", str(error)
                logger.warning(f"collector {getattr(collector, 'source', '?')} incomplete for ctx {ctx['id']}: {error}")
            except Exception as e:
                logger.warning(f"collector {getattr(collector, 'source', '?')} failed for ctx {ctx['id']}: {e}")
                connector_reports.append(_connector_report(collector, "error", str(e), 0))
                batches.append((connector_reports[-1], []))
                continue
            connector_reports.append(_connector_report(collector, status, reason, len(collected)))
            batches.append((connector_reports[-1], collected))
        observations = [obs for _, collected in batches for obs in collected]

        if self.dump_observations_dir is not None:
            self._dump_observations(ctx, observations)

        info = self._build_attributor_info(ctx)
        self.observer.entered(Stage.ATTRIBUTE)
        # Only a successful create gives this run a session to ingest into and
        # clean up. A duplicate belongs to another caller and must be preserved.
        attributor_id = self.attribution.create_attributor(info)

        ingestion_reports = [self._ingest_batch(ctx, attributor_id, report, collected) for report, collected in batches]

        # Get the verdict, then ALWAYS clean up via a finally so we don't
        # leave attributors behind on the service even when get_attribution
        # raises. (Real-world trigger: attribution_lib's checkpoint path
        # raises 500 when the cached payload contains a naive datetime.)
        result: dict | None = None
        try:
            result = self.attribution.get_attribution(attributor_id)
        except Exception as e:
            logger.warning(f"get_attribution failed for ctx {ctx['id']}: {_without_response_body(e)}")
        finally:
            try:
                self.attribution.delete_attributor(attributor_id)
            except Exception as e:
                logger.warning(f"delete_attributor failed for {attributor_id}: {_without_response_body(e)}")

        if result is None:
            return None

        result = enrich_attribution_result(result, connector_reports, ingestion_reports)
        self.observer.entered(Stage.OUTPUT)

        # Per-sink try/except: a broken sqlite write must not skip the
        # other sinks for the same ctx.
        output_succeeded = False
        output_ctx = _context_with_workload_gpu_defaults(ctx, self.gpus_per_node)
        for sink in self.outputs:
            try:
                sink.write(output_ctx, result)
            except Exception as e:
                logger.warning(f"{type(sink).__name__}.write failed for ctx {ctx['id']}: {e}")
                continue
            output_succeeded = True
        return result, output_succeeded

    def _ingest_batch(
        self, ctx: dict, attributor_id: str, report: ConnectorReport, collected: list[dict]
    ) -> IngestionReport:
        """Send one connector's observations to the session and count each outcome in its ingestion report."""
        failed = rejected = duplicates = invalid = empty = accepted = 0
        dropped: dict[str, int] = {}
        first_reason = ""
        for obs in collected:
            try:
                service_obs = ObservationV2.model_validate(obs)
            except ValidationError as e:
                reason = _invalid_observation_reason(e)
                logger.warning(f"ingest_observation failed for ctx {ctx['id']} source={report['source']}: {reason}")
                if failed == 0:
                    first_reason = reason
                invalid += 1
                failed += 1
                continue
            try:
                response = self.attribution.ingest_observation(attributor_id, service_obs)
            except ObservationConflictError:
                # The identical observation already reached the service, so this one is delivered, not failed.
                duplicates += 1
                continue
            except Exception as e:
                logger.warning(f"ingest_observation failed for ctx {ctx['id']} source={_observation_source(obs)}: {e}")
                if failed == 0:
                    first_reason = str(e) or type(e).__name__
                if isinstance(e, ObservationRejectedError):
                    rejected += 1
                failed += 1
                continue
            ingest = response.ingest
            accepted += ingest.accepted
            for drop_reason, count in ingest.dropped.items():
                dropped[drop_reason] = dropped.get(drop_reason, 0) + count
            if ingest.accepted == 0:
                empty += 1
        return _ingestion_report(
            report,
            attempted=len(collected),
            failed=failed,
            rejected=rejected,
            duplicates=duplicates,
            invalid=invalid,
            empty=empty,
            accepted=accepted,
            dropped=dropped,
            reason=first_reason,
        )

    def _close_outputs(self) -> None:
        for sink in self.outputs:
            try:
                sink.close()
            except Exception as e:
                logger.warning(f"{type(sink).__name__}.close failed: {e}")

    def _dump_observations(self, ctx: dict, observations: list[dict]) -> None:
        """Write each observation body to disk as `<ctx_id>.<source>.json` for review."""
        self.dump_observations_dir.mkdir(parents=True, exist_ok=True)
        for obs in observations:
            source_value = _observation_source(obs)
            obs_context = obs.get("context")
            time_interval = obs_context.get("time_interval") if isinstance(obs_context, dict) else None
            if not isinstance(time_interval, dict):
                time_interval = {}
            path = self.dump_observations_dir / f"{ctx['id']}.{source_value}.json"
            # Bundled connector bodies are JSON-encoded (`entry_timeseries`); a
            # third-party connector may still send plain text. Preserve a
            # non-JSON body under `body_raw` so the dump round-trips for any
            # source without crashing the per-context loop.
            raw_body = obs["body"]
            body_field: dict[str, object]
            try:
                body_field = {"body": json.loads(raw_body)}
            except (TypeError, ValueError):
                body_field = {"body_raw": raw_body if isinstance(raw_body, str) else str(raw_body)}
            payload = {
                "context": {
                    "source": source_value,
                    "time_interval": {
                        "start": _isoformat_or_none(time_interval.get("start")),
                        "end": _isoformat_or_none(time_interval.get("end")),
                    },
                },
                **body_field,
            }
            path.write_text(json.dumps(payload, indent=2))

    def _build_attributor_info(self, ctx: dict) -> AttributorInfoV2:
        # Service-side AttributorWorkloadInfo.job_start_time is AwareDatetime;
        # a naive datetime here would 422 the request, so fail fast at the BP
        # boundary rather than turning a programming error into an HTTP error.
        for field in ("start_time", "end_time"):
            value = ctx.get(field)
            if isinstance(value, datetime) and value.tzinfo is None:
                raise ValueError(
                    f"ctx[{field!r}] must be tz-aware (got naive datetime); "
                    f"the service requires AwareDatetime for job_{field}"
                )
        # Service-side verify_node() lowercases the input but compares against
        # workload.nodes verbatim, so any node we submit must already be
        # lowercase or every syslog entry gets dropped as "unknown node".
        nodes = [n.lower() for n in (ctx.get("nodes") or [])]
        # Blueprint config calls this GPUs per node. In the supported training
        # model, that is the same as ranks per node because each rank maps to
        # one GPU. Attribution-service v2 transports this as explicit
        # node-to-ranks entries.
        ranks_per_node = 4 if self.gpus_per_node is None else self.gpus_per_node
        if ranks_per_node <= 0:
            raise ValueError(f"gpus_per_node must be positive, got {ranks_per_node}")
        node_to_ranks = {
            node: list(range(index * ranks_per_node, (index + 1) * ranks_per_node)) for index, node in enumerate(nodes)
        }
        # srun_cmd is intentionally omitted so the service's default ("dummy")
        # applies. Sending "" makes JobInfo.srun_cmd None and trips the
        # "no symptoms, no srun" fallback even when symptoms exist.
        workload: dict = {
            "id": ctx["id"],
            "type": ctx.get("workload_type", ""),
            "status": ctx.get("state", "UNKNOWN"),
            "framework": ctx.get("workload_framework", ""),
            "name": ctx.get("name", ""),
            "username": ctx.get("user_name", ""),
            # A Slurm step's job window is its allocation; the interest window
            # stays the step's own interval.
            "job_start_time": ctx.get("job_start_time", ctx["start_time"]).isoformat(),
            "timezone": _service_timezone_name(ctx["start_time"], ctx["end_time"], ctx.get("timezone")),
            "job_end_time": ctx.get("job_end_time", ctx["end_time"]).isoformat(),
            "interest_start_time": ctx["start_time"].isoformat(),
            "interest_end_time": ctx["end_time"].isoformat(),
            "nodes": node_to_ranks,
        }
        # ExecutionContext.scheduler is also used for connector provenance
        # (for example, "static"). Fall back to the legacy wire type only when
        # it is itself a supported scheduler identity, preserving explicit
        # Slurm behavior for static contexts and contexts without this field.
        scheduler = ctx.get("scheduler")
        if scheduler is None or scheduler == "static":
            scheduler = ctx.get("workload_type")
        if scheduler in _SUPPORTED_WORKLOAD_SCHEDULERS:
            workload["scheduler"] = scheduler
        if "failed_node" in ctx:
            workload["failed_node"] = ctx["failed_node"].lower()
        if "cancelled_by" in ctx:
            workload["cancelled_by"] = ctx["cancelled_by"]
        if "time_limit" in ctx:
            workload["time_limit"] = ctx["time_limit"]
        address_nodes = {address: node for address, node in (ctx.get("address_nodes") or {}).items() if node}
        if address_nodes:
            workload["address_nodes"] = address_nodes

        return AttributorInfoV2.model_validate(
            {
                "workload": workload,
                "metadata": {
                    # The wire format requires `cluster`; the blueprint doesn't
                    # track it as a concept (per the data-model design), so we
                    # send an empty string just to satisfy the schema. Any
                    # cluster-aware analytics live downstream of attribution.
                    "cluster": "",
                    "agent": "attribution-blueprint",
                    "tenant": "",
                    "ruleset": "",
                },
                # `parameters` is intentionally omitted. The service defaults it,
                # and its AttributionParameters model forbids unknown fields, so
                # the legacy straggler-parameter keys would 422 every request.
            }
        )


def _isoformat_or_none(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _observation_source(obs: dict) -> str:
    """Return the observation's source value, or "unknown" when its context lacks one."""
    obs_context = obs.get("context")
    source = obs_context.get("source") if isinstance(obs_context, dict) else None
    if source is None:
        return "unknown"
    return str(source.value if hasattr(source, "value") else source)


def _invalid_observation_reason(error: ValidationError) -> str:
    """Name each failed field and its error type, never the input values that the validation message echoes."""
    failures = ", ".join(f"{'.'.join(map(str, item['loc']))} ({item['type']})" for item in error.errors())
    return f"observation failed validation and was not sent: {failures}"


def _without_response_body(error: Exception) -> str:
    """Describe an error, naming a Service client error by class, status and reason: its text adds the response body."""
    if isinstance(error, ApiException):
        return f"{type(error).__name__} HTTP {error.status} {error.reason}"
    return str(error)


def _context_with_workload_gpu_defaults(ctx: dict, gpus_per_node: int | None) -> dict:
    """Add workload GPU metadata to the output context when available.

    Args:
        ctx: Execution context discovered by a scheduler adapter.
        gpus_per_node: Effective workload GPUs-per-node value from config.

    Returns:
        A shallow context copy for output sinks. Existing scheduler-provided
        values are preserved.
    """
    output_ctx = dict(ctx)
    if gpus_per_node is None:
        return output_ctx
    if "gpus_per_node" not in output_ctx:
        output_ctx["gpus_per_node"] = gpus_per_node
    if "gpu_count" not in output_ctx:
        nodes = output_ctx.get("nodes")
        node_count = len(nodes) if isinstance(nodes, list) else 0
        billed_nodes = node_count if node_count > 0 else 1
        output_ctx["gpu_count"] = billed_nodes * gpus_per_node
    return output_ctx


def _connector_report(
    collector: object,
    status: str,
    reason: str,
    observation_count: int,
) -> ConnectorReport:
    source = getattr(collector, "source", "")
    if hasattr(source, "value"):
        source = source.value
    return {
        "connector": type(collector).__name__,
        "source": str(source),
        "status": status,
        "reason": reason,
        "observation_count": observation_count,
    }


def _ingestion_report(
    report: ConnectorReport,
    *,
    attempted: int,
    failed: int,
    rejected: int,
    duplicates: int,
    invalid: int,
    empty: int,
    accepted: int,
    dropped: dict[str, int],
    reason: str,
) -> IngestionReport:
    if failed == 0 and empty == 0 and accepted > 0:
        status = "ok"
    elif accepted > 0:
        status = "partial"
    elif failed > 0:
        # A failed POST outranks empty deliveries: that evidence never reached the service at all.
        status = "error"
    else:
        status = "empty"

    # An empty report has no failures, so any attempted observation was sent and the service answered it.
    if status == "empty" and attempted > 0:
        reason = "service accepted 0 entries"

    return {
        "connector": report["connector"],
        "source": report["source"],
        "status": status,
        "attempted": attempted,
        "failed": failed,
        "rejected": rejected,
        "duplicates": duplicates,
        "invalid": invalid,
        "empty": empty,
        "accepted": accepted,
        "dropped": dropped,
        "reason": reason[:_MAX_REASON_CHARS],
    }


def _summarize_context(ctx: dict) -> dict[str, str]:
    """Identify a context consistently in verdict and conflict summaries."""
    context_id = ctx.get("id")
    job_id = ctx.get("job_id")
    if job_id is None:
        job_id = context_id
    attempt_id = ctx.get("attempt_id")
    summary = {
        "context_id": str(context_id if context_id is not None else "?"),
        "job_id": str(job_id if job_id is not None else "?"),
        "attempt_id": str(attempt_id if attempt_id is not None else ""),
    }
    history_complete = ctx.get("history_complete")
    if isinstance(history_complete, bool):
        summary["history_complete"] = str(history_complete).lower()
    return summary


def _summarize_result(ctx: dict, result: dict) -> dict[str, str]:
    """Return the stable fields the CLI prints after a run completes."""
    verdict = result.get("verdict")
    if not isinstance(verdict, dict):
        verdict = {}
    root = verdict.get("root_symptom")
    root_symptom = root.get("symptom", "") if isinstance(root, dict) else ""
    symptoms = result.get("symptoms")
    symptom_names = ", ".join(sorted(str(name) for name in symptoms)) if isinstance(symptoms, dict) else ""
    taxonomy = taxonomy_for_service_value(service_outcome(result))
    return {
        **_summarize_context(ctx),
        "status": "attributed",
        "terminal_state": taxonomy.terminal_state,
        "sub_domain": taxonomy.sub_domain,
        "root_symptom": root_symptom if root_symptom != "" else "none",
        "symptoms": symptom_names if symptom_names != "" else "none",
        "evidence_status": result["evidence_status"],
    }
