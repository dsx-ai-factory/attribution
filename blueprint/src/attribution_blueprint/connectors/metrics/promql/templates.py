# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from attribution_blueprint.connectors.metrics.promql.link_state import (
    CARRIER_DOWN_METRIC,
    INFINIBAND_LINK_DOWN_METRIC,
    link_state_template,
)
from attribution_blueprint.connectors.metrics.promql.raw_samples import RawSampleTemplate
from attribution_blueprint.types import Source

# Bundled PromQL templates per Source. The connector substitutes {name}, {cluster}, {nodes}, {node_label}, and
# {cluster_label} at render time.
# {nodes} resolves to an RE2-escaped alternation of the ExecutionContext's hostnames,
# suitable for use in a backtick raw string on the right-hand side of =~.
#
# PromQL uses {} for label selectors, which collides with str.format() field
# syntax — literal { and } must be doubled in templates. Substitution
# placeholders stay as single braces.
#
# Drift caveat: the thresholds here exist in two places conceptually.
# Service-side attribution rules also carry per-metric thresholds. If a
# Service-side threshold changes and these templates are not updated, the
# connector will filter at the old threshold and the Service will see fewer
# (or more) data points than expected. Keep template thresholds aligned with
# the Service-side rule set.


def node_metrics_templates(*, filter_by_cluster: bool = True) -> dict[str, str | RawSampleTemplate]:
    """Build the bundled NODE_METRICS templates with or without a cluster label selector."""
    if filter_by_cluster:
        selector = '{name}{{{cluster_label}="{cluster}", {node_label}=~`{nodes}`}}'
        up_group = "{node_label}"
    else:
        selector = "{name}{{{node_label}=~`{nodes}`}}"
        up_group = "{node_label}, {cluster_label}"
    return {
        INFINIBAND_LINK_DOWN_METRIC: link_state_template(selector),
        # attribution_lib node_metrics_rules treats this as the second
        # LINK_DOWN_EAST_WEST signal alongside node_infiniband_link_downed_total;
        # without this template the carrier-down symptom path never fires.
        CARRIER_DOWN_METRIC: link_state_template(selector),
        # increase() is correct for counters; delta() returns wrong values when
        # scrape intervals are uneven (Prometheus docs warn against delta on
        # counters).
        "ib_roce_adp_retrans": f"increase({selector}[10m]) > 50",
        "up": f"max by ({up_group}) ({selector}) == 0",
    }


TEMPLATES: dict[Source, dict[str, str | RawSampleTemplate]] = {
    Source.NODE_METRICS: node_metrics_templates(filter_by_cluster=True),
}


def bundled_templates(source: Source, *, filter_by_cluster: bool = True) -> dict[str, str | RawSampleTemplate] | None:
    """Return bundled templates for ``source``, optionally omitting the cluster selector."""
    if source == Source.NODE_METRICS and not filter_by_cluster:
        return node_metrics_templates(filter_by_cluster=False)
    return TEMPLATES.get(source)
