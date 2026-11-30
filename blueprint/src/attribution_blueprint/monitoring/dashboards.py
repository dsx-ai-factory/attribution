# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Build the supplied Grafana dashboards from panel specifications.

Each dashboard is generated here and committed as JSON under
``deploy/observability/dashboards``; a test keeps the two equal. Panels read the
metrics, the rule series that ``RuleRenderer`` records and the operational
records, through the ``prometheus`` and ``loki`` data source variables, so a
dashboard imports into any Grafana with those data sources.
"""

from __future__ import annotations

import copy
import json
from dataclasses import dataclass, field
from typing import Any

from attribution_blueprint.monitoring.rules import LOOKBACK, coverage, latency_beyond_delay, unfinished_executions

_RECORD_STREAM = '{service_name="attribution-records"} | json'
RECORDS = f'{_RECORD_STREAM} | installation_id=~"$installation"'
_CHECK = 'installation=~"$installation"'
# The detail dashboard selects one installation, which Grafana inserts unescaped: an exact match keeps a '.' literal.
_ONE_RECORDS = f'{_RECORD_STREAM} | installation_id="$installation"'
_ONE = 'installation="$installation"'
_NO_INSTALLATION = 'installation=""'
_WIDTH = 24


@dataclass
class Panel:
    """One panel: a title, a visualisation, its queries and its size."""

    title: str
    kind: str
    queries: list[tuple[str, str]]
    loki: bool = False
    width: int = 12
    height: int = 8
    unit: str | None = None
    instant: bool = False
    description: str = ""
    # The table's queries describe the same checks, so each check's results share one row.
    join_rows: bool = False


@dataclass
class Dashboard:
    """A titled set of panels laid out in rows of 24 columns."""

    uid: str
    title: str
    description: str
    panels: list[Panel] = field(default_factory=list)
    variables: list[dict[str, Any]] = field(default_factory=list)
    annotations: list[dict[str, Any]] = field(default_factory=list)
    single_installation: bool = False

    def to_json(self) -> dict[str, Any]:
        """Return the Grafana dashboard model, which shares no mutable value with this or another dashboard."""
        x = y = row_height = 0
        panels = []
        for number, panel in enumerate(self.panels, start=1):
            if x + panel.width > _WIDTH:
                x, y, row_height = 0, y + row_height, 0
            panels.append(_panel_json(number, panel, x, y))
            x += panel.width
            row_height = max(row_height, panel.height)
        return copy.deepcopy(
            {
                "uid": self.uid,
                "title": self.title,
                "description": self.description,
                "tags": ["attribution", "observability"],
                "schemaVersion": 39,
                "editable": True,
                "time": {"from": "now-24h", "to": "now"},
                "refresh": "1m",
                "templating": {"list": [*self._variables(), *self.variables, *_LINK_VARIABLES]},
                "annotations": {"list": self.annotations},
                "links": [_LINKS, *_TOOL_LINKS],
                "panels": panels,
            }
        )

    def _variables(self) -> list[dict[str, Any]]:
        if not self.single_installation:
            return _VARIABLES
        *sources, installation = _VARIABLES
        return [*sources, {**installation, "multi": False, "includeAll": False}]


def _panel_json(number: int, panel: Panel, x: int, y: int) -> dict[str, Any]:
    source = {"type": "loki", "uid": "${loki}"} if panel.loki else {"type": "prometheus", "uid": "${prometheus}"}
    targets = []
    for index, (expr, legend) in enumerate(panel.queries):
        target: dict[str, Any] = {"refId": chr(ord("A") + index), "expr": expr, "legendFormat": legend}
        if panel.instant:
            target.update({"instant": True, "format": "table"} if not panel.loki else {"queryType": "instant"})
        targets.append(target)
    defaults: dict[str, Any] = {} if panel.unit is None else {"unit": panel.unit}
    # A table shows one query's result at a time unless the results are merged into one.
    merged = {"transformations": _merge(panel.join_rows)} if panel.kind == "table" and len(targets) > 1 else {}
    return {
        "id": number,
        "type": panel.kind,
        "title": panel.title,
        "description": panel.description,
        "datasource": source,
        "gridPos": {"x": x, "y": y, "w": panel.width, "h": panel.height},
        "targets": targets,
        "fieldConfig": {"defaults": defaults, "overrides": []},
        "options": {},
        **merged,
    }


def _merge(join_rows: bool) -> list[dict[str, Any]]:
    """Merge a table's query results; rows join only where every shared field is equal, metric name included."""
    merge = {"id": "merge", "options": {}}
    if not join_rows:
        return [merge]
    return [{"id": "filterFieldsByName", "options": {"exclude": {"names": ["__name__"]}}}, merge]


