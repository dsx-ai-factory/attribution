# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

# /// script
# requires-python = ">=3.11"
# dependencies = ["packaging>=24"]
# ///
"""Release check and tag-on-merge for the components in this repository.

Needs a full clone with tags. Subcommands:

    status  per component: version literal, latest tag on any branch (any /
            stable-only), distance since that tag, PRs merged since.
    check   validate a release PR; exit 1 unless all of these hold:
            - literal is a PEP 440 release like 2.0.0 or 2.0.0rc1
            - planned tag does not exist yet
            - every in-repo dependency is released at distance 0, with a
              stable tag when the consumer is stable
            - CHANGELOG.md has a `## [X.Y.Z]` entry
            - every other component with distance above 0 releases in the
              same PR
            - only version literals, CHANGELOG.md files and generated files
              change
            - no literal decreases
            `--light` is for the PR that syncs a release back into the default
            branch; see `check_release_pr` for the rules it keeps.
    tag     runs on a release branch after a merge. Re-runs `check_release`
            on the merged commit, then creates and pushes one
            `<component>-vX.Y.Z` tag per component that is releasing. Any
            violation blocks every tag. Exit 1 on any FAIL. `--before SHA` is
            the push event's previous tip; a branch-creation push tags nothing.
    pages   runs after `tag`. Creates the GitHub Release page of each stable
            tag on HEAD from its CHANGELOG.md section.
    shortlog  print a CHANGELOG.md skeleton for one component: the heading for
            its literal, the section headings and one line per commit since
            its latest tag.
    prepare  run locally on a branch off the release branch. Writes the
            release-relevant sections into the working tree.
            - uses commit titles: `!` major, `feat` minor, `fix` patch
                - a component that changed with no such title still gets a patch
            - `--bump COMPONENT=LEVEL` overrides the computed bump
            - `--kind`: use `rc` for X.Y.ZrcN and `stable` for X.Y.Z

The rules are the executable form of RELEASE.md.
"""

from __future__ import annotations

import argparse
import os
import sys
from datetime import date
from pathlib import Path
from typing import Optional

if not __package__:
    # Run by path: put `.ci/` on the path so the relative imports resolve.
    sys.path[0] = str(Path(__file__).resolve().parents[1])
    __package__ = "release"

from .git import (
    COMPONENTS,
    RELEASABLE,
    ReleaseError,
    TagInfo,
    default_repo,
    git,
    since_tag,
    tag_for,
)
from .pages import publish_pages
from .rules import (
    ComponentStatus,
    Pass,
    RuleResult,
    check_release,
    check_release_pr,
    is_release_pr,
    releasing_components,
    violations,
)
from .prepare import Level, prepare
from .tag import TagRow, nothing_to_tag, tag_push


def _release_pr_line(statuses: dict[str, ComponentStatus]) -> str:
    if not is_release_pr(statuses):
        return "not a release PR, nothing releasing"
    names = [name for name, s in statuses.items() if s.releasing]
    return "release PR: releasing " + (", ".join(names) if names else "none")


def _yes_no(flag: bool) -> str:
    return "yes" if flag else "no"


def _tag_cells(info: Optional[TagInfo]) -> tuple[str, str]:
    if info is None:
        return "unreleased", "unreleased"
    return info.tag, str(info.distance)


RELEASE_PR_RULE = (
    "Release PR: any component's literal differs from the base; a component is "
    "releasing when its own literal changed and did not decrease."
)
DISTANCE_RULE = (
    "Distance is the number of commits since the tag that change the component or "
    "its in-repo dependencies; a commit the tag already includes as a cherry-pick "
    "does not count, and the distance is 0 when the files match the tag, ignoring "
    "the version literal line, each CHANGELOG.md and the generated files a "
    "release PR rewrites. The shortlog covers the component's own path only."
)


