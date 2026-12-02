# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

# /// script
# requires-python = ">=3.11"
# dependencies = ["packaging>=24"]
# ///
"""Check that every commit in a pull request into a release branch is a cherry-pick.

A commit passes when its `(cherry picked from commit <sha>)` trailer names a
commit reachable from `--main`, or when `git cherry` finds a patch-identical
commit there, or when it makes only release edits. Merge commits fail.
Exit 1 on any violation. See RELEASE.md.

With `--unchanged`, pass only when every commit replays a commit on `--main`
exactly, with no release-commit exemption.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from collections.abc import Container, Sequence
from pathlib import Path
from typing import NamedTuple

from release_git import ReleaseError, changes_beyond_release_edits, default_repo, git

PICK_TRAILER = re.compile(
    r"^\(cherry picked from commit ([0-9a-f]{40})\)$", re.MULTILINE
)
"""The line `git cherry-pick -x` appends to the message."""
MERGE_TREE_CONFLICT = 1
"""`git merge-tree --write-tree` exit status for a merge with conflicts."""


class Violation(NamedTuple):
    """A commit that fails the check, and why."""

    sha: str
    subject: str
    reason: str


def find_violations(
    repo: Path, *, base: str, head: str, main_ref: str
) -> list[Violation]:
    """Commits in `base..head` that are not picks of a commit on `main_ref`."""
    if git(repo, "rev-parse", "--is-shallow-repository").strip() == "true":
        raise ReleaseError("shallow clone; fetch the full history")

    equivalent = {
        line.split()[1]
        for line in git(repo, "cherry", main_ref, head, base).splitlines()
        if line.startswith("-")
    }
    found = []
    for sha in git(repo, "rev-list", "--reverse", f"{base}..{head}").split():
        reason = _reason(repo, sha, main_ref, equivalent)
        if reason is not None:
            subject = git(repo, "show", "-s", "--format=%s", sha).strip()
            found.append(Violation(sha, subject, reason))
    return found


def _reason(
    repo: Path, sha: str, main_ref: str, equivalent: Container[str]
) -> str | None:
    parents = git(repo, "show", "-s", "--format=%P", sha).split()
    if len(parents) > 1:
        return "is a merge commit; rebase the branch instead of merging into it"
    if sha in equivalent:
        return None

    # The release commit lands on the release branch first and reaches main later in a sync-back PR.
    if not changes_beyond_release_edits(repo, f"{sha}^", ["."], head=sha):
        return None
    trailers = PICK_TRAILER.findall(git(repo, "show", "-s", "--format=%B", sha))
    if not trailers:
        if _on(repo, sha, main_ref):
            return f"is on {main_ref} itself, not a pick of it"
        return f"has no `(cherry picked from commit ...)` trailer and matches no commit on {main_ref}"

    # The last trailer is the one `git cherry-pick -x` appended; earlier ones were copied.
    picked = trailers[-1]
    try:
        git(repo, "cat-file", "-e", f"{picked}^{{commit}}")
    except ReleaseError:
        return f"names {picked}, which is not in this clone; pick the commit on {main_ref}, not a branch commit"
    if not _on(repo, picked, main_ref):
        return f"names {picked}, which is not on {main_ref}"
    return None


def only_unchanged_picks(repo: Path, *, base: str, head: str, main_ref: str) -> bool:
    """Whether `base..head` has commits and each one is an unchanged pick of a commit on `main_ref`.

    A pick is unchanged when it has the patch-id of a commit on `main_ref` and
    replaying that commit onto the pick's parent reproduces the pick's tree.
    The replay catches the whitespace edits a patch-id ignores.
    """
    commits = git(repo, "rev-list", "--parents", f"{base}..{head}").splitlines()
    if not commits:
        return False

    originals: dict[str, list[str]] = {}
    for sha, patch_id in _patch_ids(repo, main_ref, "--not", base).items():
        originals.setdefault(patch_id, []).append(sha)
    pick_ids = _patch_ids(repo, f"{base}..{head}")
    for line in commits:
        sha, *parents = line.split()
        if len(parents) != 1 or sha not in pick_ids or _on(repo, sha, main_ref):
            return False
        tree = git(repo, "rev-parse", f"{sha}^{{tree}}").strip()
        candidates = originals.get(pick_ids[sha], [])
        if not any(_replay(repo, c, onto=parents[0]) == tree for c in candidates):
            return False
    return True


def _patch_ids(repo: Path, *revs: str) -> dict[str, str]:
    """Patch-id of each non-merge commit in `revs`; a commit with no change has none."""
    log = _git_bytes(repo, "log", "--no-merges", "-p", "--format=commit %H", *revs)
    out = _git_bytes(repo, "patch-id", "--stable", stdin=log).decode()
    return {commit: patch_id for patch_id, commit in map(str.split, out.splitlines())}


def _replay(repo: Path, original: str, *, onto: str) -> str | None:
    """Tree of `git cherry-pick original` onto `onto`, or None when it conflicts."""
    args = ["merge-tree", "--write-tree", "--no-messages", f"--merge-base={original}^"]
    result = _run_git(repo, *args, onto, original)
    if result.returncode == MERGE_TREE_CONFLICT:
        return None
    if result.returncode != 0:
        raise ReleaseError(
            f"git merge-tree {original}: {result.stderr.decode(errors='replace')}"
        )
    return result.stdout.split()[0].decode()


def _git_bytes(repo: Path, *args: str, stdin: bytes = b"") -> bytes:
    result = _run_git(repo, *args, stdin=stdin)
    if result.returncode != 0:
        raise ReleaseError(f"git {args[0]}: {result.stderr.decode(errors='replace')}")
    return result.stdout


def _run_git(
    repo: Path, *args: str, stdin: bytes = b""
) -> subprocess.CompletedProcess[bytes]:
    # Bytes, not text: diffs of the picked files need not be UTF-8.
    return subprocess.run(
        ["git", "-C", str(repo), *args], input=stdin, capture_output=True
    )


def _on(repo: Path, sha: str, ref: str) -> bool:
    return not git(repo, "rev-list", "-1", sha, "--not", ref).strip()


def main(argv: Sequence[str] | None = None) -> int:
    """Run the check on the current repository and return the exit code."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--base", required=True, help="tip of the release branch")
    parser.add_argument("--head", required=True, help="tip of the pull request branch")
    parser.add_argument("--main", required=True, help="ref the picks must be on")
    parser.add_argument(
        "--unchanged",
        action="store_true",
        help="pass only when every commit is an unchanged pick",
    )
    args = parser.parse_args(argv)

    try:
        if args.unchanged:
            unchanged = only_unchanged_picks(
                default_repo(), base=args.base, head=args.head, main_ref=args.main
            )
            print(f"unchanged picks of {args.main} only: {unchanged}")
            return 0 if unchanged else 1
        violations = find_violations(
            default_repo(), base=args.base, head=args.head, main_ref=args.main
        )
    except ReleaseError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    for v in violations:
        print(f"FAIL {v.sha[:12]} {v.subject}: {v.reason}")

    if len(violations) > 0:
        print(
            f"\nEvery commit on a release branch must be a pick of a commit on {args.main}; see RELEASE.md."
        )
        return 1

    print(f"PASS: every commit names or matches a commit on {args.main}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