_VARIABLES: list[dict[str, Any]] = [
    {"name": "prometheus", "type": "datasource", "query": "prometheus", "label": "Metrics"},
    {"name": "loki", "type": "datasource", "query": "loki", "label": "Records"},
    {
        "name": "installation",
        "type": "query",
        "label": "Installation",
        "datasource": {"type": "prometheus", "uid": "${prometheus}"},
        "query": "label_values(attribution:expected_installation, installation)",
        "multi": True,
        "includeAll": True,
        "refresh": 2,
    },
]


# Every dashboard links to the others, keeping the selected installation and time range.
_LINKS: dict[str, Any] = {
    "title": "Attribution dashboards",
    "type": "dashboards",
    "tags": ["attribution"],
    "asDropdown": True,
    "includeVars": True,
    "keepTime": True,
}


# Links to the operator's own tools. Their addresses differ per deployment, so each is a dashboard variable that the
# operator sets once, such as in the dashboard settings or with ?var-results_url=... in the link that opens it.
_TOOLS = (
    ("results_url", "Results UI URL", "Attribution results"),
    ("deploy_url", "Deployment tool URL", "Deployments (such as Argo CD or Kargo)"),
)
_LINK_VARIABLES: list[dict[str, Any]] = [
    {"name": name, "type": "textbox", "label": label, "query": "", "hide": 0} for name, label, _title in _TOOLS
]
_TOOL_LINKS: list[dict[str, Any]] = [
    {"title": title, "type": "link", "url": f"${{{name}}}", "targetBlank": True, "icon": "external link"}
    for name, _label, title in _TOOLS
]


def _alerts(match: str) -> str:
    """Attribution alerts firing now whose labels meet ``match``."""
    return f'ALERTS{{alertname=~"Attribution.*", alertname!="AttributionWatchdog", alertstate="firing", {match}}}'


def _firing(match: str) -> str:
    """Alerts of the selected installations, and those of the monitoring path, which name no installation."""
    return f"{_alerts(match)} or {_alerts(_NO_INSTALLATION)}"


def _age(metric: str, labels: str, match: str) -> str:
    """Seconds since a timestamp gauge's value; its last value counts for the lookback, as short runs stop reporting."""
    return f"time() - max by ({labels}) (last_over_time({metric}{{{match}}}[{LOOKBACK}]))"


def _last_delivery(match: str) -> str:
    return _age("attribution_output_last_success_timestamp_seconds", "installation, output", match)


def _last_progress(match: str) -> str:
    return _age("attribution_last_progress_timestamp_seconds", "installation, path, config", match)


# Panels of metrics that carry no installation label: they add up every installation that reports there.
_STACK_WIDE = (
    "Totals of every installation that reports to this Prometheus: these metrics carry no installation label, so"
    " the Installation selector does not apply."
)


