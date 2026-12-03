# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Write the version literals and CHANGELOG.md sections of a release PR from the commit titles.

The rules are listed under `prepare` in the docstring of `release.py`.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from enum import StrEnum
from pathlib import Path

from packaging.version import Version

from release_git import (
    COMPONENTS,
    LITERAL_PREFIX,
    LITERAL_RE,
    ReleaseError,
    TagInfo,
    git,
    parse_version,
    since_tag,
)
from release_rules import ComponentStatus, releasing_components


class Level(StrEnum):
    """Version bump a commit title asks for, highest first."""

    MAJOR = "major"
    MINOR = "minor"
    PATCH = "patch"


GROUP_HEADINGS = {
    Level.MAJOR: "### BREAKING CHANGES",
    Level.MINOR: "### Features",
    Level.PATCH: "### Bug Fixes",
}
DEPENDENCIES_HEADING = "### Dependencies"
TYPE_LEVELS = {"feat": Level.MINOR, "fix": Level.PATCH}
TITLE_RE = re.compile(
    r"^(?P<type>[a-z]+)(?:\([^)]*\))?(?P<breaking>!)?: (?P<summary>.+)$"
)
PICK_REFS_RE = re.compile(r"( \(#\d+\))(?: \(#\d+\))+$")
"""A pick appends its own PR number after the one of the PR on the default branch."""
SECTION_RE = re.compile(r"^## \[([^\]]+)\].*\n", re.MULTILINE)


def _entries_since(
    repo: Path, tag: str | None, path: str
) -> tuple[dict[Level, list[str]], list[str]]:
    """Changelog bullets per level for the titles since `tag` on `path`, and warnings."""
    entries: dict[Level, list[str]] = {level: [] for level in Level}
    warnings = []
    log = git(repo, "log", "--first-parent", "--format=%s", *since_tag(tag), "--", path)
    for subject in log.splitlines():
        title = TITLE_RE.match(subject)
        if title is None:
            warnings.append(f"WARNING not a Conventional Commit, no entry: {subject}")
            continue
        if title["type"] == "revert":
            warnings.append(f"WARNING revert, delete the entry it undoes: {subject}")
        level = Level.MAJOR if title["breaking"] else TYPE_LEVELS.get(title["type"])
        if level is not None:
            summary = PICK_REFS_RE.sub(r"\1", title["summary"])
            entries[level].append(f"- {summary[0].upper()}{summary[1:]}")
    return entries, warnings


def _bump(base: Version, level: Level) -> Version:
    if base.major == 0:  # a 0.y.z component shifts each bump down one place
        level = Level.MINOR if level == Level.MAJOR else Level.PATCH
    if level == Level.MAJOR:
        return Version(f"{base.major + 1}.0.0")
    if level == Level.MINOR:
        return Version(f"{base.major}.{base.minor + 1}.0")
    return Version(f"{base.major}.{base.minor}.{base.micro + 1}")


def _target(
    repo: Path, status: ComponentStatus, override: Level | None, path: str
) -> Version:
    """The X.Y.Z this release leads to: the latest stable tag bumped by the highest level."""
    stable, latest = status.latest.stable, status.latest.any
    # An rc's literal already holds the titles before it, so a lower --bump on it holds too.
    counted = latest if latest is not None and latest.version.is_prerelease else stable
    titles, _ = _entries_since(repo, counted.tag if counted is not None else None, path)
    highest = next((lvl for lvl in Level if titles[lvl]), Level.PATCH)
    level = override if override is not None else highest
    bumped = _bump(stable.version if stable is not None else Version("0"), level)
    # A literal already above the computed target stays, so an earlier --bump holds for later rcs.
    return max(bumped, Version(Version(status.literal).base_version))


def _next_rc(latest: TagInfo | None, target: str) -> int:
    """1 for the first rc of `target`, else one above its latest rc tag."""
    if latest is None or latest.version.base_version != target:
        return 1
    return latest.version.pre[1] + 1 if latest.version.pre is not None else 1


def _fold_rc_sections(
    changelog: str, groups: dict[str, list[str]]
) -> tuple[list[str], str]:
    """Move the leading rc sections into `groups`.

    Returns the rc lines that sat above any `###` heading, and the rest of the changelog.
    """
    preamble: list[str] = []
    while (heading := SECTION_RE.match(changelog)) is not None:
        version = parse_version(heading[1])
        if version is None or not version.is_prerelease:
            break
        following = SECTION_RE.search(changelog, heading.end())
        end = following.start() if following else len(changelog)
        current = preamble
        for line in changelog[heading.end() : end].splitlines():
            if line == DEPENDENCIES_HEADING:
                current = []  # generated per release, so an rc's lines are dropped
            elif line.startswith("### "):
                current = groups.setdefault(line, [])
            elif line.strip():
                current.append(line)
        changelog = changelog[end:]
    return preamble, changelog


def _write_changelog(
    path: Path,
    literal: str,
    day: str,
    groups: dict[str, list[str]],
    dependency_bumps: list[str],
    *,
    stable: bool,
) -> None:
    """Insert the section of `literal` above the newest one; stable takes over its rc sections."""
    text = path.read_text()
    if f"## [{literal}]" in text:
        raise ReleaseError(f"{path} already has a [{literal}] section")
    newest = SECTION_RE.search(text)
    start = newest.start() if newest else len(text)
    preamble, older = [], text[start:]
    if stable:
        preamble, older = _fold_rc_sections(older, groups)
    if not any(groups.values()):
        groups[DEPENDENCIES_HEADING] = dependency_bumps
    parts = [f"## [{literal}] - {day}", *(["\n".join(preamble)] if preamble else [])]
    parts += ["\n".join([group, *lines]) for group, lines in groups.items() if lines]
    path.write_text(text[:start] + "\n\n".join(parts) + "\n\n" + older)


def prepare(
    repo: Path, *, stable: bool, day: str, overrides: Mapping[str, Level]
) -> list[str]:
    """Edit the working tree for a release; return one line per warning and released component."""
    lines: list[str] = []
    released: dict[str, str] = {}
    for name, status in releasing_components(repo, None).items():
        comp = COMPONENTS[name]
        latest = status.latest.any
        changed = latest is None or latest.distance > 0
        rc_awaiting_stable = (
            stable and latest is not None and latest.version.is_prerelease
        )
        if not (changed or rc_awaiting_stable):
            continue

        literal = str(_target(repo, status, overrides.get(name), comp.path))
        if not stable:
            literal += f"rc{_next_rc(latest, literal)}"

        new, warnings = _entries_since(
            repo, latest.tag if latest is not None else None, comp.path
        )
        groups = {GROUP_HEADINGS[level]: bullets for level, bullets in new.items()}
        bumps = [f"- Bump {d} to {released[d]}" for d in comp.closure if d in released]
        changelog = repo / comp.path / "CHANGELOG.md"
        _write_changelog(changelog, literal, day, groups, bumps, stable=stable)
        literal_file = repo / comp.literal_file
        literal_file.write_text(
            LITERAL_RE.sub(f'{LITERAL_PREFIX}{literal}"', literal_file.read_text(), 1)
        )
        released[name] = literal
        lines += [*warnings, f"{name}: {status.literal} -> {literal}"]
    return lines
