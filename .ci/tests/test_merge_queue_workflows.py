# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Check that required workflows support GitHub merge queues."""

from pathlib import Path

import pytest
import yaml

WORKFLOWS = Path(__file__).resolve().parents[2] / ".github" / "workflows"


@pytest.mark.parametrize("filename", ["tests.yml", "pr-title.yml"])
def test_required_workflow_runs_on_merge_group(filename: str) -> None:
    """Require queue checks without branch or path filters.

    Args:
        filename: Workflow that supplies required status checks.
    """
    workflow = yaml.load((WORKFLOWS / filename).read_text(), Loader=yaml.BaseLoader)
    assert workflow["on"]["merge_group"] == {"types": ["checks_requested"]}


def test_title_action_only_runs_for_pull_request_target() -> None:
    """Keep the required job on queue runs without calling the PR-only action."""
    workflow = yaml.load(
        (WORKFLOWS / "pr-title.yml").read_text(), Loader=yaml.BaseLoader
    )
    job = workflow["jobs"]["conventional-commits"]
    assert "if" not in job
    assert job["name"] == "conventional-commits"
    assert job["steps"][0]["if"] == "github.event_name == 'pull_request_target'"
    assert workflow["on"]["pull_request_target"]["types"] == [
        "opened",
        "edited",
        "synchronize",
        "reopened",
    ]


def test_tests_workflow_excludes_merge_queue_branches_from_push() -> None:
    """Prevent duplicate push runs from cancelling merge_group runs."""
    workflow = yaml.load((WORKFLOWS / "tests.yml").read_text(), Loader=yaml.BaseLoader)
    branches = workflow["on"]["push"]["branches"]
    assert branches == ["**", "!gh-readonly-queue/**"]