def _overview() -> Dashboard:
    return Dashboard(
        "attribution-overview",
        "Attribution: Overview",
        "Availability, reporting freshness, progress, versions, delay and output failures of each installation.",
        [
            Panel(
                "Firing alerts",
                "table",
                [(_firing(_CHECK), "{{alertname}}")],
                width=24,
                instant=True,
                description="Every attribution alert firing now, with the monitoring path's own alerts. Health dimensions are separate: one green panel never hides another's failure.",
            ),
            Panel(
                "Time since each check last reported",
                "table",
                [(f"time() - attribution:pass_last_report:timestamp{{{_CHECK}}}", "{{installation}} {{config}}")],
                unit="s",
                instant=True,
                description="Compare with each check's reporting deadline. A check that never reported shows in the Not reporting alert, not here.",
            ),
            Panel(
                "Reporting state",
                "table",
                [(f"attribution:report_state{{{_CHECK}}}", "{{installation}} {{config}} {{state}}")],
                instant=True,
                description="Current, not reporting (past its deadline, or never reported), or unknown while the"
                " monitoring path fails: then the last report is kept, not judged.",
            ),
            Panel(
                "Unknown checks: why, what they were, and whether they are late",
                "table",
                [
                    (
                        f"attribution:unknown_check{{{_CHECK}}}",
                        "{{installation}} {{config}} {{reason}} was {{last_known}} last pass {{last_result}}"
                        " deadline {{deadline}}",
                    ),
                    (
                        f"attribution:unknown_check_deadline_in_seconds{{{_CHECK}}}",
                        "{{installation}} {{config}} deadline in",
                    ),
                    ("attribution:monitoring_path_unknown_seconds", "unknown for"),
                ],
                unit="s",
                instant=True,
                description="Empty while the monitoring path works. During an outage each check shows why it is"
                " unknown (collector down or metric export failing), the state it had before (current, not"
                " reporting, or none), the result of its last pass, the seconds since its last report, and whether"
                " that report is already past its deadline: those show as not reporting once metrics arrive again,"
                " unless newer reports come with them. Deadline in is the time left before the check is late,"
                " negative once it is.",
            ),
            Panel(
                "Progress state",
                "table",
                [(f"attribution:progress_state{{{_CHECK}}}", "{{installation}} {{config}} {{state}}")],
                instant=True,
                description="Idle, catching up, current, stalled or recovering. Progress, not health.",
            ),
            Panel(
                "Monitoring path",
                "stat",
                [
                    ('max by (monitoring_component) (up{job="attribution-monitoring"})', "{{monitoring_component}}"),
                    ('max(up{job="attribution-collector"})', "collector"),
                ],
                description="1 when each program of the monitoring stack can be scraped. While the collector is"
                " down, every check's reporting state is unknown.",
            ),
            Panel(
                "Components that can be scraped",
                "stat",
                [
                    (
                        f'max by (installation, component) (up{{component=~".+", {_CHECK}}})',
                        "{{installation}} {{component}}",
                    )
                ],
                description="1 when the collector reaches the component. A reachable Service does not prove that attribution progresses.",
            ),
            Panel(
                "Attribution Service readiness (one value per Service, which installations may share)",
                "stat",
                [
                    (f"max by (installation) (nvidia_attribution_service_ready{{{_CHECK}}})", "{{installation}}"),
                    ('max by (service) (nvidia_attribution_service_ready{service!=""})', "shared: {{service}}"),
                ],
                description="1 when the Service's rules are loaded, its startup finished and its cleanup task runs;"
                " its /readyz names a failing check. A shared Service's readiness says nothing about any one"
                " installation: the next panel shows whether each installation's own passes reached it.",
            ),
            Panel(
                "Service probe from each installation",
                "timeseries",
                [
                    (
                        f'sum by (installation_id, status) (count_over_time({RECORDS} | kind="probe" | component="attribution_service" [$__interval]))',
                        "{{installation_id}} {{status}}",
                    )
                ],
                loki=True,
                description="What each pass found when it probed the Attribution Service it uses: ok, failed or"
                " unreachable. This, not the Service's own readiness, scopes Service health to an installation.",
            ),
            Panel(
                "Running versions",
                "table",
                [(f"attribution:running_version{{{_CHECK}}}", "{{installation}} {{component}} {{version}}")],
                instant=True,
            ),
            Panel(
                "Configured features",
                "table",
                [(f"attribution:feature_state{{{_CHECK}}}", "{{installation}} {{feature}} {{state}}")],
                instant=True,
                description="From the expectations file. Not configured: an optional feature left off, whose panels"
                " stay empty without meaning a failure. Not applicable: a component the installation does not run,"
                " or anything of a retired installation.",
            ),
            Panel(
                "Checks whose alerts reach no one",
                "table",
                [
                    (f"attribution:muted_check{{{_CHECK}}}", "{{installation}} {{config}} {{reason}}"),
                    ('max(alertmanager_silences{state="active"})', "active silences"),
                    ('max(alertmanager_alerts{state="suppressed"})', "suppressed alerts"),
                ],
                instant=True,
                description="Checks set to alerts: none, in a maintenance window or retired, and Alertmanager's"
                " active silences and the alerts they or an inhibition suppress. List silences with amtool silence"
                " query; check routing with amtool config routes test (see the observability documentation).",
            ),
            Panel(
                "Oldest job still waiting in the running pass",
                "timeseries",
                [(f"attribution:oldest_pending_age_seconds{{{_CHECK}}}", "{{installation}} {{config}}")],
                unit="s",
                description="Time since the end of the oldest job the running pass discovered and has not"
                " finished. Between passes, discovery lag shows how far behind discovery is.",
            ),
            Panel(
                "Executions attributed, each counted once",
                "timeseries",
                [(coverage(RECORDS, "1h"), "{{installation_id}} {{config}}")],
                loki=True,
                unit="percentunit",
                description="Of the executions started in the last hour, the share attributed. A retried"
                " execution counts once. No started execution means unknown, not 100%.",
            ),
            Panel(
                "Time since the last finished execution",
                "timeseries",
                [(_last_progress(_CHECK), "{{installation}} {{config}}")],
                unit="s",
                description="Advances only when an execution finishes. A heartbeat does not reset it.",
            ),
            Panel(
                "Delay from job end to result (95th percentile)",
                "timeseries",
                [
                    (
                        f"histogram_quantile(0.95, sum by (installation, le) (rate(attribution_latency_seconds_bucket{{{_CHECK}}}[1h])))",
                        "{{installation}}",
                    ),
                    (latency_beyond_delay("1h", _CHECK), "{{installation}} beyond the evidence delay"),
                ],
                unit="s",
                description="Discovery lag is separate. Beyond the evidence delay: less the time the installation"
                " expects its evidence to take to settle, which is what its latency objective judges.",
            ),
            Panel(
                "Output failures by destination",
                "timeseries",
                [
                    (
                        f'sum by (installation_id, destination) (count_over_time({RECORDS} | kind="delivery" | source="report" | execution_context_id="" | status=~"failed|uncertain" [$__interval]))',
                        "{{installation_id}} {{destination}}",
                    )
                ],
                loki=True,
            ),
        ],
    )


