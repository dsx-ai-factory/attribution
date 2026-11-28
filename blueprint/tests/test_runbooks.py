# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Check that every alert links a runbook that exists and follows the runbook structure."""

import re
from pathlib import Path

import pytest

from attribution_blueprint.monitoring import Expectations, RuleRenderer
from tests.test_monitoring import EXAMPLE

RUNBOOKS = Path(__file__).parents[1] / "deploy" / "observability" / "runbooks"
HEADINGS = [
    "## What the alert means",
    "## Parameters",
    "## Steps",
    "## Confirm recovery",
    "## Maintenance and retired installations",
]


def _alerts() -> dict[str, str]:
    renderer = RuleRenderer(Expectations.load(EXAMPLE), "https://runbooks.example")
    rules = [r for doc in (renderer.prometheus(), renderer.loki()) for g in doc["groups"] for r in g["rules"]]
    return {r["alert"]: r["annotations"]["runbook_url"].rsplit("/", 1)[1] for r in rules if "alert" in r}


@pytest.mark.parametrize(("alert", "runbook"), sorted(_alerts().items()))
def test_every_alert_has_a_runbook_with_the_standard_sections(alert, runbook):
    text = (RUNBOOKS / runbook).read_text()
    assert text.splitlines()[0] == f"# Alert: {alert}"
    assert re.search(r"\*\*Severity: (page|ticket|info|heartbeat)\*\*", text)
    positions = [text.index(heading) for heading in HEADINGS]
    assert positions == sorted(positions), runbook


def test_the_index_lists_every_alert_and_only_existing_runbooks():
    index = (RUNBOOKS / "README.md").read_text()
    for alert, runbook in _alerts().items():
        assert alert in index and f"({runbook})" in index, alert
    for link in re.findall(r"\]\(([a-z-]+\.md)\)", index):
        assert (RUNBOOKS / link).exists(), link


def test_runbooks_use_the_documentation_style():
    for path in RUNBOOKS.glob("*.md"):
        text = path.read_text()
        assert not re.search(r"\b(see|can't|don't|doesn't|isn't|won't)\b", text, re.IGNORECASE), path.name
