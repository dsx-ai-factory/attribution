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
_NODE_SELECTOR = '{name}{{{cluster_label}="{cluster}", {node_label}=~`{nodes}`}}'

TEMPLATES: dict[Source, dict[str, str | RawSampleTemplate]] = {
    Source.NODE_METRICS: {
        INFINIBAND_LINK_DOWN_METRIC: link_state_template(_NODE_SELECTOR, metric=INFINIBAND_LINK_DOWN_METRIC),
        # attribution_lib node_metrics_rules treats this as the second
        # LINK_DOWN_EAST_WEST signal alongside node_infiniband_link_downed_total;
        # without this template the carrier-down symptom path never fires.
        CARRIER_DOWN_METRIC: link_state_template(_NODE_SELECTOR, metric=CARRIER_DOWN_METRIC),
        # increase() is correct for counters; delta() returns wrong values when
        # scrape intervals are uneven (Prometheus docs warn against delta on
        # counters).
        "ib_roce_adp_retrans": ('increase({name}{{{cluster_label}="{cluster}", {node_label}=~`{nodes}`}}[10m]) > 50'),
        "up": ('max by ({node_label}) ({name}{{{cluster_label}="{cluster}", {node_label}=~`{nodes}`}}) == 0'),
    },
}