def _processing() -> Dashboard:
    return Dashboard(
        "attribution-processing",
        "Attribution: Processing and evidence",
        "Pass outcomes, stage times, throughput, pending work and evidence collection by source.",
        [
            Panel(
                "Pass outcomes",
                "timeseries",
                [
                    (
                        f'sum by (installation_id, config, status) (count_over_time({RECORDS} | kind="pass_finished" [$__interval]))',
                        "{{installation_id}} {{config}} {{status}}",
                    )
                ],
                loki=True,
            ),
            Panel(
                "Pass duration",
                "timeseries",
                [
                    (
                        f'max by (installation_id, config) (max_over_time({RECORDS} | kind="pass_finished" | unwrap duration_ms [$__interval])) / 1000',
                        "{{installation_id}} {{config}}",
                    )
                ],
                loki=True,
                unit="s",
            ),
            Panel(
                "Executions by outcome",
                "timeseries",
                [
                    (
                        f'sum by (installation_id, status) (count_over_time({RECORDS} | kind="context_finished" [$__interval]))',
                        "{{installation_id}} {{status}}",
                    )
                ],
                loki=True,
                description="Throughput: executions finished per interval, by outcome.",
            ),
            Panel(
                "Running passes: time running and current stage",
                "table",
                [
                    (f"attribution:pass_running_seconds{{{_CHECK}}}", "{{installation}} {{config}}"),
                    (f"attribution:current_stage{{{_CHECK}}}", "{{installation}} {{config}} {{stage}}"),
                ],
                instant=True,
                join_rows=True,
                description="A pass runs from its start until it finishes. Its stage counts are the work waiting"
                " in each stage; a pass hung in discovery shows 1 in discover.",
            ),
            Panel(
                "Pending executions",
                "timeseries",
                [(f"attribution_contexts_pending{{{_CHECK}}}", "{{installation}} {{config}}")],
                description="Discovered by the running pass and not yet finished.",
            ),
            Panel(
                "Time per stage (95th percentile)",
                "timeseries",
                [
                    (
                        "histogram_quantile(0.95, sum by (stage, le) (rate(attribution_stage_duration_seconds_bucket[1h])))",
                        "{{stage}}",
                    )
                ],
                unit="s",
                description=_STACK_WIDE,
            ),
            Panel(
                "Discovery lag and estimated drain time",
                "timeseries",
                [
                    (f"attribution:discovery_lag_seconds{{{_CHECK}}}", "lag {{installation}} {{config}}"),
                    (
                        f"sum by (installation) (attribution_contexts_pending{{{_CHECK}}}) / on(installation) "
                        f"(sum by (installation) (rate(attribution_contexts_total{{{_CHECK}}}[15m])) > 0)",
                        "drain {{installation}}",
                    ),
                ],
                unit="s",
                description="Lag: how far the last completely discovered window is behind now. Drain: pending work divided by the recent finish rate.",
            ),
            Panel(
                "Evidence by source and result",
                "timeseries",
                [
                    (
                        f'sum by (installation_id, evidence_source, status) (count_over_time({RECORDS} | kind="evidence" | execution_context_id="" [$__interval]))',
                        "{{installation_id}} {{evidence_source}} {{status}}",
                    )
                ],
                loki=True,
                width=24,
                description="Pass summaries. Empty evidence is not a failure; unavailable, collection_failed and not_sent are.",
            ),
            Panel(
                "Connector errors by type",
                "timeseries",
                [
                    (
                        "sum by (connector, operation, error_type) (rate(attribution_connector_errors_total[15m]))",
                        "{{connector}} {{operation}} {{error_type}}",
                    )
                ],
                description=_STACK_WIDE,
            ),
            Panel(
                "Queries that may have left entries unread",
                "timeseries",
                [
                    (
                        "sum by (connector, reason) (rate(attribution_connector_query_truncations_total[1h]))",
                        "{{connector}} {{reason}}",
                    )
                ],
                description=_STACK_WIDE,
            ),
        ],
    )


