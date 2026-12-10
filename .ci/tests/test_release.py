# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # .ci/ is not a package
from release import cli as release  # noqa: E402
from release import git as release_git  # noqa: E402
from release import pages as release_pages  # noqa: E402
from release import rules as release_rules  # noqa: E402
from release import tag as release_tag  # noqa: E402

WORKTREE = Path(__file__).resolve().parents[2]

INTERIM = {
    "attribution-lib": "0.4.0",
    "service-app": "1.0.0",
    "blueprint": "0.1.0",
}
NEW_RELEASE = {
    "attribution-lib": "0.5.0",
    "service-app": "2.0.0",
    "blueprint": "0.2.0",
}


@dataclass
class Repo:
    path: Path

    def git(self, *args: str) -> None:
        subprocess.run(["git", *args], cwd=self.path, check=True, capture_output=True)

    def write(self, relpath: str, text: str) -> None:
        target = self.path / relpath
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)

    def commit(self, msg: str) -> None:
        self.git("add", "-A")
        self.git("commit", "-m", msg)

    def tag(self, name: str) -> None:
        self.git("tag", "-a", name, "-m", name)

    def mark_base(self) -> None:
        self.git("branch", "-f", "base")

    def set_literal(self, component: str, value: str) -> None:
        self.write(
            release_git.COMPONENTS[component].literal_file, f'__version__ = "{value}"\n'
        )

    def add_changelog(self, component: str, literal: str) -> None:
        changelog = self.path / release_git.COMPONENTS[component].path / "CHANGELOG.md"
        existing = changelog.read_text() if changelog.is_file() else "# Changelog\n"
        self.write(
            str(changelog.relative_to(self.path)), existing + f"\n## [{literal}]\n"
        )

    def statuses(self) -> dict[str, release_rules.ComponentStatus]:
        return release_rules.releasing_components(self.path, "base")

    def results(self) -> list[release_rules.RuleResult]:
        return release_rules.check_release(self.path, self.statuses())

    def pr_violations(self, *, light: bool = False) -> list[release_rules.Violation]:
        results = release_rules.check_release_pr(
            self.path, self.statuses(), "base", light=light
        )
        return release_rules.violations(results)

    def violations(self) -> list[release_rules.Violation]:
        return release_rules.violations(self.results())


@pytest.fixture
def repo(tmp_path: Path) -> Repo:
    r = Repo(tmp_path)
    r.git("init", "-b", "main")
    for key, value in (
        ("user.name", "tests"),
        ("user.email", "tests@example.com"),
        ("commit.gpgsign", "false"),
        ("tag.gpgsign", "false"),
    ):
        r.git("config", key, value)
    shutil.copy(WORKTREE / ".gitattributes", tmp_path / ".gitattributes")
    for component, literal in INTERIM.items():
        r.set_literal(component, literal)
    r.write("docs/x", "")
    r.commit("initial")
    r.mark_base()
    return r


def _release_everything_at_distance_zero(repo: Repo) -> None:
    for component, literal in NEW_RELEASE.items():
        repo.set_literal(component, literal)
        repo.add_changelog(component, literal)
    repo.commit("first release")
    for component, literal in NEW_RELEASE.items():
        repo.tag(release_git.tag_for(component, literal))
    repo.mark_base()


def test_unchanged_literals_are_not_a_release_pr(repo: Repo) -> None:
    statuses = repo.statuses()

    assert release._release_pr_line(statuses) == "not a release PR, nothing releasing"
    assert not any(s.releasing for s in statuses.values())
    assert release_rules.check_release(repo.path, statuses) == []


def test_only_bumped_component_releases_and_a_decrease_never_does(repo: Repo) -> None:
    repo.set_literal("attribution-lib", "0.5.0")
    repo.commit("bump lib")
    statuses = repo.statuses()
    assert statuses["attribution-lib"].releasing
    assert not statuses["service-app"].releasing

    repo.set_literal("attribution-lib", "0.3.0")
    repo.commit("lower lib")
    statuses = repo.statuses()
    assert not statuses["attribution-lib"].releasing
    assert statuses["attribution-lib"].decreased
    assert release_rules.check_release(repo.path, statuses) == []
    hit = release_rules._rule_no_decrease(statuses["attribution-lib"])
    assert isinstance(hit, release_rules.Violation) and "below base" in hit.message