def render_status(repo: Path, statuses: dict[str, ComponentStatus]) -> str:
    lines = [
        _release_pr_line(statuses),
        "",
        "| component | literal | base literal | latest-any | distance-any "
        "| latest-stable | distance-stable | releasing? | pre-release? |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for name, s in statuses.items():
        any_tag, any_distance = _tag_cells(s.latest.any)
        stable_tag, stable_distance = _tag_cells(s.latest.stable)
        lines.append(
            f"| {name} | {s.literal} | {s.base_literal or '-'} | {any_tag} "
            f"| {any_distance} | {stable_tag} | {stable_distance} "
            f"| {_yes_no(s.releasing)} | {_yes_no(s.is_prerelease)} |"
        )
    lines.append("")
    for name, s in statuses.items():
        if s.decreased:
            lines.append(
                f"{name}: literal decreased relative to base; not releasing, "
                "the tag job will not tag"
            )
        if s.releasing and RELEASABLE.match(s.literal):
            lines.append(f"{name}: planned tag {tag_for(name, s.literal)}")
    for name, s in statuses.items():
        since = s.latest.any.tag if s.latest.any is not None else None
        shortlog = git(
            repo,
            "shortlog",
            "--first-parent",
            *since_tag(since),
            "--",
            COMPONENTS[name].path,
        ).rstrip()
        lines += [
            "",
            f"### {name}: PRs since {since or 'start of history'}",
            "",
            "```",
            shortlog or "(none)",
            "```",
        ]
    lines += ["", DISTANCE_RULE, RELEASE_PR_RULE]
    return "\n".join(lines)


def render_check(
    statuses: dict[str, ComponentStatus], results: list[RuleResult]
) -> str:
    lines = [_release_pr_line(statuses), ""]
    for name, s in statuses.items():
        if s.decreased:
            lines.append(
                f"{name}: literal decreased relative to base; not releasing, "
                "the tag job will not tag"
            )
    # Every rule outcome is listed, passes included, so a rule that passes for
    # the wrong reason is visible in the log rather than silent.
    for r in results:
        if isinstance(r, Pass):
            lines.append(f"PASS      {r.component}: {r.reason}")
            continue
        lines.append(f"VIOLATION {r.component}: {r.message}")
        if r.log:
            lines += ["", "```", r.log, "```", ""]
    if len(violations(results)) == 0:
        lines.append("PASS: no violations")
    lines += ["", RELEASE_PR_RULE]
    return "\n".join(lines)


def render_tag(rows: list[TagRow]) -> str:
    lines = ["nothing to tag", ""] if nothing_to_tag(rows) else []
    lines += [
        "| component | old | new | tag | outcome | detail |",
        "|---|---|---|---|---|---|",
    ]
    for r in rows:
        lines.append(
            f"| {r.component} | {r.old or ''} | {r.new} | {r.tag or ''} "
            f"| {r.outcome} | {r.detail} |"
        )
    return "\n".join(lines)


def render_shortlog(repo: Path, name: str) -> str:
    status = releasing_components(repo, None)[name]
    since = status.latest.any.tag if status.latest.any is not None else None
    revisions = since_tag(since)
    comp = COMPONENTS[name]
    log = git(
        repo, "log", "--first-parent", "--format=- %s", *revisions, "--", comp.path
    )
    return "\n".join(
        [
            f"## [{status.literal}] - {date.today().isoformat()}",
            "",
            "### BREAKING CHANGES",
            "",
            "### Features",
            "",
            "### Bug Fixes",
            "",
            f"<!-- git log --first-parent --format='- %s' {' '.join(revisions)} "
            f"-- {comp.path} -->",
            *log.splitlines(),
        ]
    )


def _bump_override(text: str) -> tuple[str, Level]:
    name, _, level = text.partition("=")
    if name not in COMPONENTS:
        raise argparse.ArgumentTypeError(f"unknown component {name!r}")
    return name, Level(level)


def _emit(text: str) -> None:
    print(text)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a") as handle:
            handle.write(text + "\n")


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    subparsers = parser.add_subparsers(dest="command", required=True)
    for command, help_text in (
        ("status", "print literals, latest tags, distance and shortlogs"),
        ("check", "validate the release PR; exit 1 on any violation"),
    ):
        sub = subparsers.add_parser(command, help=help_text)
        sub.add_argument(
            "--base",
            default="origin/main",
            help="ref whose merge-base with HEAD the literals are compared against",
        )
        sub.add_argument("--repo", type=Path, default=None, help="repository root")
        if command == "check":
            sub.add_argument(
                "--light",
                action="store_true",
                help="sync-back PR into the default branch; see check_release_pr",
            )

    tag = subparsers.add_parser(
        "tag",
        help="tag and push released components; release branches only, exit 1 on any FAIL",
    )
    tag.add_argument("--repo", type=Path, default=None, help="repository root")

    tag.add_argument(
        "--before",
        metavar="SHA",
        required=True,
        help="push event: tag literals that moved since SHA",
    )
    pages = subparsers.add_parser(
        "pages", help="create the GitHub Release page of each stable tag on HEAD"
    )
    pages.add_argument("--repo", type=Path, default=None, help="repository root")
    shortlog = subparsers.add_parser(
        "shortlog", help="print a CHANGELOG.md skeleton for one component"
    )
    shortlog.add_argument("component", choices=list(COMPONENTS))
    shortlog.add_argument("--repo", type=Path, default=None, help="repository root")

    prepare_help = (
        "write the release commit's version literals and CHANGELOG.md sections "
        "into the working tree, from the commit titles, then run the check rules"
    )
    prepare_parser = subparsers.add_parser(
        "prepare",
        help=prepare_help,
        description=prepare_help,
    )
    prepare_parser.add_argument(
        "--kind",
        choices=["rc", "stable"],
        required=True,
        help="rc writes X.Y.ZrcN; stable writes X.Y.Z and merges its rc sections",
    )
    prepare_parser.add_argument(
        "--date",
        default=date.today().isoformat(),
        help="date in the CHANGELOG.md headings (default: today)",
    )
    prepare_parser.add_argument(
        "--bump",
        action="append",
        default=[],
        type=_bump_override,
        metavar="COMPONENT=LEVEL",
        help="override the computed bump with major, minor or patch, such as "
        "service-app=major for a breaking change titled without `!`; repeatable",
    )
    prepare_parser.add_argument(
        "--repo", type=Path, default=None, help="repository root"
    )

    args = parser.parse_args(argv)

    try:
        repo = args.repo if args.repo is not None else default_repo()
        match args.command:
            case "status":
                statuses = releasing_components(repo, args.base)
                report, failed = render_status(repo, statuses), False
            case "check":
                statuses = releasing_components(repo, args.base)
                results = check_release_pr(repo, statuses, args.base, light=args.light)
                report, failed = (
                    render_check(statuses, results),
                    bool(violations(results)),
                )
            case "tag":
                rows = tag_push(repo, args.before)
                report = render_tag(rows)
                failed = any(r.outcome == "FAIL" for r in rows)
            case "pages":
                report, failed = "\n".join(publish_pages(repo)), False
            case "shortlog":
                report, failed = render_shortlog(repo, args.component), False
            case "prepare":
                lines = prepare(
                    repo,
                    stable=args.kind == "stable",
                    day=args.date,
                    overrides=dict(args.bump),
                )
                statuses = releasing_components(repo, "HEAD")
                results = check_release(repo, statuses)
                report = "\n".join([*lines, render_check(statuses, results)])
                failed = bool(violations(results))
    except ReleaseError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    _emit(report)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