def _delivery() -> Dashboard:
    return Dashboard(
        "attribution-delivery",
        "Attribution: Delivery",
        "Acknowledgement, failure, uncertainty and read-back of results by destination.",
        [
            Panel(
                "Deliveries by destination and result",
                "timeseries",
                [
                    (
                        f'sum by (installation_id, destination, status) (count_over_time({RECORDS} | kind="delivery" | source="report" | execution_context_id!="" [$__interval]))',
                        "{{installation_id}} {{destination}} {{status}}",
                    )
                ],
                loki=True,
                width=24,
                description="Each output separately. An uncertain delivery timed out without confirmation; it is not a success.",
            ),
            Panel(
                "Time since each output last accepted a result",
                "table",
                [(_last_delivery(_CHECK), "{{installation}} {{output}}")],
                unit="s",
                instant=True,
                description="The last successful delivery. Growing while the output's failures grow means results"
                " pile up undelivered.",
            ),
            Panel(
                "Read-back results",
                "timeseries",
                [
                    (
                        f'sum by (installation_id, destination, status) (count_over_time({RECORDS} | kind="delivery" | source="probe" [$__interval]))',
                        "{{installation_id}} {{destination}} {{status}}",
                    )
                ],
                loki=True,
                description="Verified results were found in the output after their acknowledgement.",
            ),
            Panel(
                "Close and flush failures",
                "timeseries",
                [
                    (
                        f'sum by (installation_id, destination) (count_over_time({RECORDS} | kind="delivery" | reason_code="close_failed" [$__interval]))',
                        "{{installation_id}} {{destination}}",
                    )
                ],
                loki=True,
            ),
            Panel(
                "Write time per output (95th percentile)",
                "timeseries",
                [
                    (
                        "histogram_quantile(0.95, sum by (output, le) (rate(attribution_output_write_duration_seconds_bucket[1h])))",
                        "{{output}}",
                    )
                ],
                unit="s",
                description=_STACK_WIDE,
            ),
            Panel(
                "Delay from job end to result",
                "timeseries",
                [
                    (
                        f"histogram_quantile(0.5, sum by (installation, le) (rate(attribution_latency_seconds_bucket{{{_CHECK}}}[1h])))",
                        "median {{installation}}",
                    ),
                    (
                        f"histogram_quantile(0.95, sum by (installation, le) (rate(attribution_latency_seconds_bucket{{{_CHECK}}}[1h])))",
                        "95th {{installation}}",
                    ),
                ],
                unit="s",
                description="Separate from discovery lag, which the Processing dashboard shows.",
            ),
        ],
    )


