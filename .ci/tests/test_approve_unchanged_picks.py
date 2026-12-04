# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for the unchanged-picks approval script."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / ".github" / "scripts"))
import approve_unchanged_picks as aup  # noqa: E402

BOT = aup.BOT_LOGIN
HEAD = "h" * 40


class FakeGitHub:
    def __init__(self) -> None:
        self.pr: dict = {
            "head": {"sha": HEAD},
            "node_id": "PR_1",
            "auto_merge": None,
            "state": "open",
            "draft": False,
        }
        self.reviews: list[dict] = []
        self.writes: list[tuple[str, str]] = []

    def github(
        self, token: str, path: str, method: str = "GET", payload: dict | None = None
    ) -> object:
        if method == "GET":
            return self.pr
        self.writes.append((method, path))
        return {"data": {}}

    def github_pages(self, token: str, path: str) -> list[dict]:
        return self.reviews


def review(review_id: int, login: str | None, state: str = "APPROVED") -> dict:
    user = None if login is None else {"login": login}
    return {"id": review_id, "user": user, "state": state, "commit_id": HEAD}


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeGitHub:
    fake = FakeGitHub()
    monkeypatch.setattr(aup, "github", fake.github)
    monkeypatch.setattr(aup, "github_pages", fake.github_pages)
    return fake


@pytest.mark.parametrize(
    ("decided_head", "unchanged"),
    [(HEAD, False), ("o" * 40, True)],
    ids=["not-unchanged", "head-moved-since-decision"],
)
def test_withdrawal_dismisses_only_the_bots_approvals_and_auto_merge(
    fake: FakeGitHub, decided_head: str, unchanged: bool
) -> None:
    fake.reviews = [
        review(1, BOT),
        review(2, "maintainer"),
        review(3, BOT, "DISMISSED"),
        review(4, None),
    ]
    fake.pr["auto_merge"] = {"enabled_by": {"login": BOT}}
    aup.reconcile("t", "o/r", 7, decided_head, unchanged=unchanged)
    assert fake.writes == [
        ("PUT", "/repos/o/r/pulls/7/reviews/1/dismissals"),
        ("POST", "/graphql"),
    ]


def test_withdrawal_keeps_auto_merge_someone_else_enabled(fake: FakeGitHub) -> None:
    fake.pr["auto_merge"] = {"enabled_by": {"login": "maintainer"}}
    aup.reconcile("t", "o/r", 7, HEAD, unchanged=False)
    assert fake.writes == []


@pytest.mark.parametrize("unchanged", [True, False])
def test_closed_pull_request_is_left_alone(fake: FakeGitHub, unchanged: bool) -> None:
    fake.pr["state"] = "closed"
    fake.reviews = [review(1, BOT)]
    fake.pr["auto_merge"] = {"enabled_by": {"login": BOT}}
    aup.reconcile("t", "o/r", 7, HEAD, unchanged=unchanged)
    assert fake.writes == []


def test_unchanged_head_is_approved_and_auto_merged(fake: FakeGitHub) -> None:
    fake.reviews = [review(2, "maintainer")]
    aup.reconcile("t", "o/r", 7, HEAD, unchanged=True)
    assert fake.writes == [("POST", "/graphql"), ("POST", "/repos/o/r/pulls/7/reviews")]


def test_unchanged_head_already_approved_and_auto_merged_is_left_alone(
    fake: FakeGitHub,
) -> None:
    fake.reviews = [review(1, BOT)]
    fake.pr["auto_merge"] = {"enabled_by": {"login": BOT}}
    aup.reconcile("t", "o/r", 7, HEAD, unchanged=True)
    assert fake.writes == []
