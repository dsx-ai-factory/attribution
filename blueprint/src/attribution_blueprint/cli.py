# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import argparse
import os
import signal
import sys
import uuid
from collections import Counter
from datetime import datetime
from pathlib import Path

from loguru import logger

from attribution_blueprint import mca_registry, telemetry
from attribution_blueprint.exceptions import MCAError
from attribution_blueprint.mca import (
    ENV_PREFIX,
    Config,
    build_config,
    deep_merge,
    format_mca_help,
    is_help_request,
    load_toml,
    parse_env,
    settings_from_cli,
)
from attribution_blueprint.operational_metrics import PassMetrics, PassObservers, config_fingerprint, start_pass_metrics
from attribution_blueprint.orchestrator import AttributionOrchestrator
from attribution_blueprint.readback import ReadBack, read_records
from attribution_blueprint.reporting import (
    PassScope,
    RecordLogs,
    ReportingSettings,
    identity_sources,
    log_identity,
    report_skipped,
    start_pass,
)
from attribution_blueprint.service_probe import probe_service
from attribution_blueprint.tracing import start_pass_tracing

# The four keys that mark an ECA component as one of the "runtime-selectable"
# kind (Slurm, Kueue, ...): a component is runtime-selectable if its schema
# declares all four. Static-style adapters declare none of them. The CLI uses
# this introspection instead of hard-coding component names so adding a third
# scheduler is a single register_component call, not a cli.py edit.
_ECA_RUNTIME_KEYS = ("ids", "start_time", "end_time", "nodelist")


def _runtime_eca_components() -> list[str]:
    """Names of all registered eca components with the ids/time-range surface."""
    return [comp.name for comp in mca_registry.components("eca") if all(k in comp.schema for k in _ECA_RUNTIME_KEYS)]


def _all_eca_component_names() -> list[str]:
    return [comp.name for comp in mca_registry.components("eca")]


DEFAULT_CONFIG_PATH = Path("./attribution-blueprint.toml")


def _configure_logging() -> None:
    """Reset the CLI stderr sink, honoring the current ATTRIBUTION_LOG_LEVEL."""
    logger.remove()
    logger.add(sys.stderr, level=os.environ.get("ATTRIBUTION_LOG_LEVEL", "INFO"))


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="nvidia-attribution-blueprint",
        description=(
            "Run attribution against any registered execution-context source. "
            "Configuration follows the MCA convention shared across CLI, env vars, and TOML:\n"
            f"  CLI:  --connector <framework> [<component>] <key> <value>\n"
            f"  Env:  {ENV_PREFIX}<FRAMEWORK>_[<COMPONENT>_]<KEY>=<value>\n"
            "  TOML: [framework.component]\\n key = value\n"
            "Selection: --connector eca slurm    (sets eca.component=slurm)\n"
            'Param:     --connector eca slurm ids "1,5,7"   (sets eca.slurm.ids)'
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--connector",
        nargs="+",
        action="append",
        metavar="TOKEN",
        help=(
            "MCA-style assignment. Repeatable. The final token is the value; "
            "earlier tokens form the path. Aliases (eca/execution_context, log/logs) "
            "are accepted. End any path with `help` to list valid keys/components "
            "at that level (e.g. `--connector eca slurm help`)."
        ),
    )
    parser.add_argument(
        "--config",
        action="append",
        help=(
            "Path to TOML config. Repeatable. Defaults to ./attribution-blueprint.toml "
            "if no --config or --configs is provided and that file is present."
        ),
    )
    parser.add_argument(
        "--configs",
        action="append",
        metavar="DIR",
        help="Directory of TOML configs to run. Repeatable. Runs all top-level *.toml files in sorted order.",
    )
    parser.add_argument(
        "--dump-observations",
        metavar="DIR",
        help="Write each observation body to DIR/<ctx-id>.<source>.json before submitting.",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Exit 1 when any verdict was issued with evidence_status other than complete.",
    )
    parser.add_argument(
        "--read-back",
        metavar="RECORDS",
        help=(
            "Instead of attributing, look up each result that the operational records in RECORDS say an output "
            "acknowledged, report a verified or failed read-back record for each result it can look up, and exit 1 "
            "if any is not verified or cannot be looked up."
        ),
    )
    return parser