def _versions() -> Dashboard:
    return Dashboard(
        "attribution-versions",
        "Attribution: Versions and configuration",
        "Running and target versions and configuration changes of each installation.",
        [
            Panel(
                "Running versions",
                "table",
                [(f"attribution:running_version{{{_CHECK}}}", "")],
                instant=True,
            ),
            Panel(
                "Target versions",
                "table",
                [(f"attribution:target_version{{{_CHECK}}}", "")],
                instant=True,
            ),
            Panel(
                "Attribution Service restarts in the last hour",
                "timeseries",
                [
                    (f'attribution:service_restarts_last_hour{{{_CHECK}, service=""}}', "{{installation}}"),
                    ('attribution:service_restarts_last_hour{service!=""}', "shared: {{service}}"),
                ],
                width=24,
                description="New process start times of each Service in the last hour. One is a rollout or a node"
                " move; three or more raise AttributionServiceRestarting. A pod rescheduled under a new address"
                " counts no restart.",
            ),
            Panel(
                "Configuration fingerprints",
                "table",
                [(f'last_over_time({{__name__=~"attribution_config_info(_ratio)?", {_CHECK}}}[7d])', "")],
                width=24,
                instant=True,
                description="A new fingerprint for a configuration marks a change of its effective settings.",
            ),
        ],
    )


def _annotation(name: str, expr: str, title: str, text: str = "", color: str = "red", loki: bool = False) -> dict:
    """Return an annotation that marks each moment its query returns a series or a record."""
    source = {"type": "loki", "uid": "${loki}"} if loki else {"type": "prometheus", "uid": "${prometheus}"}
    return {
        "name": name,
        "datasource": source,
        "enable": True,
        "iconColor": color,
        "expr": expr,
        "target": {"refId": "Anno", "expr": expr},
        "step": "1m",
        "titleFormat": title,
        "textFormat": text,
    }


def _started(series: str, window: str = "5m") -> str:
    """Series that exist now and did not one window ago: the moment something began."""
    return f"{series} unless {series} offset {window}"


_CONFIG_INFO = f'{{__name__=~"attribution_config_info(_ratio)?", {_ONE}}}'