def test_first_release_needs_a_changelog_entry_per_component(repo: Repo) -> None:
    for component, literal in NEW_RELEASE.items():
        repo.set_literal(component, literal)
    repo.commit("first release")

    statuses = repo.statuses()
    assert all(s.releasing for s in statuses.values())
    violations = repo.violations()
    assert [v.component for v in violations] == list(release_git.COMPONENTS)
    assert all("CHANGELOG.md lacks" in v.message for v in violations)

    for component, literal in NEW_RELEASE.items():
        repo.add_changelog(component, literal)
    repo.commit("changelogs")
    results = repo.results()
    assert results and all(isinstance(r, release_rules.Pass) for r in results)
    rendered = release.render_check(statuses, results)
    assert 'PASS      attribution-lib: CHANGELOG.md has "## [0.5.0]"' in rendered
    assert "PASS: no violations" in rendered


def test_blueprint_bump_over_moved_service_app_needs_service_app_release(
    repo: Repo,
) -> None:
    assert release_git.COMPONENTS["blueprint"].closure == (
        "attribution-lib",
        "service-app",
    )
    assert release_git.closure_paths("blueprint") == [
        "blueprint",
        "service/attribution-lib",
        "service/service-app",
    ]
    _release_everything_at_distance_zero(repo)
    repo.write("service/service-app/x", "")
    repo.commit("touch service-app")
    repo.set_literal("blueprint", "0.2.1")
    repo.add_changelog("blueprint", "0.2.1")
    repo.commit("bump blueprint")

    violations = repo.violations()
    assert [v.component for v in violations] == ["service-app", "blueprint"]
    violation = violations[1]
    assert (
        "service-app has moved since service-app-v2.0.0 (distance 1)"
        in violation.message
    )
    assert violation.log is not None and "touch service-app" in violation.log

    repo.set_literal("service-app", "2.0.1")
    repo.add_changelog("service-app", "2.0.1")
    repo.commit("bump service-app")
    assert repo.violations() == []


def test_blueprint_bump_over_moved_lib_needs_whole_closure_released(repo: Repo) -> None:
    _release_everything_at_distance_zero(repo)
    repo.write("service/attribution-lib/x", "")
    repo.commit("touch lib")
    repo.set_literal("blueprint", "0.2.1")
    repo.add_changelog("blueprint", "0.2.1")
    repo.commit("bump blueprint")

    violations = repo.violations()
    assert [v.component for v in violations] == [
        "attribution-lib",
        "service-app",
        "blueprint",
        "blueprint",
    ]
    assert "attribution-lib has moved since attribution-lib-v0.5.0 (distance 1)" in (
        violations[2].message
    )
    assert (
        "service-app has moved since service-app-v2.0.0 (distance 1)"
        in violations[3].message
    )

    repo.set_literal("service-app", "2.0.1")
    repo.add_changelog("service-app", "2.0.1")
    repo.commit("bump service-app")
    violations = repo.violations()
    assert [v.component for v in violations] == [
        "attribution-lib",
        "service-app",
        "blueprint",
    ]

    repo.set_literal("attribution-lib", "0.5.1")
    repo.add_changelog("attribution-lib", "0.5.1")
    repo.commit("bump lib")
    assert repo.violations() == []


def test_stable_service_app_cannot_bundle_a_prerelease_lib_tag(repo: Repo) -> None:
    repo.tag("attribution-lib-v0.5.2")
    repo.write("service/attribution-lib/x", "")
    repo.set_literal("attribution-lib", "0.5.3rc1")
    repo.commit("lib change")
    repo.tag("attribution-lib-v0.5.3-rc.1")
    repo.tag("service-app-v2.0.1")
    repo.mark_base()

    repo.set_literal("service-app", "2.0.2")
    repo.add_changelog("service-app", "2.0.2")
    repo.commit("bump service-app")
    violations = repo.violations()
    assert len(violations) == 1
    message = violations[0].message
    assert "cannot bundle pre-release attribution-lib" in message
    assert "attribution-lib-v0.5.3-rc.1" in message
    assert "attribution-lib-v0.5.2" in message

    repo.set_literal("service-app", "2.0.2rc1")
    repo.add_changelog("service-app", "2.0.2rc1")
    repo.commit("bump service-app to rc")
    assert repo.violations() == []

    latest = repo.statuses()["attribution-lib"].latest
    assert (latest.any.tag, latest.any.distance) == ("attribution-lib-v0.5.3-rc.1", 0)
    assert (latest.stable.tag, latest.stable.distance) == ("attribution-lib-v0.5.2", 1)


