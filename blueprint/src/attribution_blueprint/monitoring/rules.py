# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Render installation expectations into Prometheus and Loki rule files.

Liveness, freshness, progress and availability come from metric gauges, which
keep their last value however short a run is. Per-pass outcomes of evidence
and delivery come from the operational records in the log platform, which hold
every pass exactly. Each alert names its runbook, carries a stable
deduplication key, waits for the installation's tier, and is silenced during
planned maintenance and for retired installations.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from typing import Any

from attribution_blueprint.monitoring.expectations import Check, Expectations, Installation, Tier

# Gauges are read over a week, so a pass that ran days ago still counts as the latest report.
LOOKBACK = "7d"
DEFAULT_RECORDS_SELECTOR = '{service_name="attribution-records"}'
_CHECK_KEYS = ("installation", "path", "config")
_PAGE = "page"
_TICKET = "ticket"
# Longest interval of the expectation and state series; a faster tier makes them faster.
STATE_INTERVAL_SECONDS = 60
# Scrape job of the monitoring stack's own programs, each labelled by `monitoring_component`.
MONITORING_JOB = "attribution-monitoring"
# Without these the record alerts or every notification stop, so their loss pages; other programs raise a ticket.
_MONITORING_PAGED = "loki|alertmanager"
# Collector exporter failure counters by the signal they carry.
_EXPORTED = (("metrics", "metric_points"), ("records", "log_records"), ("traces", "spans"))
_INFO_METRIC = '{{__name__=~"{name}(_ratio)?"}}'


