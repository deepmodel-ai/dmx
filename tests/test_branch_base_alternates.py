"""Tickets that start from more than one base branch (GH-168).

The repo here is set up like gitflow: ``develop`` is ``branch_base``, and
``release/*`` branches are alternates. ``release/2.4`` carries a commit
``develop`` doesn't have, and ``develop`` moved on after it was cut, which is
what makes a ticket's base matter: measured against the wrong integration
branch, a ticket picks up the other branch's commits as its own.
"""

from __future__ import annotations

import importlib.resources as pkg
import subprocess
from pathlib import Path

import pytest

from dmx.branch_roles import (
    allowed_bases_text,
    base_alternates_unreadable,
    is_allowed_base,
    is_protected_branch,
    ticket_base,
)
from dmx.catalog import SkillDefinition, load_skills
from dmx.context_tools import build_context
from dmx.job_pruning import _blocked as prune_blocked
from dmx.layout_migration import _blocked as migration_blocked
from dmx.loop_tools import _commit_dmx_state, _on_protected_branch, _start_loop
from dmx.setup_check import branch_plan, check_setup, render
from dmx.sync_runner import require_non_base_branch_error
from dmx.ticket_components import changed_files

RELEASES = '["release/*"]'


def _git(root: Path, *args: str) -> str:
    result = subprocess.run(["git", *args], cwd=root, check=True, capture_output=True, text=True)
    return result.stdout.strip()


def _write(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _commit(root: Path, rel: str, text: str, message: str) -> None:
    _write(root, rel, text)
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", message)


def _config(branch_base_alternates: str | None) -> str:
    extra = (
        f"branch_base_alternates:      {branch_base_alternates}   # gitflow release branches\n"
        if branch_base_alternates
        else ""
    )
    return (
        "# Project config\n\n"
        "ticketing:          none\n"
        "branch_base:        develop\n"
        f"{extra}"
        "production_branch:  main\n"
    )


def _repo(tmp_path: Path, branch_base_alternates: str | None = RELEASES) -> Path:
    """``develop`` and ``release/2.4`` on a local origin, with two components."""
    origin = tmp_path / "origin.git"
    root = tmp_path / "app"
    subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True)
    root.mkdir()
    _git(root, "init", "-q", "-b", "develop")
    _git(root, "config", "user.email", "test@example.com")
    _git(root, "config", "user.name", "Test")
    _git(root, "remote", "add", "origin", str(origin))
    _write(root, ".dmx/config.md", _config(branch_base_alternates))
    _write(
        root,
        ".dmx/components/exports/component.yaml",
        'description: Exports\npaths: ["svc/exports/**"]\n',
    )
    _write(
        root,
        ".dmx/components/billing/component.yaml",
        'description: Billing\npaths: ["svc/billing/**"]\n',
    )
    _commit(root, "README.md", "app\n", "setup")
    _git(root, "push", "-q", "-u", "origin", "develop")
    # A fix for 2.4 lands on its release branch only.
    _git(root, "checkout", "-q", "-b", "release/2.4")
    _commit(root, "svc/exports/csv.go", "package exports\n", "2.4: CSV export")
    _git(root, "push", "-q", "-u", "origin", "release/2.4")
    # Feature work moves develop on.
    _git(root, "checkout", "-q", "develop")
    _commit(root, "svc/billing/invoice.go", "package billing\n", "develop: invoices")
    _git(root, "push", "-q", "origin", "develop")
    return root


def _ticket(root: Path, *, base: str | None, from_branch: str = "release/2.4") -> None:
    """A ticket cut from *from_branch* that changes one file, its spec naming *base*."""
    branch = "feature-gh-1-export-timeout"
    _git(root, "checkout", "-q", "-b", branch, f"origin/{from_branch}")
    base_line = f"base: {base}\n" if base else ""
    _write(
        root,
        ".dmx/jobs/gh-1/spec.md",
        f"---\nticket: gh-1\nbranch: {branch}\n{base_line}summary: Export timeout\n---\n# Spec\n",
    )
    _commit(root, "svc/exports/timeout.go", "package exports\n", "timeout")


class TestWhichBranchesAreBases:
    def test_branch_base_and_pattern_matches_are_allowed(self, tmp_path: Path) -> None:
        root = _repo(tmp_path)

        assert is_allowed_base(root, "develop")
        assert is_allowed_base(root, "release/2.4")
        assert is_allowed_base(root, "release/2.3.1")
        assert not is_allowed_base(root, "feature-gh-1-export-timeout")
        assert not is_allowed_base(root, "releases")
        assert allowed_bases_text(root) == "`develop` or a branch matching `release/*`"

    def test_without_branch_base_alternates_only_branch_base_is_allowed(
        self, tmp_path: Path
    ) -> None:
        root = _repo(tmp_path, branch_base_alternates=None)

        assert is_allowed_base(root, "develop")
        assert not is_allowed_base(root, "release/2.4")
        assert allowed_bases_text(root) == "`develop`"

    def test_a_plain_name_works_as_well_as_a_pattern(self, tmp_path: Path) -> None:
        root = _repo(tmp_path, branch_base_alternates="[release/2.4, staging]")

        assert is_allowed_base(root, "release/2.4")
        assert is_allowed_base(root, "staging")
        assert not is_allowed_base(root, "release/2.5")

    def test_every_base_and_production_are_protected(self, tmp_path: Path) -> None:
        root = _repo(tmp_path)

        assert is_protected_branch(root, "develop")
        assert is_protected_branch(root, "release/2.4")
        assert is_protected_branch(root, "main")
        assert not is_protected_branch(root, "feature-gh-1-export-timeout")
        assert not is_protected_branch(root, None)