def test_lib_change_requires_service_app_and_blueprint_releases(repo: Repo) -> None:
    _release_everything_at_distance_zero(repo)
    repo.write("service/attribution-lib/x", "")
    repo.commit("touch lib")
    repo.set_literal("attribution-lib", "0.5.1")
    repo.add_changelog("attribution-lib", "0.5.1")
    repo.commit("bump lib")

    assert [v.component for v in repo.violations()] == ["service-app", "blueprint"]


def test_release_branch_finds_sibling_branch_tags_and_matches_them_by_content(
    repo: Repo,
) -> None:
    repo.git("checkout", "-b", "release/1")
    repo.git("checkout", "main")
    repo.write("service/attribution-lib/fix", "")
    repo.commit("lib fix")
    repo.git("checkout", "release/1")
    repo.git("cherry-pick", "-x", "main")
    _release_everything_at_distance_zero(repo)
    repo.git("checkout", "main")
    repo.git("cherry-pick", "-x", "release/1")
    repo.write("service/service-app/feature", "")
    repo.commit("service-app feature")
    repo.git("checkout", "-b", "release/2")
    repo.mark_base()
    for component, literal in (("service-app", "2.1.0"), ("blueprint", "0.2.1")):
        repo.set_literal(component, literal)
        repo.add_changelog(component, literal)
    repo.commit("release service-app and blueprint")

    statuses = repo.statuses()
    lib = statuses["attribution-lib"].latest.any
    assert lib is not None and (lib.tag, lib.distance) == ("attribution-lib-v0.5.0", 0)
    assert repo.violations() == []
    heading = "### attribution-lib: PRs since "
    section = release.render_status(repo.path, statuses).partition(heading)[2]
    assert section.startswith("attribution-lib-v0.5.0")
    assert "(none)" in section.partition("###")[0]


def test_literals_are_compared_at_the_merge_base_not_the_tip_of_base(
    repo: Repo,
) -> None:
    repo.git("checkout", "-b", "stale")
    repo.write("docs/y", "")
    repo.commit("unrelated")
    repo.git("checkout", "main")
    repo.set_literal("attribution-lib", "0.5.0")
    repo.commit("bump lib on main")
    repo.git("checkout", "stale")

    statuses = release_rules.releasing_components(repo.path, "main")
    assert not statuses["attribution-lib"].releasing
    assert not statuses["attribution-lib"].decreased


def test_pr_that_changes_no_literal_has_no_release_violations(
    repo: Repo,
) -> None:
    _release_everything_at_distance_zero(repo)
    repo.write("service/attribution-lib/fix", "")
    repo.commit("lib fix")

    assert repo.pr_violations() == []
    assert repo.pr_violations(light=True) == []


@pytest.mark.parametrize("light", [False, True], ids=["full", "light"])
def test_release_pr_touching_a_file_outside_the_release_set_fails(
    repo: Repo, light: bool
) -> None:
    for component, literal in NEW_RELEASE.items():
        repo.set_literal(component, literal)
        repo.add_changelog(component, literal)
    repo.write("service/attribution-lib/fix", "")
    repo.commit("release with a fix")

    (hit,) = repo.pr_violations(light=light)
    assert hit.component == "release PR"


def test_light_check_keeps_only_the_file_set_and_no_decrease_rules(repo: Repo) -> None:
    repo.set_literal("blueprint", "0.2.0")
    repo.commit("release blueprint over unreleased dependencies")

    assert repo.pr_violations(light=True) == []
    assert repo.pr_violations()

    repo.set_literal("blueprint", "0.0.9")
    repo.commit("lower blueprint")

    (hit,) = repo.pr_violations(light=True)
    assert hit.component == "blueprint"


