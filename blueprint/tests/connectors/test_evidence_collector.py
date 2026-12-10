# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import pytest

from attribution_blueprint.connectors.auth import TokenAuth
from attribution_blueprint.connectors.logs.kubectl_logs import KubectlLogsConnector
from attribution_blueprint.connectors.logs.local_file import LocalFileLogConnector
from attribution_blueprint.connectors.logs.loki import LokiConnector
from attribution_blueprint.connectors.logs.victorialogs import VictoriaLogsConnector
from attribution_blueprint.connectors.metrics.promql import PromQLMetricsConnector
from attribution_blueprint.types import Source


def _loki(templates: list[str]) -> LokiConnector:
    return LokiConnector(
        endpoint="https://loki.example",
        auth=TokenAuth("tok"),
        source=Source.APPLOG,
        query_kwargs={},
        templates={Source.APPLOG: templates},
    )


@pytest.mark.parametrize(
    ("build", "not_queried"),
    [
        pytest.param(KubectlLogsConnector, False, id="kubectl_logs"),
        pytest.param(lambda: LocalFileLogConnector(log_path_templates=["{std_out}"]), False, id="local_file"),
        pytest.param(lambda: _loki(['{{job="{job_id}"}}']), False, id="loki"),
        pytest.param(lambda: _loki([]), True, id="loki-without-templates"),
        pytest.param(
            lambda: VictoriaLogsConnector(
                endpoint="http://logs.example", source=Source.SYSLOG, templates={Source.SYSLOG: []}
            ),
            True,
            id="victorialogs-without-templates",
        ),
        pytest.param(lambda: PromQLMetricsConnector(endpoint="http://prom.example", cluster="c"), False, id="promql"),
    ],
)
def test_each_evidence_collector_has_the_protocol_attributes_before_its_first_collect(build, not_queried):
    collector = build()

    assert (collector.not_queried, collector.truncated, collector.first_failure) == (not_queried, False, None)