def _installation() -> Dashboard:
    """One installation in detail, with a timeline that lines up changes, failures, alerts and recovery."""
    return Dashboard(
        "attribution-installation",
        "Attribution: Installation details and timeline",
        "One installation: reporting and progress state, the running pass and its stage, backlog, evidence,"
        " delivery and versions, over a timeline marked with changes, failures, alerts and recovery.",
        [
            Panel("Firing alerts", "table", [(_firing(_ONE), "{{alertname}}")], width=24, height=6, instant=True),
            Panel(
                "Reporting state",
                "table",
                [
                    (f"attribution:report_state{{{_ONE}}}", "{{config}} {{state}}"),
                    (
                        f"attribution:unknown_check{{{_ONE}}}",
                        "{{config}} unknown: {{reason}}, was {{last_known}}, last pass {{last_result}},"
                        " deadline {{deadline}}",
                    ),
                    (f"attribution:unknown_check_deadline_in_seconds{{{_ONE}}}", "{{config}} deadline in"),
                ],
                width=8,
                instant=True,
                join_rows=True,
                description="While a check is unknown, its row also says why, the state it had before, the result"
                " of its last pass, and whether its last report is already past the deadline, with the seconds"
                " since that report and the seconds left before the deadline (negative once it has passed).",
            ),
            Panel(
                "Progress state",
                "table",
                [(f"attribution:progress_state{{{_ONE}}}", "{{config}} {{state}}")],
                width=8,
                instant=True,
            ),
            Panel(
                "Running pass and stage",
                "table",
                [
                    (f"attribution:pass_running_seconds{{{_ONE}}}", "{{config}}"),
                    (f"attribution:current_stage{{{_ONE}}}", "{{config}} {{stage}}"),
                ],
                width=8,
                instant=True,
                join_rows=True,
            ),
            Panel(
                "Timeline: progress, reporting and alerts",
                "state-timeline",
                [
                    (f"attribution:progress_state{{{_ONE}}}", "progress {{config}} {{state}}"),
                    (f"attribution:report_state{{{_ONE}}}", "reporting {{config}} {{state}}"),
                    (_firing(_ONE), "alert {{alertname}}"),
                ],
                width=24,
                description="When each state held and each alert fired. The markers above the panels show"
                " version and configuration changes, failed passes, alert starts and the start of recovery.",
            ),
            Panel(
                "Unfinished executions started in the last day",
                "table",
                [(unfinished_executions(_ONE_RECORDS, "1d"), "")],
                loki=True,
                width=24,
                instant=True,
                description="Execution attempts with a context_started record and no context_finished record in the"
                " last day: running now, or left unfinished by a pass that was killed or whose records were lost."
                " A retry is its own attempt.",
            ),
            Panel(
                "Pending executions and time since the last finished one",
                "timeseries",
                [
                    (f"attribution_contexts_pending{{{_ONE}}}", "pending {{config}}"),
                    (_last_progress(_ONE), "since progress {{config}}"),
                ],
            ),
            Panel(
                "Discovery lag and its lowest point in each hour",
                "timeseries",
                [
                    (f"attribution:discovery_lag_seconds{{{_ONE}}}", "lag {{config}}"),
                    (f"min_over_time(attribution:discovery_lag_seconds{{{_ONE}}}[1h])", "floor {{config}}"),
                ],
                unit="s",
                description="A rising floor means discovery falls further behind; a falling floor means it catches up.",
            ),
            Panel(
                "Executions by outcome",
                "timeseries",
                [
                    (
                        f'sum by (status) (count_over_time({_ONE_RECORDS} | kind="context_finished" [$__interval]))',
                        "{{status}}",
                    )
                ],
                loki=True,
            ),
            Panel(
                "Work in each stage",
                "timeseries",
                [(f"attribution_contexts_in_stage{{{_ONE}}}", "{{config}} {{stage}}")],
            ),
            Panel(
                "Evidence failures by source",
                "timeseries",
                [
                    (
                        f'sum by (evidence_source, status) (count_over_time({_ONE_RECORDS} | kind="evidence"'
                        ' | execution_context_id="" | status=~"collection_failed|unavailable|not_sent|truncated|rejected"'
                        " [$__interval]))",
                        "{{evidence_source}} {{status}}",
                    )
                ],
                loki=True,
            ),
            Panel(
                "Deliveries by destination and result",
                "timeseries",
                [
                    (
                        f'sum by (destination, status) (count_over_time({_ONE_RECORDS} | kind="delivery" | source="report"'
                        ' | execution_context_id!="" [$__interval]))',
                        "{{destination}} {{status}}",
                    )
                ],
                loki=True,
            ),
            Panel(
                "Time since each output last accepted a result",
                "table",
                [(_last_delivery(_ONE), "{{output}}")],
                unit="s",
                instant=True,
            ),
            Panel("Running versions", "table", [(f"attribution:running_version{{{_ONE}}}", "")], width=6, instant=True),
            Panel("Target versions", "table", [(f"attribution:target_version{{{_ONE}}}", "")], width=6, instant=True),
            Panel(
                "Recent pass outcomes",
                "logs",
                [(f'{_ONE_RECORDS} | kind="pass_finished"', "")],
                loki=True,
                width=24,
                description="Each finished pass with its status, reason and counts. Open a record for its pass_id"
                " and follow it into the execution records and traces.",
            ),
        ],
        annotations=[
            _annotation(
                "Version change",
                _started(f"attribution:running_version{{{_ONE}}}", "10m"),
                "{{component}} {{version}}",
                color="blue",
            ),
            _annotation(
                "Configuration change",
                f"last_over_time({_CONFIG_INFO}[1d]) unless last_over_time({_CONFIG_INFO}[1d] offset 10m)",
                "{{config}} {{fingerprint}}",
                color="purple",
            ),
            _annotation("Alert fired", _started(_alerts(_ONE)), "{{alertname}}", "{{config}}{{destination}}"),
            _annotation(
                "Pass failed",
                f'{_ONE_RECORDS} | kind="pass_finished" | status=~"failed|partial"',
                "{{config}} {{status}}",
                "{{reason_code}}",
                color="orange",
                loki=True,
            ),
            _annotation(
                "Recovery started",
                _started(f'attribution:progress_state{{state="recovering", {_ONE}}}'),
                "{{config}} recovering",
                color="green",
            ),
            _annotation(
                "Monitoring path failed",
                _started("attribution:monitoring_path_failing"),
                "checks unknown: {{reason}}",
                color="purple",
            ),
        ],
        single_installation=True,
    )