def test_only_an_rc_literal_is_a_prerelease(repo: Repo) -> None:
    repo.set_literal("service-app", "2.0.0.dev0")
    repo.set_literal("blueprint", "0.2.0rc1")
    repo.commit("dev and rc")
    statuses = repo.statuses()
    assert not statuses["service-app"].is_prerelease
    assert statuses["blueprint"].is_prerelease


def test_distance_counts_first_parent_commits_in_the_closure_only(repo: Repo) -> None:
    repo.tag("service-app-v2.0.0")
    repo.git("checkout", "-b", "side")
    for i in range(3):
        repo.write(f"service/attribution-lib/side{i}", "")
        repo.commit(f"side {i}")
    repo.git("checkout", "main")
    repo.git("merge", "--no-ff", "-m", "merge", "side")
    assert release_git.distance(repo.path, "service-app", "service-app-v2.0.0") == 1

    repo.write("docs/y", "")
    repo.commit("docs")
    assert release_git.distance(repo.path, "service-app", "service-app-v2.0.0") == 1

    repo.write("blueprint/x", "")
    repo.commit("blueprint")
    assert release_git.distance(repo.path, "service-app", "service-app-v2.0.0") == 1


def test_distance_ignores_release_pr_edits_and_paths_outside_the_closure(
    repo: Repo,
) -> None:
    repo.write("service/service-app/openapi.json", "{}\n")
    repo.write("service/service-app/hand.py", "")
    repo.commit("openapi")
    repo.tag("service-app-v2.0.0")
    repo.set_literal("attribution-lib", "0.5.0")
    repo.add_changelog("service-app", "2.0.1")
    repo.write("service/service-app/openapi.json", '{"version": "2.0.1"}\n')
    repo.write("service/service-app/nvidia_attribution_client/models/m.py", "X = 1\n")
    repo.write("docs/y", "")
    repo.write("blueprint/x", "")
    repo.commit("release-only edits and unrelated paths")
    assert release_git.distance(repo.path, "service-app", "service-app-v2.0.0") == 0

    repo.git(
        "mv",
        "service/service-app/hand.py",
        "service/service-app/nvidia_attribution_client/hand.py",
    )
    repo.commit("hand-written file moved into the generated client")
    assert release_git.distance(repo.path, "service-app", "service-app-v2.0.0") == 2

    literal_file = release_git.COMPONENTS["attribution-lib"].literal_file
    repo.write(literal_file, (repo.path / literal_file).read_text() + "X = 1\n")
    repo.commit("code next to the lib literal")
    assert release_git.distance(repo.path, "service-app", "service-app-v2.0.0") == 3


def test_distance_skips_a_fix_the_tag_has_as_a_cherry_pick_and_is_at_least_one(
    repo: Repo,
) -> None:
    repo.git("checkout", "-b", "release/1")
    repo.write("service/service-app/fix", "")
    repo.commit("fix")
    repo.write("service/service-app/only-on-release", "")
    repo.commit("release-branch only")
    repo.tag("service-app-v2.0.0")
    repo.git("checkout", "main")
    repo.git("cherry-pick", "-x", "release/1~1")
    assert release_git.distance(repo.path, "service-app", "service-app-v2.0.0") == 1

    repo.git("cherry-pick", "-x", "release/1")
    assert release_git.distance(repo.path, "service-app", "service-app-v2.0.0") == 0


def test_tag_names_round_trip_and_releasable_shapes() -> None:
    for literal, tag in (
        ("2.0.0", "service-app-v2.0.0"),
        ("2.0.0rc1", "service-app-v2.0.0-rc.1"),
    ):
        assert release_git.tag_for("service-app", literal) == tag
        assert str(release_git.version_from_tag("service-app", tag)) == literal
    assert all(release_git.RELEASABLE.match(v) for v in ("2.0.0", "2.0.0rc1"))
    assert not any(
        release_git.RELEASABLE.match(v) for v in ("2.0.0.dev0", "2.0.0+1", "2.0.0a1")
    )
    for literal in ("2.0.0.dev0", "2.0.0a1"):
        with pytest.raises(release_git.ReleaseError):
            release_git.tag_for("service-app", literal)