def _resolve_config_paths(
    config_args: list[str] | None,
    configs_args: list[str] | None,
    parser: argparse.ArgumentParser,
) -> list[Path | None]:
    """Return every config path requested by the CLI.

    Explicit `--config` files and top-level `--configs` directory entries are
    validated before any run starts. With no config flags, the default config is
    used when present; otherwise `[None]` signals running without a TOML file.
    """
    paths = []
    for arg in config_args or []:
        config_path = Path(arg)
        if not config_path.exists():
            parser.error(f"--config file does not exist: {config_path}")
        if not config_path.is_file():
            parser.error(f"--config path is not a file: {config_path}")
        paths.append(config_path)
    for dir_arg in configs_args or []:
        config_dir = Path(dir_arg)
        if not config_dir.exists():
            parser.error(f"--configs directory does not exist: {config_dir}")
        if not config_dir.is_dir():
            parser.error(f"--configs path is not a directory: {config_dir}")
        toml_paths = sorted(path for path in config_dir.iterdir() if path.is_file() and path.suffix == ".toml")
        if not toml_paths:
            parser.error(f"--configs directory contains no top-level .toml files: {config_dir}")
        paths.extend(toml_paths)
    if paths:
        return paths
    return [DEFAULT_CONFIG_PATH] if DEFAULT_CONFIG_PATH.exists() else [None]


def _validate_eca_runtime(merged: dict, cli_dict: dict, parser: argparse.ArgumentParser) -> None:
    """Enforce cross-field rules on eca runtime params (ids/time-range/nodelist).

    Components are partitioned by introspection of their registered schema:
    a component with the four runtime keys (`ids`, `start_time`, `end_time`,
    `nodelist`) follows the time-range cross-field rules; anything else
    (e.g. the `static` ECA, which has its own required-field validation in
    mca.py) errors on any CLI runtime params under it.

    Rules are checked against the merged dict (so TOML defaults satisfy
    requirements), but "wrong section" checks look at the CLI dict only so a
    TOML config documenting multiple ECA blocks doesn't error."""
    eca = merged.get("eca") or {}
    component = eca.get("component", "slurm")
    cli_eca = cli_dict.get("eca") or {}

    runtime_components = set(_runtime_eca_components())

    def _cli_runtime(name: str) -> dict:
        return {k: v for k, v in (cli_eca.get(name) or {}).items() if k in _ECA_RUNTIME_KEYS}

    # Reject CLI params addressed at any non-selected component.
    for other in _all_eca_component_names():
        if other == component:
            continue
        if other in runtime_components:
            if _cli_runtime(other):
                parser.error(f"eca.{other}.* runtime params are {other}-only; selected eca component is {component!r}")
        else:
            if cli_eca.get(other):
                parser.error(f"eca.{other}.* requires eca={other}")

    if component in runtime_components:
        section = eca.get(component) or {}
        ids = section.get("ids")
        start_time = section.get("start_time")
        end_time = section.get("end_time")
        nodelist = section.get("nodelist")
        if ids is not None and start_time is not None:
            parser.error(f"eca.{component}.ids and eca.{component}.start_time are mutually exclusive")
        if start_time is not None and end_time is None:
            parser.error(f"eca.{component}.start_time requires eca.{component}.end_time")
        if end_time is not None and start_time is None:
            parser.error(f"eca.{component}.end_time requires eca.{component}.start_time")
        if nodelist is not None and (start_time is None or end_time is None):
            parser.error(f"eca.{component}.nodelist is only valid with time-range mode (start_time/end_time)")
    # No ids and no start_time is allowed: the orchestrator routes to
    # eca.discover() (which returns [] by default for runtime-selectable
    # components) and the pipeline runs to completion with zero verdicts.
    # This is the documented loopback-demo path.


def _parse_ids(value) -> list[str]:
    if isinstance(value, list):
        return [str(v) for v in value]
    return [piece.strip() for piece in str(value).split(",") if piece.strip()]


def _parse_dt(value) -> datetime:
    if isinstance(value, datetime):
        dt = value
    else:
        dt = datetime.fromisoformat(str(value))
    # ISO inputs without an explicit offset are interpreted as UTC. Naive
    # datetimes can't flow to the service (AwareDatetime contract) and would
    # silently mis-anchor sacct queries when the BP host's local tz differs
    # from slurmctld's — making UTC the explicit, documented default.
    if dt.tzinfo is None:
        from datetime import timezone

        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _load_config(
    toml_path: Path | None, env_dict: dict, cli_dict: dict, parser: argparse.ArgumentParser
) -> tuple[dict, Config]:
    """Merge one configuration's TOML, environment and CLI settings, and build it; a bad setting exits 2."""
    try:
        toml_dict = load_toml(toml_path) if toml_path else {}
    except MCAError as e:
        parser.error(str(e))

    merged = deep_merge(toml_dict, env_dict, cli_dict)

    _validate_eca_runtime(merged, cli_dict, parser)

    try:
        return merged, build_config(merged)
    except MCAError as e:
        parser.error(str(e))


