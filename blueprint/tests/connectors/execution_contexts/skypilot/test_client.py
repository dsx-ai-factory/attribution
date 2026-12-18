# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Exercise discovery with synthetic, decoded API responses."""

from datetime import UTC, datetime
from unittest.mock import Mock, call

import pytest

from attribution_blueprint.connectors.execution_contexts.skypilot import SkyPilotClient

WORKSPACES = {"ws-a": {"name": "research"}, "ws-b": {"name": "research-other"}}
TASK = {"job_id": 42, "task_id": 0, "workspace": "ws-a", "region": "test", "end_at": None}
EVENTS = [
    {"timestamp": 1001, "new_status": "FAILED", "task_id": 0, "code": "USER_JOB_FAILURE"},
    {"timestamp": 1000, "new_status": "RUNNING", "task_id": 0},
    {"timestamp": 999, "new_status": "RECOVERING", "task_id": 0},
    {"timestamp": 1, "new_status": "RUNNING", "task_id": 0},
]
START = datetime.fromtimestamp(999, UTC)
END = datetime.fromtimestamp(1001, UTC)


def client(request):
    return SkyPilotClient(workspace="research", region="test", request=request)


def test_id_discovery_checks_workspace_region_and_job_then_fetches_one_full_history():
    rows = [TASK, dict(TASK, task_id=1, region="other"), dict(TASK, job_id=43, workspace="ws-b"), dict(TASK, job_id=44)]
    request = Mock(side_effect=[WORKSPACES, (rows, 3, {}, 0), EVENTS + [dict(EVENTS[0], task_id=1)]])
    (history,) = client(request).histories(ids=["42", "42", "43"])
    assert request.call_args_list[0] == call("/workspaces", None)
    path, body = request.call_args_list[1].args
    assert path == "/jobs/queue/v2"
    assert body["job_ids"] == [42, 43]
    assert body["refresh"] is False
    assert body["skip_finished"] is False
    assert body["infra_match"] == "k8s/test"
    assert request.call_args_list[2:] == [call("/jobs/events", {"job_id": 42, "limit": None})]
    assert history.job_id == 42
    assert history.task_ids == {0}
    assert history.events == tuple(EVENTS)
    assert not history.missing_tasks


def test_window_includes_earlier_submissions_and_pages_candidates():
    request = Mock(
        side_effect=[
            WORKSPACES,
            ([dict(TASK, job_id=41, end_at=10)], 2),
            ([dict(TASK, end_at=980)], 2),
            EVENTS,
        ]
    )
    (history,) = client(request).histories(window=(START, END))
    assert history.job_id == 42
    assert history.events == tuple(EVENTS)
    assert request.call_args_list[1].args[1]["submitted_before"] == END.timestamp()
    assert "submitted_after" not in request.call_args_list[1].args[1]
    assert request.call_args_list[2].args[1]["page"] == 2
    assert request.call_args_list[-1] == call("/jobs/events", {"job_id": 42, "limit": None})


@pytest.mark.parametrize("last_page", [([], 2), ([TASK], 2), ([], 1)], ids=["empty", "duplicate", "changed-total"])
def test_unstable_pagination_cannot_look_like_success(last_page):
    source = client(Mock(side_effect=[WORKSPACES, ([TASK], 2), last_page]))
    with pytest.raises(RuntimeError):
        list(source.histories(window=(START, END)))


def test_workspace_name_must_resolve_exactly_once():
    source = client(Mock(return_value={"ws-b": {"name": "research-other"}}))
    with pytest.raises(ValueError, match="workspace"):
        list(source.histories(ids=["42"]))


def test_multiple_tasks_share_one_history_and_report_missing_events():
    request = Mock(side_effect=[WORKSPACES, ([TASK, dict(TASK, task_id=2)], 1), EVENTS])
    (history,) = client(request).histories(ids=["42"])
    assert history.task_ids == {0, 2}
    assert history.missing_tasks == {2}
    assert request.call_count == 3


def test_invalid_or_empty_selectors_never_scan_the_queue():
    request = Mock()
    source = client(request)
    assert list(source.histories(ids=[])) == []
    for kwargs in [
        {},
        {"window": ()},
        {"ids": ["bad"]},
        {"window": (END, START)},
        {"ids": ["42"], "window": (START, END)},
    ]:
        with pytest.raises(ValueError):
            list(source.histories(**kwargs))
    request.assert_not_called()


def test_sdk_resolves_authenticated_requests_and_rejects_http_errors(monkeypatch):
    import sys
    from types import ModuleType

    sky = ModuleType("sky")
    server = ModuleType("sky.server")
    server.common = Mock()
    server.common.make_authenticated_request.side_effect = [Mock(status_code=200), Mock(status_code=403)]
    server.common.get_request_id.return_value = "request-id"
    sky.get = Mock(return_value=WORKSPACES)
    monkeypatch.setitem(sys.modules, "sky", sky)
    monkeypatch.setitem(sys.modules, "sky.server", server)
    source = SkyPilotClient(workspace="research", region="test")
    with pytest.raises(RuntimeError, match="HTTP 403"):
        list(source.histories(ids=["42"]))
    sky.get.assert_called_once_with("request-id")
    get, post = server.common.make_authenticated_request.call_args_list
    assert get.args == ("GET", "/workspaces")
    assert post.args == ("POST", "/jobs/queue/v2")
    assert not post.kwargs["allow_redirects"]