def test_shortlog_starts_at_the_latest_tag_up_to_the_literal_and_skips_picked_fixes(
    repo: Repo,
) -> None:
    _release_everything_at_distance_zero(repo)
    repo.git("branch", "release/1")
    repo.write("service/service-app/fix", "")
    repo.commit("fix(service-app): patch")
    repo.git("checkout", "release/1")
    repo.git("cherry-pick", "-x", "main")
    repo.tag("service-app-v2.0.1-rc.1")
    repo.set_literal("service-app", "2.0.1")
    repo.commit("release service-app 2.0.1")
    repo.tag("service-app-v2.0.1")
    repo.tag("service-app-v2.1.0-rc.1")
    repo.git("checkout", "main")
    repo.set_literal("service-app", "2.0.2")
    repo.commit("set service-app literal")

    shortlog = release.render_shortlog(repo.path, "service-app")

    assert shortlog.startswith("## [2.0.2] - ")
    assert "service-app-v2.0.1...HEAD" in shortlog
    assert shortlog.partition("-->\n")[2] == "- set service-app literal"


def _land(repo: Repo, subject: str, *components: str) -> None:
    """Commit a squash-merged PR titled `subject` that changes each component."""
    for component in components:
        repo.write(f"{release_git.COMPONENTS[component].path}/change", subject)
    repo.git("add", "-A")
    # The body is the PR description: a footer there must not set the level.
    repo.git("commit", "-m", subject, "-m", "BREAKING CHANGE: only the title counts")


def _prepare(repo: Repo, kind: str, *args: str) -> int:
    return release.main(["prepare", "--kind", kind, "--repo", str(repo.path), *args])


def _merge_and_tag(repo: Repo) -> None:
    """The release PR merges and each changed literal gets its tag."""
    repo.commit("chore: release")
    for name, status in repo.statuses().items():
        if status.releasing:
            repo.tag(release_git.tag_for(name, status.literal))
    repo.mark_base()


def _literals(repo: Repo) -> dict[str, str]:
    return {name: status.literal for name, status in repo.statuses().items()}


def _changelog_sections(repo: Repo, component: str) -> dict[str, list[str]]:
    """Non-blank lines of each section, keyed by the version in its heading."""
    path = repo.path / release_git.COMPONENTS[component].path / "CHANGELOG.md"
    sections: dict[str, list[str]] = {}
    for line in path.read_text().splitlines()[1:]:
        if line.startswith("## ["):
            sections[line[len("## [") : line.index("]")]] = []
        elif line:
            sections[next(reversed(sections))].append(line)
    return sections


def test_prepare_stable_folds_rc_sections_and_keeps_hand_edits(
    repo: Repo,
) -> None:
    _release_everything_at_distance_zero(repo)
    _land(repo, "fix(api): one (#1)", "service-app")
    _land(repo, "fix(api): two (#2)", "service-app")
    assert _prepare(repo, "rc") == 0
    assert _literals(repo)["service-app"] == "2.0.1rc1"

    changelog = repo.path / "service/service-app/CHANGELOG.md"
    hand_written = "### BREAKING CHANGES\n- Hand-written note\n\n### Bug Fixes"
    changelog.write_text(changelog.read_text().replace("### Bug Fixes", hand_written))
    _merge_and_tag(repo)
    _land(repo, "fix(api): three (#3)", "service-app")
    assert _prepare(repo, "rc") == 0
    assert _literals(repo)["service-app"] == "2.0.1rc2"
    assert _changelog_sections(repo, "service-app")["2.0.1rc2"] == [
        "### Bug Fixes",
        "- Three (#3)",
    ]

    _merge_and_tag(repo)
    _land(repo, "feat(api): four (#4)", "service-app")
    assert _prepare(repo, "stable") == 0
    assert _literals(repo)["service-app"] == "2.1.0"
    assert _changelog_sections(repo, "service-app") == {
        "2.1.0": [
            "### BREAKING CHANGES",
            "- Hand-written note",
            "### Features",
            "- Four (#4)",
            "### Bug Fixes",
            "- Three (#3)",
            "- Two (#2)",
            "- One (#1)",
        ],
        "2.0.0": [],
    }