def _read_back(
    records_path: str,
    config_paths: list[Path | None],
    env_dict: dict,
    cli_dict: dict,
    parser: argparse.ArgumentParser,
    logs: RecordLogs,
) -> int:
    """Verify acknowledged deliveries of each configuration's outputs; 1 when any is not verified."""
    try:
        records = list(read_records(records_path))
    except OSError as e:
        parser.error(f"cannot read records: {e.strerror or e}")
    results: Counter[str] = Counter()
    for toml_path in config_paths:
        _merged, config = _load_config(toml_path, env_dict, cli_dict, parser)
        if config.reporting is None:
            parser.error(f"--read-back needs [reporting] installation_id in {toml_path or 'the configuration'}")
        outputs = dict(zip(config.output_names, config.outputs, strict=False))
        log = logs.get(config.reporting.log_file)
        # The name labels the records of this configuration's passes, as PassScope sets it for a pass.
        results += ReadBack(config.reporting, outputs, log, toml_path.stem if toml_path else None).run(records)
    logger.info(f"read-back: {dict(results) or 'no acknowledged results to check'}")
    return 1 if set(results) - {"verified"} else 0


def _run_config(
    *,
    toml_path: Path | None,
    env_dict: dict,
    cli_dict: dict,
    dump_observations: str | None,
    parser: argparse.ArgumentParser,
    aggregate_runs: list[tuple[dict[str, int], list[dict[str, str]]]] | None = None,
    logs: RecordLogs | None = None,
    producer_id: str | None = None,
) -> int:
    """Run attribution once for a resolved config path.

    `toml_path=None` is the no-config-file sentinel used by the default
    loopback/demo path when no TOML config is present.

    Args:
        toml_path: Config path to run, or None for the no-config default.
        env_dict: Settings parsed from environment variables.
        cli_dict: Settings parsed from CLI connector overrides.
        dump_observations: Optional directory for observation debug dumps.
        parser: Parser used to report configuration errors.
        aggregate_runs: Optional collector of per-config stats and summaries.
        logs: Where operational records go when `[reporting]` is set.
        producer_id: ID of this invocation, carried by its operational records.

    Returns:
        Process-style return code for this config run.
    """
    merged, config = _load_config(toml_path, env_dict, cli_dict, parser)

    eca_spec = merged.get("eca") or {}
    component = eca_spec.get("component", "slurm")

    if component in _runtime_eca_components():
        section = eca_spec.get(component) or {}
        effective_ids = _parse_ids(section["ids"]) if section.get("ids") is not None else None
        since = _parse_dt(section["start_time"]) if section.get("start_time") is not None else None
        until = _parse_dt(section["end_time"]) if section.get("end_time") is not None else None
        # Always wrap the raw value as a single-element list. Each adapter's
        # discover_by_time_range parses its own input syntax (slurm expands
        # bracket expressions; kueue CSV-splits plain k8s node names), so the
        # CLI no longer has to know per-component nodelist semantics.
        nodelist = [section["nodelist"]] if section.get("nodelist") is not None else None
    else:
        effective_ids: list[str] | None = None
        since: datetime | None = None
        until: datetime | None = None
        nodelist: list[str] | None = None

    scope = PassScope(
        config=toml_path.stem if toml_path else None,
        since=since,
        until=until,
        ids=effective_ids,
        nodelist=nodelist,
        # A runtime-selectable ECA given neither job IDs nor a window discovers nothing: the smoke-test path.
        not_configured=component in _runtime_eca_components() and effective_ids is None and since is None,
    )
    log_identity(config.reporting, scope, identity_sources(merged, env_dict, cli_dict))
    outputs = list(zip(config.outputs, config.output_names, strict=False))
    fingerprint = config_fingerprint(merged)
    tracing = start_pass_tracing(scope, config.reporting)
    records = start_pass(config.reporting, logs or RecordLogs(), scope, outputs, producer_id, fingerprint)
    reporter = PassObservers(
        (
            records,
            start_pass_metrics(scope, config.reporting, outputs, fingerprint),
            *(() if tracing is None else (tracing,)),
        )
    )
    pipeline = AttributionOrchestrator(
        config.execution_context_adapters,
        config.log_connectors,
        config.metrics_connectors,
        config.attribution,
        config.outputs,
        dump_observations_dir=Path(dump_observations) if dump_observations else None,
        gpus_per_node=config.gpus_per_node,
        reporter=reporter,
    )

    service_url = getattr(config.attribution, "service_url", None)
    try:
        # Inside the guard, so an interrupt while the probe waits still ends the pass with a record.
        if config.reporting is not None and isinstance(service_url, str) and not scope.not_configured:
            records.service_probed(probe_service(service_url))
        pipeline.analyze(ids=effective_ids, since=since, until=until, nodelist=nodelist)
    except KeyboardInterrupt as e:
        reporter.finish_raised(e)
        raise
    except FileNotFoundError as e:
        reporter.finish_raised(e)
        missing = e.filename if e.filename is not None else str(e)
        print(f"error: file not found: {missing}", file=sys.stderr)
        return 1
    except Exception as e:
        reporter.finish_raised(e)
        logger.exception(f"attribution run failed: {e}")
        return 1
    # Per-context failures are contained in the orchestrator; check the
    # counters it exposes so total failure (every ctx errored, or sqlite
    # couldn't persist any verdict) surfaces as exit code 1 instead of 0.
    stats = pipeline.last_run_stats
    attempted = stats.get("attempted", 0)
    succeeded = stats.get("succeeded", 0)
    summaries = pipeline.last_run_summaries if isinstance(pipeline.last_run_summaries, list) else []
    if aggregate_runs is not None:
        aggregate_runs.append((stats, summaries))
    _write_run_summary(stats, summaries)
    # Kafka can return committed contexts despite a later commit/close failure.
    # Process those contexts, then surface the incomplete discovery.
    if any(getattr(adapter, "discovery_incomplete", False) is True for adapter in config.execution_context_adapters):
        reporter.finish_incomplete_discovery()
        logger.error("attribution run incomplete: execution-context discovery did not complete cleanly")
        return 1
    reporter.finish()
    if attempted > 0 and succeeded == 0:
        logger.error(f"attribution run failed: 0/{attempted} contexts succeeded")
        return 1
    return 0


