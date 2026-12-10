# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""GitHub Release pages: one per stable component tag at HEAD, carrying its changelog section."""

from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

from .git import COMPONENTS, ReleaseError, git, latest_tags, version_from_tag


@dataclass(frozen=True)
class ReleasePage:
    tag: str
    title: str
    notes: str
    changelog: str
    """Repo-relative path of the component's CHANGELOG.md."""
    latest: bool
    """GitHub's "Latest" badge: only the newest stable release of the top component."""


def _changelog_section(changelog: Path, version: str) -> str:
    section = re.search(
        rf"^## \[{re.escape(version)}\].*?\n(.*?)(?=^## \[|\Z)",
        changelog.read_text(),
        re.MULTILINE | re.DOTALL,
    )
    if section is None:
        raise ReleaseError(f'{changelog} lacks "## [{version}]"')
    return section.group(1).strip()


def stable_pages_at_head(repo: Path) -> list[ReleasePage]:
    """The page for each stable component tag on HEAD; release candidates get none."""
    tags = git(repo, "tag", "--points-at", "HEAD").split()
    dependencies = {dep for comp in COMPONENTS.values() for dep in comp.closure}
    pages: list[ReleasePage] = []
    for name in COMPONENTS:
        for tag in tags:
            version = version_from_tag(name, tag)
            if version is None or version.is_prerelease:
                continue
            newest = latest_tags(repo, name, None).stable
            changelog = f"{COMPONENTS[name].path}/CHANGELOG.md"
            pages.append(
                ReleasePage(
                    tag,
                    f"{name} v{version}",
                    _changelog_section(repo / changelog, str(version)),
                    changelog,
                    latest=name not in dependencies
                    and newest is not None
                    and newest.tag == tag,
                )
            )
    return pages


def _gh(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["gh", *args],
        cwd=repo,
        check=False,
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
    )


def publish_pages(repo: Path) -> list[str]:
    """Create the missing pages; one report line per stable tag on HEAD."""
    lines: list[str] = []
    pages = stable_pages_at_head(repo)
    viewed = _gh(repo, "repo", "view", "--json", "url", "--jq", ".url")
    url = viewed.stdout.strip()
    if not url:
        raise ReleaseError(f"gh repo view: {viewed.stderr.strip()}")
    for page in pages:
        if _gh(repo, "release", "view", page.tag).returncode == 0:
            lines.append(f"{page.tag}: release page already exists")
            continue
        created = _gh(
            repo,
            "release",
            "create",
            page.tag,
            "--verify-tag",
            "--title",
            page.title,
            "--notes",
            f"{page.notes}\n\nFull changelog: "
            f"[{page.changelog}]({url}/blob/{page.tag}/{page.changelog})",
            f"--latest={str(page.latest).lower()}",
        )
        if created.returncode != 0:
            raise ReleaseError(
                f"gh release create {page.tag}: {created.stderr.strip()}"
            )
        lines.append(f"{page.tag}: created {created.stdout.strip()}")
    return lines or ["no stable tag at HEAD, no release page"]