@pytest.mark.parametrize(
    ("subjects", "service_app", "lib", "section"),
    [
        (
            ["fix(api): handle y (#1) (#7)"],
            "2.0.1rc1",
            "0.5.1rc1",
            ["### Bug Fixes", "- Handle y (#1)"],
        ),
        (
            ["fix(api): handle y (#1)", "feat(api): add z (#2)"],
            "2.1.0rc1",
            "0.5.1rc1",
            ["### Features", "- Add z (#2)", "### Bug Fixes", "- Handle y (#1)"],
        ),
        (
            ["refactor(api)!: drop w (#2)", "feat(api): add z (#3)"],
            "3.0.0rc1",
            "0.6.0rc1",
            ["### BREAKING CHANGES", "- Drop w (#2)", "### Features", "- Add z (#3)"],
        ),
    ],
    ids=[
        "fix-is-patch-and-a-pick-keeps-its-first-pr-number",
        "feat-is-minor-or-patch-below-1.0",
        "bang-is-major-or-minor-below-1.0",
    ],
)
def test_prepare_bump_follows_the_commit_titles(
    repo: Repo, subjects: list[str], service_app: str, lib: str, section: list[str]
) -> None:
    _release_everything_at_distance_zero(repo)
    for subject in subjects:
        _land(repo, subject, "attribution-lib", "service-app")

    assert _prepare(repo, "rc") == 0

    literals = _literals(repo)
    assert (literals["service-app"], literals["attribution-lib"]) == (service_app, lib)
    assert _changelog_sections(repo, "service-app")[service_app] == section
    assert _changelog_sections(repo, "attribution-lib")[lib] == section


@pytest.mark.parametrize(
    ("subject", "bump", "first_rc", "second_rc"),
    [
        ("fix(api): one (#1)", "minor", "2.1.0rc1", "2.1.0rc2"),
        ("feat(api): one (#1)", "patch", "2.0.1rc1", "2.0.1rc2"),
    ],
    ids=["above-the-titles", "below-the-titles"],
)
def test_prepare_bump_override_holds_on_the_next_rc(
    repo: Repo, subject: str, bump: str, first_rc: str, second_rc: str
) -> None:
    _release_everything_at_distance_zero(repo)
    _land(repo, subject, "service-app")
    assert _prepare(repo, "rc", "--bump", f"service-app={bump}") == 0
    assert _literals(repo)["service-app"] == first_rc

    _merge_and_tag(repo)
    _land(repo, "fix(api): two (#2)", "service-app")
    assert _prepare(repo, "rc") == 0
    assert _literals(repo)["service-app"] == second_rc


def test_prepare_lib_fix_releases_dependents_with_a_dependencies_section(
    repo: Repo,
) -> None:
    _release_everything_at_distance_zero(repo)
    _land(repo, "fix(lib): handle y (#1)", "attribution-lib")

    assert _prepare(repo, "rc") == 0

    assert _literals(repo) == {
        "attribution-lib": "0.5.1rc1",
        "service-app": "2.0.1rc1",
        "blueprint": "0.2.1rc1",
    }
    heading, bump = _changelog_sections(repo, "service-app")["2.0.1rc1"]
    assert heading == "### Dependencies"
    assert "attribution-lib" in bump and "0.5.1rc1" in bump

    _merge_and_tag(repo)
    assert _prepare(repo, "stable") == 0
    heading, bump = _changelog_sections(repo, "service-app")["2.0.1"]
    assert heading == "### Dependencies"
    assert "0.5.1" in bump and "rc" not in bump