def _report_skipped(
    toml_paths: list[Path | None], env_dict: dict, cli_dict: dict, logs: RecordLogs, producer_id: str
) -> None:
    """Report each configuration that will not run because an earlier one failed.

    Records are written when the configuration sets `[reporting]`; the skipped-pass metric is always recorded.
    """
    for toml_path in toml_paths:
        try:
            merged = deep_merge(load_toml(toml_path) if toml_path else {}, env_dict, cli_dict)
            settings = ReportingSettings.from_section(merged.get("reporting"))
        except (MCAError, ValueError, OSError) as e:
            logger.warning(f"cannot report skipped config {toml_path}: {e}")
            continue
        scope = PassScope(config=toml_path.stem if toml_path else None)
        report_skipped(settings, logs, scope, producer_id)
        PassMetrics(scope, settings).skipped()
        tracing = start_pass_tracing(scope, settings)
        if tracing is not None:
            tracing.skipped()


def _write_aggregate_run_summary(run_results: list[tuple[dict[str, int], list[dict[str, str]]]]) -> None:
    """Log final completion totals for a multi-config run.

    Args:
        run_results: Per-config stats and summaries captured from `_run_config`.
    """

    attempted = 0
    succeeded = 0
    conflicted = 0
    for stats, _summaries in run_results:
        attempted += stats.get("attempted", 0)
        succeeded += stats.get("succeeded", 0)
        conflicted += stats.get("conflicted", 0)
    _write_run_summary({"attempted": attempted, "succeeded": succeeded, "conflicted": conflicted}, [])