class RuleRenderer:
    """Turn expectations into rule groups for Prometheus and for the Loki ruler."""

    def __init__(
        self, expectations: Expectations, runbook_url: str, records_selector: str = DEFAULT_RECORDS_SELECTOR
    ) -> None:
        """Keep what every rule needs.

        Args:
            expectations: What each installation is expected to do.
            runbook_url: Base URL of the runbooks; each alert links ``<runbook_url>/<alert>.md``.
            records_selector: LogQL stream selector of the operational records.
        """
        self._expectations = expectations
        self._runbook_url = runbook_url.rstrip("/")
        self._records = records_selector

    def _kafka_alerts(self, inst: Installation, tier: Tier) -> Iterator[dict[str, Any]]:
        """Alerts on the Kafka input of one installation, selected by installation and consumer group."""
        kafka = inst.kafka
        if kafka is None:
            return
        group = f'installation="{inst.installation}", consumer_group="{kafka.consumer_group}"'
        static = {"installation": inst.installation, "owner": inst.owner}
        quiet = f'unless on() attribution:maintenance{{installation="{inst.installation}"}}'
        lag = f"attribution_kafka_consumer_lag{{{group}}}"
        fresh_for = _scheduled_freshness_seconds(inst)
        if fresh_for is not None:
            # A scheduled pass exports its final lag once, at exit, and that sample goes stale long before the next
            # pass; the latest sample of each partition counts until the check's deadline, past which the check
            # is not reporting and its last lag no longer holds the alert.
            lag = f"max by (installation, consumer_group, topic, partition) (last_over_time({lag}[{fresh_for}s]))"
        yield self._alert(
            "AttributionKafkaLagHigh",
            f"sum by (installation, consumer_group, topic) ({lag}) > {kafka.max_lag} {quiet}",
            tier,
            _PAGE,
            "{{ $value }} records of {{ $labels.topic }} wait for consumer group {{ $labels.consumer_group }}.",
            "kafka-lag-high",
            ("installation", "consumer_group", "topic"),
            static=static,
        )
        yield self._alert(
            "AttributionKafkaUnacknowledgedOld",
            f"max by (installation, consumer_group, topic) (attribution_kafka_consumer_oldest_unacknowledged_age_seconds{{{group}}})"
            f" > {kafka.max_unacknowledged_age_seconds} {quiet}",
            tier,
            _PAGE,
            "A record of {{ $labels.topic }} has waited {{ $value | humanizeDuration }} without being acknowledged.",
            "kafka-unacknowledged-old",
            ("installation", "consumer_group", "topic"),
            static=static,
        )
        # A short run that fails once pushes one sample, which increase() cannot see; the time of its last error can
        # be read from that one sample.
        window = tier.window_seconds
        yield self._alert(
            "AttributionKafkaErrors",
            "time() - max by (installation, consumer_group, topic) (last_over_time("
            f"attribution_kafka_consumer_last_error_timestamp_seconds{{{group}}}[{window}s])) < {window} {quiet}",
            tier,
            _TICKET,
            "Consumer group {{ $labels.consumer_group }} saw a poll or commit error on {{ $labels.topic }}"
            " {{ $value | humanizeDuration }} ago.",
            "kafka-errors",
            ("installation", "consumer_group", "topic"),
            static=static,
        )

    def prometheus(self) -> dict[str, Any]:
        """Return the Prometheus rule file: expectation series, shared state and alerts per tier."""
        # The series that alerts read are recorded at least as often as the fastest tier evaluates its alerts.
        state_interval = f"{min([STATE_INTERVAL_SECONDS, *(t.interval_seconds for _n, t in self._tiers_in_use())])}s"
        groups = [
            {"name": "attribution-expectations", "interval": state_interval, "rules": list(self._expectation_series())},
            {"name": "attribution-state", "interval": state_interval, "rules": _STATE_RULES},
        ]
        groups.append({"name": "attribution-alerts-global", "interval": "1m", "rules": list(self._global_alerts())})
        for tier_name, tier in self._tiers_in_use():
            groups.append(
                {
                    "name": f"attribution-alerts-{tier_name}",
                    "interval": f"{tier.interval_seconds}s",
                    "rules": [
                        *self._metric_alerts(tier_name, tier),
                        *(rule for inst in self._active(tier_name) for rule in self._kafka_alerts(inst, tier)),
                    ],
                }
            )
        return {"groups": groups}

    def loki(self) -> dict[str, Any]:
        """Return the Loki ruler file: alerts on evidence and delivery outcomes of required sources and outputs."""
        groups = []
        for tier_name, tier in self._tiers_in_use():
            rules = [
                rule for installation in self._active(tier_name) for rule in self._record_alerts(installation, tier)
            ]
            if rules:
                groups.append(
                    {
                        "name": f"attribution-records-{tier_name}",
                        "interval": f"{tier.interval_seconds}s",
                        "rules": rules,
                    }
                )
        return {"groups": groups}

    # --- expectation series ------------------------------------------------

    def _expectation_series(self) -> Iterator[dict[str, Any]]:
        for inst in self._expectations.installations:
            base = {"installation": inst.installation}
            yield _series(
                "attribution:expected_installation",
                1,
                {**base, "owner": inst.owner, "tier": inst.tier, **_opt("environment", inst.environment)},
            )
            if inst.retired:
                yield _series("attribution:retired", 1, base)
            for check in inst.checks:
                key = {**base, **_check_labels(check)}
                if check.deadline_seconds is not None:
                    yield _series("attribution:expected_pass_deadline_seconds", check.deadline_seconds, key)
                yield _series("attribution:expected_stall_seconds", check.stall_seconds, key)
                yield _series("attribution:check_alerting", 1, {**key, "alerts": check.alerts})
                if check.catch_up_seconds is not None:
                    yield _series("attribution:expected_catch_up_seconds", check.catch_up_seconds, key)
            for output in inst.required_outputs:
                yield _series("attribution:required_output", 1, {**base, "output": output})
            for source in inst.required_sources:
                yield _series("attribution:required_source", 1, {**base, "source": source})
            for component in inst.components:
                yield _series("attribution:expected_component", 1, {**base, "component": component})
            for component, version in inst.target_versions.items():
                yield _series("attribution:target_version", 1, {**base, "component": component, "version": version})
            if inst.latency_slo_seconds is not None:
                yield _series("attribution:latency_slo_seconds", inst.latency_slo_seconds, base)
            if inst.evidence_delay_seconds is not None:
                yield _series("attribution:evidence_delay_seconds", inst.evidence_delay_seconds, base)
            if inst.service is not None:
                yield _series("attribution:installation_service", 1, {**base, "service": inst.service})
            for feature, state in _features(inst):
                yield _series("attribution:feature_state", 1, {**base, "feature": feature, "state": state})
            if inst.maintenance:
                # One rule for every window, so overlapping windows do not write the same series at one timestamp.
                within = " or ".join(
                    f"((vector(time()) >= {window.start}) and on() (vector(time()) < {window.end}))"
                    for window in inst.maintenance
                )
                yield {
                    "record": "attribution:maintenance",
                    "expr": f"vector(1) and on() ({within})",
                    "labels": dict(base),
                }

    # --- metric alerts -----------------------------------------------------

    def _metric_alerts(self, tier_name: str, tier: Tier) -> Iterator[dict[str, Any]]:
        scope = f'on(installation) group_left(owner, tier) attribution:expected_installation{{tier="{tier_name}"}}'
        # While the monitoring path fails, gauges are stale rather than wrong: the checks are unknown, and the
        # monitoring alert pages instead of a false alert for every check.
        quiet = (
            "unless on(installation) attribution:maintenance unless on(installation) attribution:retired"
            " unless on() attribution:monitoring_path_failing"
        )
        on_check = "on(installation, path, config)"
        yield self._alert(
            "AttributionNotReporting",
            "("
            f"((time() - attribution:pass_last_report:timestamp) > {on_check} attribution:expected_pass_deadline_seconds"
            f" or (attribution:expected_pass_deadline_seconds unless {on_check} attribution:pass_last_report:timestamp))"
            f" * {scope} {quiet}" + ") * on(installation, path, config) group_left(alerts)"
            ' attribution:check_alerting{alerts!="none"}',
            tier,
            _PAGE,
            "No pass of {{ $labels.config }} on {{ $labels.installation }} finished within its reporting deadline.",
            "not-reporting",
            ("installation", "path", "config"),
            static={"tier": tier_name},
        )
        yield self._alert(
            "AttributionPassFailing",
            "("
            f"(attribution:pass_last_failure:timestamp > {on_check} attribution:pass_last_success:timestamp"
            f" or (attribution:pass_last_failure:timestamp unless {on_check} attribution:pass_last_success:timestamp))"
            f" * {scope} and {on_check} attribution:expected_stall_seconds {quiet}"
            + ") * on(installation, path, config) group_left(alerts)"
            ' attribution:check_alerting{alerts!="none"}',
            tier,
            _PAGE,
            "The latest pass of {{ $labels.config }} on {{ $labels.installation }} failed or was partial.",
            "pass-failing",
            ("installation", "path", "config"),
            static={"tier": tier_name},
        )
        yield self._alert(
            "AttributionStalled",
            "("
            f"(attribution_contexts_pending > 0) * {scope} and {on_check}"
            f" ((time() - {_PROGRESS_SINCE}) > {on_check} attribution:expected_stall_seconds)"
            f" {quiet}" + ") * on(installation, path, config) group_left(alerts)"
            ' attribution:check_alerting{alerts!="none"}',
            tier,
            _PAGE,
            "{{ $value }} executions of {{ $labels.config }} on {{ $labels.installation }} are pending and none has"
            " finished within the stall threshold.",
            "stalled",
            ("installation", "path", "config"),
            static={"tier": tier_name},
        )
        yield self._alert(
            "AttributionPassHung",
            "("
            # The start gauge itself, not its recorded copy, so a hung pass alerts one state evaluation sooner.
            "(((time() - max by (installation, path, config)"
            f" (last_over_time(attribution_pass_last_started_timestamp_seconds[{LOOKBACK}])))"
            f" > {on_check} attribution:expected_stall_seconds) and {on_check} attribution:pass_running_seconds"
            f" unless {on_check} (attribution_contexts_pending > 0)"
            f" unless {on_check} ((time() - attribution_last_progress_timestamp_seconds) <= {on_check}"
            f" attribution:expected_stall_seconds)) * {scope} {quiet}"
            + ") * on(installation, path, config) group_left(alerts)"
            ' attribution:check_alerting{alerts!="none"}',
            tier,
            _PAGE,
            "A pass of {{ $labels.config }} on {{ $labels.installation }} has run for {{ $value | humanizeDuration }}"
            " without discovering or finishing any work.",
            "pass-hung",
            ("installation", "path", "config"),
            static={"tier": tier_name},
        )
        # The lowest lag in a window ignores the rise between scheduled passes; a higher floor than one window
        # earlier means discovery falls further behind.
        window = f"attribution:discovery_lag_seconds[{tier.window_seconds}s]"
        yield self._alert(
            "AttributionFallingBehind",
            "(("
            f"(min_over_time({window}) - min_over_time({window} offset {tier.window_seconds}s) > 0)"
            f' and {on_check} attribution:progress_state{{state="catching_up"}}) * {scope} {quiet}'
            + ") * on(installation, path, config) group_left(alerts)"
            ' attribution:check_alerting{alerts!="none"}',
            tier,
            _PAGE,
            "Discovery of {{ $labels.config }} on {{ $labels.installation }} is behind and fell a further"
            " {{ $value | humanizeDuration }} behind over the last window; it is not catching up.",
            "falling-behind",
            ("installation", "path", "config"),
            static={"tier": tier_name},
        )
        yield self._alert(
            "AttributionDiscoveryBehind",
            "("
            f'attribution:progress_state{{state="catching_up"}} * {scope} {quiet}'
            + ") * on(installation, path, config) group_left(alerts)"
            ' attribution:check_alerting{alerts!="none"}',
            tier,
            _TICKET,
            "Discovery of {{ $labels.config }} on {{ $labels.installation }} has not completed a window recently;"
            " jobs since then are not attributed yet.",
            "discovery-behind",
            ("installation", "path", "config"),
            static={"tier": tier_name},
        )
        yield self._alert(
            "AttributionComponentDown",
            f'(max by (installation, component) (up{{component=~".+"}} or {_SHARED_SERVICE_UP}) == 0) * {scope}'
            f" and on(installation, component) attribution:expected_component {quiet}",
            tier,
            _PAGE,
            "{{ $labels.component }} of {{ $labels.installation }} cannot be scraped.",
            "component-down",
            ("installation", "component"),
            static={"tier": tier_name},
        )
        yield self._alert(
            "AttributionServiceNotReady",
            f'max by (installation, service) ((max by (installation) ({_SERVICE_READY}installation!="", service=""}})'
            " == 0)"
            f' or on(installation) ((max by (service) ({_SERVICE_READY}service!=""}}) == 0)'
            f" * on(service) group_right() attribution:installation_service)) * {scope} {quiet}",
            tier,
            _PAGE,
            "The Attribution Service{{ with $labels.service }} {{ . }}, which several installations may share,{{ end }}"
            " of {{ $labels.installation }} answers but cannot attribute; its /readyz names the failing check.",
            "service-not-ready",
            ("installation",),
            static={"tier": tier_name},
        )
        yield self._alert(
            "AttributionDaemonNotReady",
            f'(max by (installation, cluster) ({{__name__=~"attribution_daemon_ready(_ratio)?"}}) == 0) * {scope} {quiet}',
            tier,
            _PAGE,
            "The Kubernetes daemon of {{ $labels.installation }} is not ready.",
            "daemon-not-ready",
            ("installation", "cluster"),
            static={"tier": tier_name},
        )
        yield self._alert(
            "AttributionVersionMismatch",
            "(attribution:target_version unless on(installation, component, version) attribution:running_version"
            f" unless on(installation, component, version) {_SHARED_SERVICE_ON_TARGET}) * {scope} {quiet}",
            tier,
            _TICKET,
            "{{ $labels.component }} of {{ $labels.installation }} does not run target version {{ $labels.version }}.",
            "version-mismatch",
            ("installation", "component"),
            static={"tier": tier_name},
        )
        yield self._alert(
            "AttributionLatencyAboveObjective",
            f"({latency_beyond_delay(f'{tier.window_seconds}s')} > on(installation) attribution:latency_slo_seconds)"
            f" * {scope} {quiet}",
            tier,
            _TICKET,
            "Over the last window, 5% of results on {{ $labels.installation }} took more than the objective from job"
            " end to output, beyond the evidence delay the installation expects.",
            "latency-above-objective",
            ("installation",),
            static={"tier": tier_name},
        )
        yield self._alert(
            "AttributionComponentNotMonitored",
            f'(attribution:expected_component{{component!="blueprint"}} unless on(installation, component)'
            f' (up{{component=~".+"}} or {_SHARED_SERVICE_UP})) * {scope} {quiet}',
            tier,
            _TICKET,
            "{{ $labels.component }} of {{ $labels.installation }} is expected but no scrape of it is configured or"
            " seen.",
            "component-not-monitored",
            ("installation", "component"),
            static={"tier": tier_name},
        )

    def _global_alerts(self) -> Iterator[dict[str, Any]]:
        """Alerts on the monitoring path itself, which no installation label scopes."""
        tier = Tier(3600, 60, 5)
        yield self._alert(
            "AttributionAlertNoise",
            'count by (installation) (max_over_time(ALERTS{severity="page", alertstate="firing", alerts!="ticket",'
            ' installation!=""}[24h])) > 3',
            tier,
            _TICKET,
            "{{ $labels.installation }} paged for {{ $value }} different problems in 24 hours, over the budget of 3.",
            "alert-noise",
            ("installation",),
        )
        yield {
            "alert": "AttributionMaintenance",
            "expr": "attribution:maintenance",
            "labels": {"severity": "info"},
            "annotations": {
                "summary": "{{ $labels.installation }} is in planned maintenance; inhibit its other alerts.",
                "runbook_url": f"{self._runbook_url}/maintenance.md",
            },
        }
        yield self._alert(
            "AttributionReportingDropped",
            # A short run that drops records pushes one sample, which increase() cannot see; the time of the last
            # drop can be read from that one sample.
            "time() - max(last_over_time(attribution_reporting_last_dropped_timestamp_seconds[1h])) < 3600",
            tier,
            _TICKET,
            "Operational records were dropped {{ $value | humanizeDuration }} ago; their history is incomplete.",
            "reporting-dropped",
            (),
        )
        # No check watches a pass whose installation, path and config the expectations do not list, so its failures
        # and silence would go unseen; a day of passes covers a daily schedule without firing for a week after a
        # check is removed from the expectations.
        yield self._alert(
            "AttributionUnexpectedReporter",
            "max by (installation, path, config) (time() - attribution:pass_last_finished:timestamp < 86400)"
            f" unless {_ON_CHECK} attribution:check_alerting",
            tier,
            _TICKET,
            "{{ $labels.installation }} reports passes of {{ $labels.config }}, which the expectations file does not"
            " list; no check watches them.",
            "unexpected-reporter",
            ("installation", "path", "config"),
        )
        # One restart is a rollout or a node move; three in an hour is a crash loop, which readiness can miss between
        # scrapes while each process starts and fails again.
        yield self._alert(
            "AttributionServiceRestarting",
            "attribution:service_restarts_last_hour >= 3",
            tier,
            _TICKET,
            "The Attribution Service{{ with $labels.service }} {{ . }}{{ end }}{{ with $labels.installation }} of"
            " {{ . }}{{ end }} restarted {{ $value }} times in the last hour.",
            "service-restarting",
            ("installation", "service"),
        )
        yield _with_unknown_checks(
            self._alert(
                "AttributionCollectorDown",
                'up{job="attribution-collector"} == 0 or absent(up{job="attribution-collector"})',
                tier,
                _PAGE,
                "The collector that forwards attribution metrics and records cannot be scraped.",
                "collector-down",
                (),
            ),
            fix="Restore the collector first (see the runbook)",
        )
        yield _with_unknown_checks(
            self._alert(
                "AttributionExportFailing",
                " or ".join(
                    f'label_replace(sum(increase({{__name__=~"otelcol_exporter_send_failed_{name}(_total)?"}}[15m])) > 0,'
                    f' "signal", "{signal}", "", "")'
                    for signal, name in _EXPORTED
                ),
                tier,
                _PAGE,
                "The collector failed to export {{ $labels.signal }} in the last 15 minutes.",
                "export-failing",
                ("signal",),
            ),
            'eq $labels.signal "metrics"',
            fix="Fix the collector's metric export first (see the runbook)",
        )
        for severity, match in ((_PAGE, "=~"), (_TICKET, "!~")):
            yield self._alert(
                "AttributionMonitoringDown",
                f'max by (monitoring_component) (up{{job="{MONITORING_JOB}",'
                f' monitoring_component{match}"{_MONITORING_PAGED}"}}) == 0',
                tier,
                severity,
                "{{ $labels.monitoring_component }} of the monitoring stack cannot be scraped.",
                "monitoring-down",
                ("monitoring_component",),
            )
        yield self._alert(
            "AttributionMonitoringConfigFailing",
            'sum by (job) (increase({__name__=~"(loki_)?prometheus_rule_evaluation_failures_total"}[15m])) > 0'
            ' or min by (job) ({__name__=~"prometheus_config_last_reload_successful'
            '|loki_ruler_config_last_reload_successful|alertmanager_config_last_reload_successful"}) == 0',
            tier,
            _PAGE,
            "{{ $labels.job }} failed to evaluate a rule or to load its rules or configuration; alerts that depend"
            " on it can stay silent.",
            "monitoring-config-failing",
            ("job",),
        )
        yield self._alert(
            "AttributionNotificationsFailing",
            "sum by (integration) (increase(alertmanager_notifications_failed_total[15m])) > 0",
            tier,
            _PAGE,
            "Alertmanager failed to deliver notifications through {{ $labels.integration }} in the last 15 minutes.",
            "notifications-failing",
            ("integration",),
        )
        yield {
            "alert": "AttributionWatchdog",
            "expr": "vector(1)",
            "labels": {"severity": "heartbeat"},
            "annotations": {
                "summary": "Always firing while rules evaluate and notifications flow; its absence at the heartbeat"
                " receiver means the alert path itself is down.",
                "runbook_url": f"{self._runbook_url}/watchdog.md",
                "dedup_key": "attribution:watchdog",
            },
        }

    # --- record alerts -----------------------------------------------------

    def _record_alerts(self, inst: Installation, tier: Tier) -> Iterator[dict[str, Any]]:
        window = f"{tier.window_seconds}s"
        records = f'{self._records} | json | installation_id="{inst.installation}"'
        for check in inst.checks:
            if check.alerts == "none":
                records += f" | {_not_check(check)}"
        static = {"installation": inst.installation, "owner": inst.owner}
        for routed, routing in _routes(records, inst.checks):
            yield from self._paged_record_alerts(inst, tier, routed, {**static, **routing})
        if inst.log_flood is not None:
            flood = inst.log_flood
            yield self._alert(
                "AttributionEvidenceLogFlood",
                f"topk(10, sum by ({flood.host_label}) (rate({flood.selector} [5m]))) * 60"
                f" > {flood.max_lines_per_minute}",
                tier,
                _TICKET,
                f"Host {{{{ $labels.{flood.host_label} }}}} writes {{{{ $value | humanize }}}} log lines a minute;"
                " evidence queries for its jobs can slow down or be cut off.",
                "evidence-log-flood",
                (flood.host_label,),
                static=static,
            )
        yield self._alert(
            "AttributionServiceProbeFailing",
            f'sum by (installation_id) (count_over_time({records} | kind="probe" | component="attribution_service"'
            f' | status=~"failed|unreachable" [{window}])) > 0',
            tier,
            _TICKET,
            "Passes of {{ $labels.installation_id }} could not reach a ready Attribution Service; this installation's"
            " own probe, not the Service's shared readiness, says so.",
            "service-probe-failing",
            ("installation_id",),
            static=static,
        )
        yield self._alert(
            "AttributionReadBackFailing",
            f'sum by (installation_id, destination) (count_over_time({records} | kind="delivery" | source="probe"'
            f' | status="failed" [{window}])) > 0',
            tier,
            _TICKET,
            "Acknowledged results could not be found in {{ $labels.destination }} of {{ $labels.installation_id }}.",
            "read-back-failing",
            ("installation_id", "destination"),
            static=static,
        )

    def _paged_record_alerts(
        self, inst: Installation, tier: Tier, records: str, labels: dict[str, str]
    ) -> Iterator[dict[str, Any]]:
        """The record alerts that page, over ``records`` of the checks that ``labels`` route."""
        window = f"{tier.window_seconds}s"
        summary = 'execution_context_id=""'
        if inst.required_sources:
            yield self._alert(
                "AttributionRequiredEvidenceFailing",
                f'sum by (installation_id, evidence_source) (count_over_time({records} | kind="evidence" | {summary}'
                f" | {_any_of('evidence_source', inst.required_sources)}"
                f' | status=~"collection_failed|unavailable|not_sent" [{window}])) > 0',
                tier,
                _PAGE,
                "Required evidence {{ $labels.evidence_source }} of {{ $labels.installation_id }} could not be"
                " collected or sent.",
                "required-evidence-failing",
                ("installation_id", "evidence_source"),
                static=labels,
            )
        if inst.required_outputs:
            yield self._alert(
                "AttributionRequiredOutputFailing",
                f'sum by (installation_id, destination) (count_over_time({records} | kind="delivery" | source="report"'
                f" | {summary} | {_any_of('destination', inst.required_outputs)}"
                f' | status=~"failed|uncertain" [{window}])) > 0',
                tier,
                _PAGE,
                "Results did not reach required output {{ $labels.destination }} of {{ $labels.installation_id }}.",
                "required-output-failing",
                ("installation_id", "destination"),
                static=labels,
            )
        if inst.min_completeness is not None:
            yield self._alert(
                "AttributionCompletenessDrop",
                f"{coverage(records, window)} < {inst.min_completeness}",
                tier,
                _PAGE,
                "Only {{ $value | humanizePercentage }} of the executions of {{ $labels.config }} on"
                " {{ $labels.installation_id }} started in the last window were attributed, each counted once however"
                " often it was retried.",
                "completeness-drop",
                ("installation_id", "config"),
                static=labels,
            )

    # --- helpers -----------------------------------------------------------

    def _alert(
        self,
        name: str,
        expr: str,
        tier: Tier,
        severity: str,
        summary: str,
        runbook: str,
        dedup: tuple[str, ...],
        static: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        key = ":".join(["attribution", *(f"{{{{ $labels.{label} }}}}" for label in dedup), runbook])
        return {
            "alert": name,
            "expr": expr,
            "for": f"{tier.for_seconds}s",
            "labels": {"severity": severity, **(static or {})},
            "annotations": {
                "summary": summary,
                "runbook_url": f"{self._runbook_url}/{runbook}.md",
                "dedup_key": key,
            },
        }

    def _tiers_in_use(self) -> Iterator[tuple[str, Tier]]:
        used = sorted({inst.tier for inst in self._expectations.installations})
        for name in used:
            yield name, self._expectations.tiers[name]

    def _active(self, tier_name: str) -> Iterable[Installation]:
        return (i for i in self._expectations.installations if i.tier == tier_name and not i.retired)


_SERVICE_READY = '{__name__=~"nvidia_attribution_service_ready(_ratio)?", '
# A Service that several installations share may be scraped by its name alone, without an installation label; these
# read it for each installation whose expectations name that Service.
_SHARED_SERVICE_UP = (
    "label_replace(attribution:installation_service * on(service) group_left()"
    ' max by (service) (up{component="attribution_service", service!=""}), "component", "attribution_service", "", "")'
)
# Each installation's Service target that its shared Service runs; matched on the version, as a Service can report
# two versions during a rollout.
_SHARED_SERVICE_ON_TARGET = (
    '(attribution:target_version{component="attribution_service"} * on(installation) group_left(service)'
    " attribution:installation_service and on(service, version)"
    ' {__name__=~"nvidia_attribution_service_version_info(_ratio)?", service!=""})'
)
NOT_CONFIGURED = "not_configured"
NOT_APPLICABLE = "not_applicable"


def _features(inst: Installation) -> Iterator[tuple[str, str]]:
    """Each optional feature and component check of an installation: configured, not_configured or not_applicable.

    An optional feature that the installation leaves off is not configured, so its panels and alerts stay empty
    without reading as a failure; a component it does not run, and everything of a retired installation, is not
    applicable.
    """
    optional = {
        "kafka": inst.kafka is not None,
        "required_outputs": bool(inst.required_outputs),
        "required_evidence": bool(inst.required_sources),
        "version_targets": bool(inst.target_versions),
        "latency_objective": inst.latency_slo_seconds is not None,
        "evidence_delay": inst.evidence_delay_seconds is not None,
        "completeness": inst.min_completeness is not None,
        "log_flood": inst.log_flood is not None,
        "shared_service": inst.service is not None,
    }
    for feature, on in optional.items():
        yield feature, NOT_APPLICABLE if inst.retired else ("configured" if on else NOT_CONFIGURED)
    for component in ("attribution_service", "kubernetes_daemon"):
        yield component, NOT_APPLICABLE if inst.retired or component not in inst.components else "configured"


def _scheduled_freshness_seconds(inst: Installation) -> int | None:
    """How long a scheduled pass's last Kafka lag still counts: the longest deadline of its scheduled checks.

    None when a check runs continuously, whose consumer keeps reporting so only a fresh sample counts, or when no
    scheduled check has a deadline that bounds it.
    """
    if any(check.schedule == "continuous" for check in inst.checks):
        return None
    deadlines = [c.deadline_seconds for c in inst.checks if c.schedule == "scheduled" and c.deadline_seconds]
    return max(deadlines, default=None)


def latency_beyond_delay(window: str, match: str = "") -> str:
    """The 95th percentile delay from job end to output, less the evidence delay each installation expects (none: 0)."""
    return (
        f"(histogram_quantile(0.95, sum by (installation, le) (rate(attribution_latency_seconds_bucket{{{match}}}"
        f"[{window}]))) - on(installation) max by (installation) (attribution:evidence_delay_seconds"
        " or attribution:expected_installation * 0))"
    )


def coverage(records: str, window: str) -> str:
    """LogQL: the share of executions started in ``window`` that were attributed, by installation and config.

    Each execution attempt counts once however often a pass retried it, so retries and re-attribution never
    inflate it. An execution attributed in ``window`` but started before it counts in neither part, so it cannot
    hide a failure among those started in it. Without a started execution there is no result: coverage is unknown,
    not 100%.
    """

    def per_config(executions: str) -> str:
        return f"count by (installation_id, config) ({executions})"

    started = _attempts(f'{records} | kind="context_started"', window)
    attributed = _attempts(f'{records} | kind="context_finished" | status="attributed"', window)
    return f"({per_config(f'{attributed} and {started}')} or {per_config(started)} * 0) / {per_config(started)}"


def unfinished_executions(records: str, window: str) -> str:
    """LogQL: each execution attempt started in ``window`` that has no ``context_finished`` record in it yet.

    One series per attempt, by installation and config: an attempt still running, or one whose pass was killed or
    lost its records. A retry is its own attempt, so it stays listed after the attempt before it finished.
    """
    started = _attempts(f'{records} | kind="context_started"', window)
    finished = _attempts(f'{records} | kind="context_finished"', window)
    return f"({started} unless {finished})"


def _attempts(selector: str, window: str) -> str:
    """LogQL: one series for each execution attempt with a record in ``window``, however many it has."""
    return (
        "count by (installation_id, config, execution_context_id, execution_attempt_id)"
        f" (count_over_time({selector} [{window}]))"
    )


# The stall clock: the later of the last finished execution and the start of the running pass. Until a pass finishes
# its first execution its own progress gauge has no value, so a pass whose first execution hangs is still timed.
_PROGRESS_SINCE = (
    'max by (installation, path, config) (label_replace(attribution_last_progress_timestamp_seconds, "since", "progress",'
    ' "", "") or label_replace(attribution:pass_last_start:timestamp, "since", "start", "", ""))'
)
_ON_CHECK = "on(installation, path, config)"
_UNKNOWN_CHECKS = (
    "{{ with query `count(attribution:unknown_check)` }}{{ if . }}{{ . | first | value }}{{ else }}0{{ end }}{{ end }}"
    ' checks are unknown; {{ with query `count(attribution:unknown_check{deadline="passed"})` }}{{ if . }}'
    "{{ . | first | value }}{{ else }}0{{ end }}{{ end }} of them are past their reporting deadline by their last"
    " report and show as not reporting once metrics arrive again, unless newer reports come with them."
)
# Up to ten checks of each kind, by name: those already late, then those on time, the soonest due first.
_CHECK_NAME = (
    "{{ $c.Labels.installation }}{{ with $c.Labels.path }}/{{ . }}{{ end }}/{{ $c.Labels.config }}"
    '{{ if eq $c.Labels.last_result "none" }} (no pass yet{{ else }} (last pass {{ $c.Labels.last_result }}{{ end }}'
)
_UNKNOWN_NAMES = (
    '{{ with query `sort_desc(topk(10, attribution:unknown_check{deadline="passed"}))` }} Late:'
    "{{ range $i, $c := . }}{{ if $i }},{{ end }} " + _CHECK_NAME + "{{ if gt $c.Value 1e300 }}, never reported)"
    "{{ else }}, reported {{ $c.Value | humanizeDuration }} ago){{ end }}{{ end }}.{{ end }}"
    "{{ with query `sort(bottomk(10, attribution:unknown_check_deadline_in_seconds >= 0))` }} Due:"
    "{{ range $i, $c := . }}{{ if $i }},{{ end }} " + _CHECK_NAME + ", late in {{ $c.Value | humanizeDuration }})"
    "{{ end }}.{{ end }}"
    "{{ with query `count(attribution:unknown_check) - 20 > 0` }} And up to {{ . | first | value }} more.{{ end }}"
)


def _with_unknown_checks(alert: dict[str, Any], when: str = "", *, fix: str) -> dict[str, Any]:
    """Add the checks the outage leaves unknown to a monitoring-path alert: how many, how many are already late,
    which ones with their last result and time to their deadline, and what to do first.

    ``when`` is a template condition for alerts that only sometimes leave checks unknown; ``fix`` is the first step.
    """
    unknown = (
        f"{_UNKNOWN_CHECKS}{_UNKNOWN_NAMES} {fix}: nothing is known to be wrong with these checks; they are unknown"
        " because their reports cannot be read."
    )
    text = f"{{{{ if {when} }}}}{unknown}{{{{ end }}}}" if when else unknown
    alert["annotations"]["description"] = text
    return alert


_LAST_JUDGED = f"last_over_time(attribution:report_last_judged:timestamp[{LOOKBACK}])"
# When each build of the Blueprint last reported: the later of the end of the latest 5-minute step in which it
# reported and the time of its current sample. Each step reads the range since the previous one, which ignores
# staleness markers, so a sample that goes stale between two steps still counts. The current sample covers a build
# that started reporting after the last step, which the steps do not show yet.
_BUILD_INFO = _INFO_METRIC.format(name="attribution_build_info")
_BUILD_SEEN = (
    "max by (installation, component, version) (label_replace(max_over_time(timestamp(max by"
    f" (installation, component, version) (last_over_time({_BUILD_INFO}[5m])))[{LOOKBACK}:5m]),"
    ' "seen", "step", "", "") or label_replace(timestamp(' + _BUILD_INFO + '), "seen", "now", "", ""))'
)


def _unknown_check_rules() -> Iterator[dict[str, Any]]:
    """Each unknown check, valued by the seconds since its last report (+Inf when it never reported).

    Labels say why it is unknown (``reason``, collector_down before metric_export_failing), the state it had
    before the monitoring path failed (``last_known``: current, not_reporting or none), the status of its last
    finished pass (``last_result``, or none), and whether its last
    report is already past its deadline (``deadline``: passed, not_passed or none), in which case the check
    shows as not reporting as soon as the path recovers, unless newer reports arrive with it.
    """
    age = (
        "((max by (installation, path, config) (time() - attribution:pass_last_report:timestamp)"
        " or max by (installation, path, config) (attribution:expected_stall_seconds * 0 + Inf))"
        f' and {_ON_CHECK} attribution:report_state{{state="unknown"}})'
    )
    deadline = f"{_ON_CHECK} attribution:expected_pass_deadline_seconds"
    reason = (
        'attribution:monitoring_path_failing{reason="collector_down"}'
        ' or on() attribution:monitoring_path_failing{reason="metric_export_failing"}'
    )
    detail = (
        f" + {_ON_CHECK} group_left(last_known) (attribution:report_last_known_state * 0)"
        f" + {_ON_CHECK} group_left(last_result) (attribution:pass_last_result * 0)"
        f" + on() group_left(reason) (({reason}) * 0)"
    )
    yield {
        "record": "attribution:unknown_check_deadline_in_seconds",
        "expr": "((max by (installation, path, config) (attribution:expected_pass_deadline_seconds)"
        f" - {_ON_CHECK} (time() - attribution:pass_last_report:timestamp))"
        f' and {_ON_CHECK} attribution:report_state{{state="unknown"}})'
        f" + {_ON_CHECK} group_left(last_result) (attribution:pass_last_result * 0)",
    }
    for label, judged in (
        ("passed", f"{age} > {deadline}"),
        ("not_passed", f"{age} <= {deadline}"),
        ("none", f"{age} unless {deadline}"),
    ):
        yield {
            "record": "attribution:unknown_check",
            "expr": f"(({judged}){detail})",
            "labels": {"deadline": label},
        }


# State derived from the metrics, shared by every alert and dashboard.
_STATE_RULES_RAW: list[dict[str, Any]] = [
    {
        "record": "attribution:pass_last_finished:timestamp",
        "expr": "max by (installation, path, config, status) "
        f"(last_over_time(attribution_pass_last_finished_timestamp_seconds[{LOOKBACK}]))",
    },
    # A skipped configuration never ran, because an earlier one in the same invocation failed, so it is no report:
    # a check whose passes are all skipped becomes not reporting once its deadline passes.
    {
        "record": "attribution:pass_last_report:timestamp",
        "expr": 'max by (installation, path, config) (attribution:pass_last_finished:timestamp{status!="skipped"})',
    },
    {
        "record": "attribution:pass_last_success:timestamp",
        "expr": 'max by (installation, path, config) (attribution:pass_last_finished:timestamp{status=~"succeeded|no_work"})',
    },
    {
        "record": "attribution:pass_last_failure:timestamp",
        "expr": 'max by (installation, path, config) (attribution:pass_last_finished:timestamp{status=~"failed|partial"})',
    },
    {
        "record": "attribution:discovery_lag_seconds",
        "expr": "time() - max by (installation, path, config) "
        f"(last_over_time(attribution_discovery_watermark_timestamp_seconds[{LOOKBACK}]))",
    },
    # Progress labels: shown beside health, never instead of it. Each series is 1 while its state holds.
    {
        "record": "attribution:progress_state",
        "expr": 'max by (installation, path, config) (attribution:pass_last_finished:timestamp{status="no_work"})'
        " >= on(installation, path, config) attribution:pass_last_report:timestamp",
        "labels": {"state": "idle"},
    },
    {
        "record": "attribution:progress_state",
        "expr": "attribution:discovery_lag_seconds > on(installation, path, config)"
        " attribution:expected_catch_up_seconds",
        "labels": {"state": "catching_up"},
    },
    {
        "record": "attribution:progress_state",
        "expr": "attribution:discovery_lag_seconds <= on(installation, path, config)"
        " attribution:expected_catch_up_seconds",
        "labels": {"state": "current"},
    },
    {
        "record": "attribution:progress_state",
        "expr": "(attribution_contexts_pending > 0) and on(installation, path, config)"
        f" ((time() - {_PROGRESS_SINCE}) > on(installation, path, config)"
        " attribution:expected_stall_seconds)",
        "labels": {"state": "stalled"},
    },
    {
        "record": "attribution:progress_state",
        "expr": "(attribution:pass_last_success:timestamp > on(installation, path, config)"
        " attribution:pass_last_failure:timestamp) and on(installation, path, config)"
        ' (attribution:progress_state{state="catching_up"} or (attribution_contexts_pending > 0))',
        "labels": {"state": "recovering"},
    },
    # The oldest job the running pass still has to finish; across passes, discovery lag covers what waits.
    {
        "record": "attribution:oldest_pending_age_seconds",
        "expr": "time() - max by (installation, path, config)"
        " (attribution_contexts_oldest_pending_end_timestamp_seconds > 0)",
    },
    # Checks whose alerts do not reach anyone now, and why; Alertmanager silences are on the Overview beside them.
    {
        "record": "attribution:muted_check",
        "expr": 'max by (installation, path, config) (attribution:check_alerting{alerts="none"})',
        "labels": {"reason": "alerts_none"},
    },
    {
        "record": "attribution:muted_check",
        "expr": "max by (installation, path, config) (attribution:expected_stall_seconds)"
        " and on(installation) attribution:maintenance",
        "labels": {"reason": "maintenance"},
    },
    {
        "record": "attribution:muted_check",
        "expr": "max by (installation, path, config) (attribution:expected_stall_seconds)"
        " and on(installation) attribution:retired",
        "labels": {"reason": "retired"},
    },
    # A pass runs while it started later than it last finished. A killed pass keeps running here until the next
    # pass starts and finishes, so a hang and a kill both show.
    {
        "record": "attribution:pass_last_start:timestamp",
        "expr": "max by (installation, path, config) "
        f"(last_over_time(attribution_pass_last_started_timestamp_seconds[{LOOKBACK}]))",
    },
    {
        "record": "attribution:pass_running_seconds",
        "expr": "(time() - attribution:pass_last_start:timestamp) and on(installation, path, config)"
        " ((attribution:pass_last_start:timestamp > on(installation, path, config)"
        " attribution:pass_last_report:timestamp)"
        " or (attribution:pass_last_start:timestamp unless on(installation, path, config)"
        " attribution:pass_last_report:timestamp))",
    },
    {
        "record": "attribution:current_stage",
        "expr": "max by (installation, path, config, stage) (attribution_contexts_in_stage > 0)"
        " and on(installation, path, config) attribution:pass_running_seconds",
    },
    # The monitoring path: while metrics cannot arrive, no check's freshness can be judged.
    {
        "record": "attribution:monitoring_path_failing",
        "expr": 'max(up{job="attribution-collector"} == 0) or absent(up{job="attribution-collector"})',
        "labels": {"reason": "collector_down"},
    },
    {
        "record": "attribution:monitoring_path_failing",
        "expr": 'sum(increase({__name__=~"otelcol_exporter_send_failed_metric_points(_total)?"}[15m])) > 0',
        "labels": {"reason": "metric_export_failing"},
    },
    # Reporting state of each check: unknown while the monitoring path fails (the last report is kept, not
    # judged), not_reporting past its deadline, otherwise current.
    {
        "record": "attribution:report_state",
        "expr": "attribution:expected_stall_seconds and on() attribution:monitoring_path_failing",
        "labels": {"state": "unknown"},
    },
    {
        "record": "attribution:report_state",
        "expr": "((time() - attribution:pass_last_report:timestamp) > on(installation, path, config)"
        " attribution:expected_pass_deadline_seconds"
        " or (attribution:expected_pass_deadline_seconds unless on(installation, path, config)"
        " attribution:pass_last_report:timestamp)) unless on() attribution:monitoring_path_failing",
        "labels": {"state": "not_reporting"},
    },
    {
        "record": "attribution:report_state",
        # Not every state: this rule's own series from the previous evaluation would drop the check every other time.
        "expr": "attribution:expected_stall_seconds unless on(installation, path, config)"
        ' attribution:report_state{state=~"unknown|not_reporting"}',
        "labels": {"state": "current"},
    },
    # What is known about an unknown check. The time each judged state was last seen is kept, so the state a
    # check had before the monitoring path failed stays readable during the outage.
    # The status of each check's latest finished pass, or none; read from the lookback, so it stays during an outage.
    {
        "record": "attribution:pass_last_result",
        "expr": "max by (installation, path, config, last_result) (topk by (installation, path, config) (1,"
        " label_replace(attribution:pass_last_finished:timestamp"
        f" == {_ON_CHECK} group_left() attribution:pass_last_report:timestamp,"
        ' "last_result", "$1", "status", "(.*)"))) * 0 + 1'
        f" or {_ON_CHECK} label_replace(max by (installation, path, config) (attribution:expected_stall_seconds)"
        ' * 0 + 1, "last_result", "none", "", "")',
    },
    {
        "record": "attribution:report_last_judged:timestamp",
        "expr": 'attribution:report_state{state!="unknown"} * 0 + time()',
    },
    {
        "record": "attribution:report_last_known_state",
        "expr": f"max by (installation, path, config, last_known) (label_replace({_LAST_JUDGED}"
        f" == {_ON_CHECK} group_left() max by (installation, path, config) ({_LAST_JUDGED}),"
        ' "last_known", "$1", "state", "(.*)"))'
        # An outage longer than the lookback keeps the state from before it rather than forgetting it.
        f" or {_ON_CHECK} (attribution:report_last_known_state and {_ON_CHECK} attribution:expected_stall_seconds)"
        f" or {_ON_CHECK} label_replace(max by (installation, path, config) (attribution:expected_stall_seconds),"
        ' "last_known", "none", "", "")',
    },
    {
        "record": "attribution:monitoring_path_ok:timestamp",
        "expr": "vector(time()) unless on() attribution:monitoring_path_failing",
    },
    {
        "record": "attribution:monitoring_path_unknown_seconds",
        "expr": f"(time() - last_over_time(attribution:monitoring_path_ok:timestamp[{LOOKBACK}]))"
        " and on() attribution:monitoring_path_failing",
    },
    *_unknown_check_rules(),
    # Each restart of an Attribution Service process gives it a new start time, which the Prometheus client exports.
    # A pod rescheduled with a new address is a new series and counts no restart.
    {
        "record": "attribution:service_restarts_last_hour",
        "expr": "sum by (installation, service)"
        ' (changes(process_start_time_seconds{component="attribution_service"}[1h]))',
    },
    # Short runs leave the build of the last run visible for the lookback, but only the most recently seen
    # version of each installation's component runs; a replaced version must not satisfy its target.
    {
        "record": "attribution:running_version",
        "expr": f"max by (installation, component, version) ({_BUILD_SEEN} == on(installation, component)"
        f" group_left() max by (installation, component) ({_BUILD_SEEN})) * 0 + 1"
        " or max by (installation, component, version) (label_replace("
        + _INFO_METRIC.format(name="nvidia_attribution_service_version_info")
        + ', "component", "attribution_service", "", ""))',
    },
]


def _one(rule: dict[str, Any]) -> dict[str, Any]:
    """Make a filtering expression read 1 for every series it keeps, as a state series should."""
    return {**rule, "expr": f"({rule['expr']}) * 0 + 1"}


def _series(record: str, value: int, labels: dict[str, str]) -> dict[str, Any]:
    return {"record": record, "expr": f"vector({value})", "labels": dict(labels)}


def _opt(key: str, value: str | None) -> dict[str, str]:
    return {} if value is None else {key: value}


def _not_check(check: Check) -> str:
    """A LogQL label filter that drops the records of one check. Records omit an unset path, which equals ""."""
    return f'(config!="{check.config}" or path!="{check.path or ""}")'


def _routes(records: str, checks: Iterable[Check]) -> Iterator[tuple[str, dict[str, str]]]:
    """Split records by how their paged alerts reach people: checks that page, then checks set to ``alerts: ticket``.

    Alerts on the ticket checks' records carry ``alerts="ticket"``, which Alertmanager routes to tickets, as it does
    for the metric alerts of those checks.
    """
    ticket = [check for check in checks if check.alerts == _TICKET]
    yield records + "".join(f" | {_not_check(check)}" for check in ticket), {}
    if ticket:
        matches = " or ".join(f'(config="{check.config}" and path="{check.path or ""}")' for check in ticket)
        yield f"{records} | ({matches})", {"alerts": _TICKET}


def _any_of(label: str, names: Iterable[str]) -> str:
    """A LogQL label filter that matches any of ``names`` literally; a regex would read a '.' in a name as any
    character, so an optional output or source of a similar name would match."""
    return "(" + " or ".join(f'{label}="{name}"' for name in names) + ")"


def _check_labels(check: Check) -> dict[str, str]:
    return {"config": check.config, **_opt("path", check.path)}


_STATE_SERIES = {
    "attribution:progress_state",
    "attribution:report_state",
    "attribution:monitoring_path_failing",
    "attribution:report_last_known_state",
    "attribution:muted_check",
}
_STATE_RULES: list[dict[str, Any]] = [
    _one(rule) if rule["record"] in _STATE_SERIES else rule for rule in _STATE_RULES_RAW
]