class TestStartingATicket:
    def test_spec_loop_starts_from_a_release_branch_and_names_it(self, tmp_path: Path) -> None:
        root = _repo(tmp_path)
        _git(root, "checkout", "-q", "release/2.4")

        message = _start_loop(root, "spec").message

        assert "get_skill_definition" in message
        assert "Base branch: `release/2.4`" in message

    def test_spec_loop_on_branch_base_names_it_too(self, tmp_path: Path) -> None:
        root = _repo(tmp_path)

        message = _start_loop(root, "spec").message

        assert "Base branch: `develop`" in message

    def test_spec_loop_refuses_other_branches_and_lists_the_allowed_ones(
        self, tmp_path: Path
    ) -> None:
        root = _repo(tmp_path)
        _git(root, "checkout", "-q", "-b", "scratch")

        message = _start_loop(root, "spec").message

        assert "Cannot start the `spec` loop from `scratch`" in message
        assert "`develop` or a branch matching `release/*`" in message
        assert "Ask the developer which of these the work belongs on" in message
        assert "git checkout" not in message
        assert "get_skill_definition" not in message

    def test_without_branch_base_alternates_a_release_branch_is_refused_as_before(
        self, tmp_path: Path
    ) -> None:
        root = _repo(tmp_path, branch_base_alternates=None)
        _git(root, "checkout", "-q", "release/2.4")

        message = _start_loop(root, "spec").message

        assert "Cannot start the `spec` loop from `release/2.4`" in message
        assert "Check out `develop` (`git checkout develop`)" in message
        assert "Ask the developer" not in message
        assert "get_skill_definition" not in message

    def test_loops_on_an_existing_ticket_get_no_base_line(self, tmp_path: Path) -> None:
        root = _repo(tmp_path)
        _ticket(root, base="release/2.4")

        message = _start_loop(root, "plan").message

        assert "get_skill_definition" in message
        assert "Base branch:" not in message


class TestTheTicketsChanges:
    def test_changes_are_measured_from_the_tickets_base(self, tmp_path: Path) -> None:
        root = _repo(tmp_path)
        _ticket(root, base="release/2.4")

        assert ticket_base(root) == "release/2.4"
        assert changed_files(root) == ("svc/exports/timeout.go",)

    def test_a_spec_without_base_uses_branch_base(self, tmp_path: Path) -> None:
        """Before GH-168: a ticket cut from the release counted the release's commits."""
        root = _repo(tmp_path)
        _ticket(root, base=None)

        assert ticket_base(root) == "develop"
        assert changed_files(root) == ("svc/exports/csv.go", "svc/exports/timeout.go")

    def test_on_an_alternate_itself_nothing_counts_as_changed(self, tmp_path: Path) -> None:
        """Eval run 7: before a ticket exists, the alternate's own commits aren't changes."""
        root = _repo(tmp_path)
        _git(root, "checkout", "-q", "release/2.4")

        assert ticket_base(root) == "release/2.4"
        assert changed_files(root) == ()
        report = render(check_setup(root), branch_plan(root))
        assert "Base:" not in report
        assert "exports (changed files)" not in report

    def test_the_spec_loop_on_an_alternate_names_no_component(self, tmp_path: Path) -> None:
        root = _repo(tmp_path)
        _git(root, "checkout", "-q", "release/2.4")

        message = _start_loop(root, "spec").message

        assert "exports" not in message.split("LOOP RUNTIME", 1)[0]

    def test_on_a_scratch_branch_with_no_ticket_branch_base_is_used(self, tmp_path: Path) -> None:
        root = _repo(tmp_path)
        _git(root, "checkout", "-q", "-b", "scratch", "origin/release/2.4")

        assert ticket_base(root) == "develop"

    def test_get_context_returns_the_base(self, tmp_path: Path) -> None:
        root = _repo(tmp_path)
        _ticket(root, base="release/2.4")

        context = build_context(root)

        assert context["base_branch"] == "release/2.4"
        assert [c["id"] for c in context["components"]] == ["exports"]

    def test_dmx_check_shows_the_base_and_only_the_tickets_component(self, tmp_path: Path) -> None:
        root = _repo(tmp_path)
        _ticket(root, base="release/2.4")

        report = render(check_setup(root), branch_plan(root))

        assert "i tickets can also start from: release/*" in report
        assert "  Base:       release/2.4" in report
        assert "exports (changed files)" in report
        assert "billing" not in report.split("This branch", 1)[1]


