#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Approve and auto-merge a pull request of unchanged picks, or withdraw both.

Run by .github/workflows/approve-unchanged-picks.yml, which decides with
`.ci/cherry_pick_check.py --unchanged`. A new push does not dismiss an
approval, so when the pull request stops qualifying the script dismisses its
own approvals and disables the auto-merge it enabled. It never touches a
review or an auto-merge that someone else made.

Environment:
    GITHUB_TOKEN: Workflow token. Reviews and sets auto-merge.
    PR_NUMBER: Pull request to act on.
    HEAD_SHA: Commit the decision was made on.
    UNCHANGED: "true" when every commit is an unchanged pick.
    GITHUB_REPOSITORY: Set by Actions.
"""

from __future__ import annotations

import os

from assign_reviewer import BOT_LOGIN, github, github_pages

ENABLE_AUTO_MERGE = """
mutation($id: ID!, $head: GitObjectID!) {
  enablePullRequestAutoMerge(input: {pullRequestId: $id, mergeMethod: SQUASH, expectedHeadOid: $head}) {
    clientMutationId
  }
}
"""
DISABLE_AUTO_MERGE = """
mutation($id: ID!) {
  disablePullRequestAutoMerge(input: {pullRequestId: $id}) {
    clientMutationId
  }
}
"""


def graphql(token: str, query: str, **variables: str) -> None:
    """Run a GraphQL mutation and raise on any error it reports."""
    response = github(token, "/graphql", "POST", {"query": query, "variables": variables})
    if response.get("errors"):
        raise RuntimeError(f"GraphQL: {response['errors']}")


def reconcile(token: str, repo: str, number: int, head: str, *, unchanged: bool) -> None:
    """Approve and auto-merge `head` when `unchanged`, else withdraw the bot's own approval and auto-merge."""
    pr = github(token, f"/repos/{repo}/pulls/{number}")
    # A run queued behind the merge finds the pull request closed, where GitHub refuses to disable auto-merge.
    if pr["state"] != "open":
        return
    approvals = [
        review
        for review in github_pages(token, f"/repos/{repo}/pulls/{number}/reviews")
        # A deleted account's review has no user.
        if review["user"] is not None and review["user"]["login"] == BOT_LOGIN and review["state"] == "APPROVED"
    ]
    # A newer push queues another run, which decides on its own head.
    if unchanged and not pr["draft"] and pr["head"]["sha"] == head:
        # Before the approval: GitHub refuses auto-merge on a pull request that is already mergeable.
        if pr["auto_merge"] is None:
            graphql(token, ENABLE_AUTO_MERGE, id=pr["node_id"], head=head)
        if not any(review["commit_id"] == head for review in approvals):
            github(
                token,
                f"/repos/{repo}/pulls/{number}/reviews",
                "POST",
                {
                    "commit_id": head,
                    "event": "APPROVE",
                    "body": "Every commit is an unchanged pick of a commit on the default branch.",
                },
            )
        return

    for review in approvals:
        github(
            token,
            f"/repos/{repo}/pulls/{number}/reviews/{review['id']}/dismissals",
            "PUT",
            {"event": "DISMISS", "message": "No longer only unchanged picks of the default branch."},
        )
    auto_merge = pr["auto_merge"]
    if auto_merge is not None and (auto_merge["enabled_by"] or {}).get("login") == BOT_LOGIN:
        graphql(token, DISABLE_AUTO_MERGE, id=pr["node_id"])


def main() -> int:
    """Reconcile the pull request in the environment with the decision."""
    reconcile(
        os.environ["GITHUB_TOKEN"],
        os.environ["GITHUB_REPOSITORY"],
        int(os.environ["PR_NUMBER"]),
        os.environ["HEAD_SHA"],
        unchanged=os.environ["UNCHANGED"] == "true",
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