def test_prepare_warns_on_mis_titled_commit_and_revert(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    _release_everything_at_distance_zero(repo)
    _land(repo, "Update the handler", "service-app")
    _land(repo, "revert: undo the handler (#5)", "service-app")

    assert _prepare(repo, "rc") == 0

    assert _literals(repo)["service-app"] == "2.0.1rc1"
    assert _changelog_sections(repo, "service-app")["2.0.1rc1"] == []
    out = capsys.readouterr().out
    assert "Update the handler" in out and "revert: undo the handler (#5)" in out


def test_prepare_writes_nothing_without_a_component_change(
    repo: Repo,
) -> None:
    _release_everything_at_distance_zero(repo)
    repo.write("docs/y", "")
    repo.commit("docs: reword")
    assert _prepare(repo, "rc") == 0
    assert release_git.git(repo.path, "status", "--porcelain") == ""


def test_only_stable_tags_at_head_get_a_page_with_their_changelog_section(
    repo: Repo,
) -> None:
    repo.write(
        "service/attribution-lib/CHANGELOG.md",
        "# Changelog\n\n## [0.5.0] - 2026-01-02\n\nnew\n\n## [0.4.0] - 2026-01-01\n\nold\n",
    )
    repo.write("blueprint/CHANGELOG.md", "# Changelog\n\n## [0.2.0]\n\nfirst\n")
    repo.commit("release")
    repo.tag("attribution-lib-v0.5.0")
    repo.tag("service-app-v2.0.0-rc.1")
    repo.tag("blueprint-v0.2.0")

    pages = release_pages.stable_pages_at_head(repo.path)

    assert [(p.tag, p.notes, p.latest) for p in pages] == [
        ("attribution-lib-v0.5.0", "new", False),
        ("blueprint-v0.2.0", "first", True),
    ]


@dataclass
class TaggingRepo(Repo):
    def out(self, *args: str) -> str:
        return subprocess.run(
            ["git", *args], cwd=self.path, check=True, capture_output=True, text=True
        ).stdout.strip()

    def origin_tags(self) -> dict[str, str]:
        """Tag name -> commit it points at, as origin sees it."""
        tags: dict[str, str] = {}
        for line in self.out("ls-remote", "--tags", "origin").splitlines():
            sha, _, ref = line.partition("\t")
            if ref.endswith("^{}"):
                tags[ref.removeprefix("refs/tags/").removesuffix("^{}")] = sha
        return tags

    def bump(self, component: str, literal: str) -> None:
        self.set_literal(component, literal)
        self.add_changelog(component, literal)

    def push_rows(self) -> list[release_tag.TagRow]:
        return release_tag.tag_push(self.path, self.out("rev-parse", "base"))

    def push_outcomes(self) -> dict[str, str]:
        return {r.component: r.outcome for r in self.push_rows()}


@pytest.fixture
def tagging_repo(repo: Repo, tmp_path_factory: pytest.TempPathFactory) -> TaggingRepo:
    r = TaggingRepo(repo.path)
    for relpath in release_tag.HELPER_FILES.values():
        (r.path / relpath).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(WORKTREE / relpath, r.path / relpath)
    r.commit("build-version helpers")
    origin = tmp_path_factory.mktemp("origin")
    r.git("init", "--bare", str(origin))
    r.git("remote", "add", "origin", str(origin))
    r.git("push", "origin", "main")
    r.mark_base()
    return r


def test_moved_literal_is_tagged_once_and_a_rerun_is_done(
    tagging_repo: TaggingRepo,
) -> None:
    tagging_repo.bump("attribution-lib", "0.5.0")
    tagging_repo.commit("bump lib")
    argv = [
        "tag",
        "--repo",
        str(tagging_repo.path),
        "--before",
        tagging_repo.out("rev-parse", "base"),
    ]

    assert release.main(argv) == 0
    assert tagging_repo.push_outcomes() == {
        "attribution-lib": "DONE",
        "service-app": "NOOP",
        "blueprint": "NOOP",
    }
    assert release.main(argv) == 0
    head = tagging_repo.out("rev-parse", "HEAD")
    assert tagging_repo.origin_tags() == {"attribution-lib-v0.5.0": head}
    assert tagging_repo.out("cat-file", "-t", "attribution-lib-v0.5.0") == "tag"


def test_tag_already_on_origin_at_another_commit_fails(
    tagging_repo: TaggingRepo,
) -> None:
    tagging_repo.tag("attribution-lib-v0.5.0")
    tagging_repo.git("push", "origin", "attribution-lib-v0.5.0")
    tagging_repo.git("tag", "-d", "attribution-lib-v0.5.0")
    before = tagging_repo.origin_tags()
    tagging_repo.bump("attribution-lib", "0.5.0")
    tagging_repo.commit("bump lib")

    assert tagging_repo.push_outcomes()["attribution-lib"] == "FAIL"
    assert tagging_repo.origin_tags() == before


@pytest.mark.parametrize(
    ("literal", "expected"),
    [
        (
            "0.3.0",
            {"attribution-lib": "SKIP", "service-app": "NOOP", "blueprint": "NOOP"},
        ),
        (
            None,
            {"attribution-lib": "NOOP", "service-app": "NOOP", "blueprint": "NOOP"},
        ),
    ],
    ids=["decreased", "unchanged"],
)
def test_push_without_a_release_tags_nothing(
    tagging_repo: TaggingRepo,
    literal: Optional[str],
    expected: dict[str, str],
) -> None:
    if literal is not None:
        tagging_repo.bump("attribution-lib", literal)
        tagging_repo.commit("change lib")

    rows = tagging_repo.push_rows()
    assert {r.component: r.outcome for r in rows} == expected
    assert release.render_tag(rows).splitlines()[0] == "nothing to tag"
    assert tagging_repo.origin_tags() == {}


def test_bundle_violation_fails_the_consumer_and_tags_nothing_for_it(
    tagging_repo: TaggingRepo,
) -> None:
    tagging_repo.bump("service-app", "2.0.0")
    tagging_repo.commit("bump service-app over unreleased lib")

    assert tagging_repo.push_outcomes()["service-app"] == "FAIL"
    assert tagging_repo.origin_tags() == {}


def test_rc_literal_gets_an_rc_tag(tagging_repo: TaggingRepo) -> None:
    tagging_repo.bump("attribution-lib", "0.5.0")
    tagging_repo.bump("service-app", "2.0.0rc1")
    tagging_repo.commit("release lib and service-app rc")

    outcomes = tagging_repo.push_outcomes()
    assert outcomes["attribution-lib"] == outcomes["service-app"] == "TAGGED"
    assert set(tagging_repo.origin_tags()) == {
        "attribution-lib-v0.5.0",
        "service-app-v2.0.0-rc.1",
    }


def test_lib_release_with_a_changed_dependant_tags_nothing_and_exits_1(
    tagging_repo: TaggingRepo,
) -> None:
    _release_everything_at_distance_zero(tagging_repo)
    tagging_repo.write("service/service-app/x", "")
    tagging_repo.commit("touch service-app")
    tagging_repo.bump("attribution-lib", "0.5.1")
    tagging_repo.commit("bump lib only")

    outcomes = tagging_repo.push_outcomes()
    assert outcomes["attribution-lib"] == outcomes["service-app"] == "FAIL"
    argv = ["tag", "--repo", str(tagging_repo.path), "--before", "base"]
    assert release.main(argv) == 1
    assert tagging_repo.origin_tags() == {}


def test_branch_creation_push_is_a_noop_and_tags_nothing(
    tagging_repo: TaggingRepo,
) -> None:
    tagging_repo.bump("attribution-lib", "0.5.0")
    tagging_repo.commit("bump lib")
    before = "0" * 40

    rows = release_tag.tag_push(tagging_repo.path, before)

    assert {r.outcome for r in rows} == {"NOOP"}
    argv = ["tag", "--repo", str(tagging_repo.path), "--before", before]
    assert release.main(argv) == 0
    assert tagging_repo.origin_tags() == {}


@pytest.mark.parametrize("blueprint_literal", ["0.2.0", "0.2.0.dev1"])
def test_unreleasable_component_blocks_the_other_tags(
    tagging_repo: TaggingRepo, blueprint_literal: str
) -> None:
    tagging_repo.tag("blueprint-v0.2.0")
    tagging_repo.git("push", "origin", "blueprint-v0.2.0")
    tagging_repo.git("tag", "-d", "blueprint-v0.2.0")
    before = tagging_repo.origin_tags()
    tagging_repo.bump("attribution-lib", "0.5.0")
    tagging_repo.bump("service-app", "2.0.0")
    tagging_repo.bump("blueprint", blueprint_literal)
    tagging_repo.commit("release everything")

    assert set(tagging_repo.push_outcomes().values()) == {"FAIL"}
    assert tagging_repo.origin_tags() == before