_GROUP = 'installation=~"$installation", consumer_group=~"$consumer_group"'


def _kafka() -> Dashboard:
    def rate(name: str, by: str = "topic") -> str:
        return f"sum by (installation, consumer_group, {by}) (rate(attribution_kafka_consumer_{name}_total{{{_GROUP}}}[5m]))"

    return Dashboard(
        "attribution-kafka",
        "Attribution: Kafka input",
        "Optional: consumer lag, unacknowledged work, commits and errors of Kafka input.",
        [
            Panel(
                "Kafka input of each installation",
                "table",
                [(f'attribution:feature_state{{feature="kafka", {_CHECK}}}', "{{installation}} {{state}}")],
                width=24,
                height=5,
                instant=True,
                description="Not configured: the installation reads no Kafka input, so the panels below stay"
                " empty for it and its other checks stay active.",
            ),
            Panel(
                "Lag by partition",
                "timeseries",
                [(f"attribution_kafka_consumer_lag{{{_GROUP}}}", "{{installation}} {{topic}}/{{partition}}")],
                description="High watermark minus the committed offset. Growth means records arrive faster than they are attributed.",
            ),
            Panel(
                "Oldest unacknowledged record",
                "timeseries",
                [
                    (
                        f"attribution_kafka_consumer_oldest_unacknowledged_age_seconds{{{_GROUP}}}",
                        "{{installation}} {{topic}}/{{partition}}",
                    )
                ],
                unit="s",
            ),
            Panel(
                "Unacknowledged records",
                "timeseries",
                [
                    (
                        f"attribution_kafka_consumer_unacknowledged{{{_GROUP}}}",
                        "{{installation}} {{topic}}/{{partition}}",
                    )
                ],
            ),
            Panel(
                "Consumed, accepted and skipped",
                "timeseries",
                [
                    (rate("consumed"), "consumed {{topic}}"),
                    (rate("accepted"), "accepted {{topic}}"),
                    (rate("skipped", "reason"), "skipped {{reason}}"),
                ],
            ),
            Panel(
                "Commits and commit errors",
                "timeseries",
                [
                    (rate("commits"), "commits {{topic}}"),
                    (rate("commit_errors", "error_type"), "errors {{error_type}}"),
                ],
            ),
            Panel(
                "Poll errors and rebalances",
                "timeseries",
                [
                    (rate("errors", "error_type"), "errors {{error_type}}"),
                    (rate("rebalances", "change"), "rebalance {{change}}"),
                ],
            ),
        ],
        variables=[
            {
                "name": "consumer_group",
                "type": "query",
                "label": "Consumer group",
                "datasource": {"type": "prometheus", "uid": "${prometheus}"},
                "query": 'label_values(attribution_kafka_consumer_lag{installation=~"$installation"}, consumer_group)',
                "multi": True,
                "includeAll": True,
                "refresh": 2,
            }
        ],
    )


def dashboards() -> dict[str, dict[str, Any]]:
    """Return every supplied dashboard by its file name."""
    return {
        f"{d.uid}.json": d.to_json()
        for d in (_overview(), _installation(), _processing(), _delivery(), _versions(), _kafka())
    }


def render(dashboard: dict[str, Any]) -> str:
    """Return a dashboard as the committed JSON text."""
    return json.dumps(dashboard, indent=2, sort_keys=False) + "\n"


def main(argv: list[str] | None = None) -> int:
    """Write every dashboard into the directory given as the only argument."""
    import sys
    from pathlib import Path

    out = Path((argv if argv is not None else sys.argv[1:])[0])
    out.mkdir(parents=True, exist_ok=True)
    for name, dashboard in dashboards().items():
        (out / name).write_text(render(dashboard))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