class TestNothingCommitsToABase:
    def test_a_release_branch_gets_no_direct_dmx_commits(self, tmp_path: Path) -> None:
        root = _repo(tmp_path)
        _git(root, "checkout", "-q", "release/2.4")
        _write(root, ".dmx/jobs/x/state.json", "{}\n")
        head = _git(root, "rev-parse", "HEAD")

        warning = _commit_dmx_state(root, "chore: sync loop state")

        assert _on_protected_branch(root)
        assert warning is not None
        assert "current branch is protected" in warning
        assert _git(root, "rev-parse", "HEAD") == head

    def test_pruning_migration_and_shared_sources_refuse_a_release_branch(
        self, tmp_path: Path
    ) -> None:
        root = _repo(tmp_path)
        _git(root, "checkout", "-q", "release/2.4")

        assert "protected branch" in (prune_blocked(root) or "")
        assert "protected branch" in (migration_blocked(root) or "")
        assert "release/2.4" in (require_non_base_branch_error(root) or "")

    def test_a_ticket_branch_is_not_protected(self, tmp_path: Path) -> None:
        root = _repo(tmp_path)
        _ticket(root, base="release/2.4")

        assert not _on_protected_branch(root)
        assert prune_blocked(root) is None
        assert require_non_base_branch_error(root) is None


class TestCheckingTheSetting:
    def test_an_unquoted_leading_star_is_reported(self, tmp_path: Path) -> None:
        root = _repo(tmp_path, branch_base_alternates="*-release")

        assert base_alternates_unreadable(root)
        report = render(check_setup(root), branch_plan(root))
        assert "✗ branch_base_alternates in .dmx/config.md is not a list dmx can read" in report

    @pytest.mark.parametrize("pattern", ['["*"]', '["feature-*"]'])
    def test_a_pattern_that_matches_ticket_branches_warns(
        self, tmp_path: Path, pattern: str
    ) -> None:
        root = _repo(tmp_path, branch_base_alternates=pattern)

        lines = [finding.line() for finding in check_setup(root)]

        assert any(line.startswith("! branch_base_alternates pattern") for line in lines)

    def test_release_pattern_raises_no_warning(self, tmp_path: Path) -> None:
        root = _repo(tmp_path)

        levels = {
            finding.level
            for finding in check_setup(root)
            if "branch_base_alternates" in finding.text
        }

        assert levels == set()


def _bundled_skills() -> dict[str, SkillDefinition]:
    root = Path(str(pkg.files("dmx") / "skills"))
    return {skill.name: skill for skill in load_skills(root)}


class TestSkillsKnowTheAlternates:
    """The agent-side half: skills that pick a branch read the ticket's base."""

    @pytest.mark.parametrize("name", ["release-merge", "draft-release-note", "create-release"])
    def test_release_skills_take_an_optional_source(self, name: str) -> None:
        skill = _bundled_skills()[name]

        source = [arg for arg in skill.arguments if arg.name == "source"]
        assert source
        assert not source[0].required
        assert "branch_base_alternates" in source[0].description

    @pytest.mark.parametrize("name", ["release-merge", "draft-release-note"])
    def test_source_defaults_to_the_current_integration_branch_else_asks(self, name: str) -> None:
        body = _bundled_skills()[name].body

        assert (
            "if the current branch (`git branch --show-current`) is an integration branch" in body
        )
        assert (
            "which isn't an integration branch. Which branch should this release come from?" in body
        )
        assert "Store `source`: `{{source}}` when provided, else `branch_base`" not in body

    def test_release_notes_are_drafted_only_on_the_source(self) -> None:
        skills = _bundled_skills()

        draft = skills["draft-release-note"].body
        assert "If the current branch isn't `source`, stop" in draft
        merge = skills["release-merge"].body
        assert "git show origin/{source}:.dmx/releases/{{version}}.md" in merge

    def test_release_merge_merges_the_source_not_branch_base(self) -> None:
        body = _bundled_skills()["release-merge"].body

        assert "head:                  {source}" in body
        assert "head:                  {config.branch_base}" not in body

    def test_close_ticket_skips_the_back_merge_into_the_same_branch(self) -> None:
        body = _bundled_skills()["close-ticket"].body
        step = body[body.index("## Step 9") : body.index("## Step 10")]

        assert "Skip this step when `{config.production_branch}` is `{config.branch_base}`" in step
        assert "base:   {config.branch_base}" in step
        # Hotfixes are not pushed into alternates; that is the release process's job.
        assert "branch_base_alternates" not in step
        assert "cherry-pick" not in step

    @pytest.mark.parametrize("name", ["create-ticket", "derive-ticket", "create-branch", "hotfix"])
    def test_ticket_starting_skills_record_the_base(self, name: str) -> None:
        body = _bundled_skills()[name].body

        assert "\nbase: {" in body

    @pytest.mark.parametrize(
        "name",
        ["create-pr", "draft-pr-description", "validate", "sync-branch", "close-ticket", "status"],
    )
    def test_ticket_skills_read_the_base_from_the_spec(self, name: str) -> None:
        body = _bundled_skills()[name].body

        assert "`base`" in body