def _write_run_summary(stats: dict[str, int], summaries: list[dict[str, str]]) -> None:
    """Log a concise per-run completion summary after an attribution attempt."""
    attempted = stats.get("attempted", 0)
    succeeded = stats.get("succeeded", 0)
    conflicted = stats.get("conflicted", 0)
    if attempted == 0:
        logger.info("Attribution complete: 0 execution contexts discovered.")
        return
    conflict_summary = f" {conflicted} execution contexts conflicted." if conflicted else ""
    logger.info(f"Attribution complete: {succeeded}/{attempted} execution contexts succeeded.{conflict_summary}")
    for summary in summaries:
        attempt = summary.get("attempt_id")
        if attempt is None or attempt == "":
            attempt = "n/a"
        if summary.get("status") == "conflicted":
            logger.info(
                f"- {summary.get('job_id', '?')} attempt={attempt} "
                f"context={summary.get('context_id', '?')} status=conflicted "
                f"attributor_id={summary.get('attributor_id', '?')}"
            )
            continue
        logger.info(
            f"- {summary.get('job_id', '?')} attempt={attempt} "
            f"terminal_state={summary.get('terminal_state', 'unknown')} "
            f"sub_domain={summary.get('sub_domain', 'unclassified')} "
            f"root_symptom={summary.get('root_symptom', 'none')} "
            f"symptoms={summary.get('symptoms', 'none')} "
            f"evidence={summary.get('evidence_status', 'unknown')}"
        )
    verdicts = [summary for summary in summaries if summary.get("status") == "attributed"]
    incomplete = sum(1 for summary in verdicts if summary.get("evidence_status") != "complete")
    if incomplete > 0:
        logger.warning(
            f"{incomplete} of {len(verdicts)} verdicts were issued with incomplete evidence; "
            "see connector_reports and ingestion_reports in the saved result."
        )
    incomplete_history = sum(1 for summary in verdicts if summary.get("history_complete") == "false")
    if incomplete_history > 0:
        logger.warning(f"{incomplete_history} of {len(verdicts)} verdicts may have incomplete scheduler history.")


class Terminated(KeyboardInterrupt):
    """SIGTERM, raised where the pass is, so the pass ends as interrupted and its records and metrics are kept."""


def _terminate(signum: int, frame: object) -> None:
    raise Terminated


def main(argv: list[str] | None = None) -> int:
    _configure_logging()
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        telemetry.check_export_settings(os.environ)
        export = telemetry.enable_metrics_from_env(os.environ)
    except (ValueError, RuntimeError) as e:
        parser.error(str(e))
    try:
        traces = telemetry.enable_traces_from_env(os.environ)
    except (ValueError, RuntimeError) as e:  # settings are checked above; this covers a failure to start
        export.shutdown()
        parser.error(str(e))
    previous = signal.signal(signal.SIGTERM, _terminate)
    try:
        return _main(args, parser)
    except Terminated:
        logger.error("attribution run terminated by SIGTERM")
        return 128 + signal.SIGTERM
    finally:
        signal.signal(signal.SIGTERM, previous)
        export.shutdown()
        traces.shutdown()


def _main(args: argparse.Namespace, parser: argparse.ArgumentParser) -> int:

    for tokens in args.connector or []:
        if is_help_request(tokens):
            try:
                sys.stdout.write(format_mca_help(tokens[:-1]))
            except MCAError as e:
                parser.error(str(e))
            return 0

    try:
        config_paths = _resolve_config_paths(args.config, args.configs, parser)
        env_dict = parse_env(os.environ)
        cli_dict = settings_from_cli(args.connector)
    except MCAError as e:
        parser.error(str(e))

    run_results: list[tuple[dict[str, int], list[dict[str, str]]]] = []
    logs = RecordLogs()
    producer_id = uuid.uuid4().hex
    if args.read_back:
        try:
            return _read_back(args.read_back, config_paths, env_dict, cli_dict, parser, logs)
        finally:
            logs.close()
    try:
        for index, toml_path in enumerate(config_paths):
            rc = _run_config(
                toml_path=toml_path,
                env_dict=env_dict,
                cli_dict=cli_dict,
                dump_observations=args.dump_observations,
                parser=parser,
                aggregate_runs=run_results,
                logs=logs,
                producer_id=producer_id,
            )
            if rc != 0:
                _report_skipped(config_paths[index + 1 :], env_dict, cli_dict, logs, producer_id)
                return rc
    finally:
        logs.close()
    if len(config_paths) > 1:
        _write_aggregate_run_summary(run_results)
    if args.strict and any(
        summary.get("status") == "attributed" and summary.get("evidence_status") != "complete"
        for _stats, summaries in run_results
        for summary in summaries
    ):
        logger.error("--strict: at least one verdict was issued with incomplete evidence")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
