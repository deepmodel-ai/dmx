"""Which `commit` skill a session loads when two shared sources are declared.

Reported issue: with a team source and the org defaults both declared, dmx
used the bundled `commit` skill instead of the org's. These tests lock real
local git repos with `update_shared_sources` (what `/dmx/update-shared-sources`
calls) and load the skill with the `get_skill_definition` MCP tool (what the
`dev` loop's `commit` step calls), so they run the same path a session does.

`TestPrecedence` is the behaviour the report expects. `TestUnlockedSource`
is the bug (GH-167): a declared source with no lock entry used to be skipped
without a word, so the bundled skill, loop or validator ran. Now the lookup
names the source and says to run `/dmx/update-shared-sources`.
"""

from __future__ import annotations

import subprocess
from typing import TYPE_CHECKING

import pytest
from fastmcp import Client

from dmx.loop_tools import list_skills
from dmx.server import create_app
from dmx.shared_sources import read_lock
from dmx.sync_runner import update_shared_sources
from dmx.validator_runner import ValidatorRunError, resolve_validator_path

if TYPE_CHECKING:
    from pathlib import Path

ORG = "dmx-org-defaults"
TEAM = "apps-sdlc"

ORG_MARKER = "ORG-COMMIT-SKILL"
TEAM_MARKER = "TEAM-COMMIT-SKILL"
# The first line of the bundled src/dmx/skills/utility/dmx-commit.md body.
BUNDLED_MARKER = "You are creating a git commit. Follow every step in order."


def _git(root: Path, *args: str) -> str:
    result = subprocess.run(["git", *args], cwd=root, check=True, capture_output=True, text=True)
    return result.stdout.strip()


def _commit_files(root: Path, files: dict[str, str | None]) -> str:
    for rel, content in files.items():
        path = root / rel
        if content is None:
            path.unlink()
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "update")
    return _git(root, "rev-parse", "HEAD")


def _source_repo(root: Path, files: dict[str, str]) -> Path:
    root.mkdir(parents=True)
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.email", "test@example.com")
    _git(root, "config", "user.name", "Test")
    _commit_files(root, files)
    return root


def _skill(marker: str) -> str:
    header = f"---\nname: commit\ndescription: {marker} commit skill\n---\n"
    return header + f"{marker}: write the commit.\n"


def _other(name: str) -> str:
    return f"---\ndescription: {name}\n---\nDo {name}.\n"


def _app(tmp_path: Path, team: Path, org: Path) -> Path:
    """An app repo declaring the team source first (higher precedence), then the org's."""
    app = tmp_path / "app"
    (app / ".dmx").mkdir(parents=True)
    (app / ".dmx" / "shared-sources.yaml").write_text(
        "shared_sources:\n"
        f"  - name: {TEAM}\n    source: git::{team}?ref=main\n"
        f"  - name: {ORG}\n    source: git::{org}?ref=main\n",
        encoding="utf-8",
    )
    return app


async def _load_commit(app: Path) -> str:
    async with Client(create_app()) as client:
        result = await client.call_tool(
            "get_skill_definition", {"workspace_root": str(app), "name": "commit"}
        )
    return str(result.data)


def _which(body: str) -> str:
    markers = {"org": ORG_MARKER, "team": TEAM_MARKER, "bundled": BUNDLED_MARKER}
    found = [label for label, marker in markers.items() if marker in body]
    return found[0] if len(found) == 1 else f"unclear: {body[:200]!r}"


class TestPrecedence:
    @pytest.mark.asyncio
    async def test_org_commit_wins_when_the_team_does_not_define_it(self, tmp_path: Path) -> None:
        team = _source_repo(tmp_path / "team", {"skills/deploy.md": _other("deploy")})
        org = _source_repo(tmp_path / "org", {"skills/commit.md": _skill(ORG_MARKER)})
        app = _app(tmp_path, team, org)

        report = update_shared_sources(app)

        assert report.failures == []
        assert set(read_lock(app)) == {TEAM, ORG}
        assert _which(await _load_commit(app)) == "org"
        assert f"commit ({ORG}) (overrides bundled /dmx/commit" in list_skills(app)

    @pytest.mark.asyncio
    async def test_team_commit_overrides_the_org(self, tmp_path: Path) -> None:
        team = _source_repo(tmp_path / "team", {"skills/commit.md": _skill(TEAM_MARKER)})
        org = _source_repo(tmp_path / "org", {"skills/commit.md": _skill(ORG_MARKER)})
        app = _app(tmp_path, team, org)

        report = update_shared_sources(app)

        assert report.failures == []
        assert _which(await _load_commit(app)) == "team"
        assert f"commit ({TEAM})" in list_skills(app)

    @pytest.mark.asyncio
    async def test_bundled_commit_when_neither_defines_it(self, tmp_path: Path) -> None:
        team = _source_repo(tmp_path / "team", {"skills/deploy.md": _other("deploy")})
        org = _source_repo(tmp_path / "org", {"skills/review-checklist.md": _other("review")})
        app = _app(tmp_path, team, org)

        report = update_shared_sources(app)

        assert report.failures == []
        assert _which(await _load_commit(app)) == "bundled"

    @pytest.mark.asyncio
    async def test_folder_and_prefixed_shapes_resolve_too(self, tmp_path: Path) -> None:
        team = _source_repo(tmp_path / "team", {"skills/deploy.md": _other("deploy")})
        org = _source_repo(tmp_path / "org", {"skills/dmx-commit/SKILL.md": _skill(ORG_MARKER)})
        app = _app(tmp_path, team, org)

        update_shared_sources(app)

        assert _which(await _load_commit(app)) == "org"

    @pytest.mark.asyncio
    async def test_a_new_org_commit_needs_the_source_named_on_refresh(self, tmp_path: Path) -> None:
        """A plain refresh keeps every locked commit, so a floating `?ref=main`
        does not pick up a `commit` skill the org added after the first lock.
        This is by design (GH-85), and looks the same as the reported bug."""
        team = _source_repo(tmp_path / "team", {"skills/deploy.md": _other("deploy")})
        org = _source_repo(tmp_path / "org", {"skills/review-checklist.md": _other("review")})
        app = _app(tmp_path, team, org)
        update_shared_sources(app)
        new_org_head = _commit_files(org, {"skills/commit.md": _skill(ORG_MARKER)})

        plain = update_shared_sources(app)

        assert plain.changes == [] and sorted(plain.unchanged) == sorted([TEAM, ORG])
        assert _which(await _load_commit(app)) == "bundled"

        named = update_shared_sources(app, names=[ORG])

        assert [change.name for change in named.changes] == [ORG]
        assert read_lock(app)[ORG].commit == new_org_head
        assert _which(await _load_commit(app)) == "org"

    @pytest.mark.asyncio
    async def test_removing_both_overrides_falls_back_to_bundled(self, tmp_path: Path) -> None:
        team = _source_repo(tmp_path / "team", {"skills/commit.md": _skill(TEAM_MARKER)})
        org = _source_repo(tmp_path / "org", {"skills/commit.md": _skill(ORG_MARKER)})
        app = _app(tmp_path, team, org)
        update_shared_sources(app)
        assert _which(await _load_commit(app)) == "team"

        _commit_files(team, {"skills/commit.md": None, "skills/deploy.md": _other("deploy")})
        update_shared_sources(app, update_all=True)
        assert _which(await _load_commit(app)) == "org"

        _commit_files(org, {"skills/commit.md": None, "skills/review.md": _other("review")})
        update_shared_sources(app, update_all=True)
        assert _which(await _load_commit(app)) == "bundled"


def _says_unlocked(message: str, name: str = ORG) -> bool:
    return (
        f"`{name}` is in `.dmx/shared-sources.yaml` but not in `.dmx/shared-sources.lock`"
        in message
        and "/dmx/update-shared-sources" in message
    )


async def _call(app: Path, tool: str, **args: str) -> str:
    async with Client(create_app()) as client:
        result = await client.call_tool(tool, {"workspace_root": str(app), **args})
    return str(result.data)


class TestUnlockedSource:
    """GH-167: a declared source with no lock entry is reported, not skipped."""

    @pytest.mark.asyncio
    async def test_sources_declared_but_never_locked(self, tmp_path: Path) -> None:
        team = _source_repo(tmp_path / "team", {"skills/deploy.md": _other("deploy")})
        org = _source_repo(tmp_path / "org", {"skills/commit.md": _skill(ORG_MARKER)})
        app = _app(tmp_path, team, org)  # no update_shared_sources

        body = await _load_commit(app)

        assert _which(body) != "bundled"
        assert body.startswith("Error reading shared sources:")
        # The first unlocked source in declared order is the one named.
        assert _says_unlocked(body, TEAM)

    @pytest.mark.asyncio
    async def test_org_source_whose_refresh_failed(self, tmp_path: Path) -> None:
        """The org copies dmx's own layout, `skills/utility/commit.md`. The
        refresh rejects it and writes no lock entry for the org. Loading
        `commit` then names the org instead of loading the bundled skill."""
        team = _source_repo(tmp_path / "team", {"skills/deploy.md": _other("deploy")})
        org = _source_repo(tmp_path / "org", {"skills/utility/commit.md": _skill(ORG_MARKER)})
        app = _app(tmp_path, team, org)

        report = update_shared_sources(app)

        assert len(report.failures) == 1 and ORG in report.failures[0]
        assert ORG not in read_lock(app)
        body = await _load_commit(app)
        assert _which(body) != "bundled"
        assert _says_unlocked(body)
        assert _says_unlocked(list_skills(app))

    @pytest.mark.asyncio
    async def test_the_update_still_reports_the_failed_source(self, tmp_path: Path) -> None:
        """Collision detection runs after the lock is written. It skips the
        source that just failed rather than raising on it."""
        team = _source_repo(tmp_path / "team", {"skills/deploy.md": _other("deploy")})
        org = _source_repo(tmp_path / "org", {"skills/utility/commit.md": _skill(ORG_MARKER)})
        app = _app(tmp_path, team, org)

        message = await _call(app, "update_shared_sources")

        assert f"✅ `{TEAM}` locked at" in message
        assert f"❌ `{ORG}`:" in message
        assert "Next: commit the lock" in message

    @pytest.mark.asyncio
    async def test_a_loop_from_an_unlocked_source(self, tmp_path: Path) -> None:
        """The org overrides the bundled `dev` loop, and its refresh failed
        (see above). `run_loop` names the org instead of starting the bundled loop."""
        team = _source_repo(tmp_path / "team", {"skills/deploy.md": _other("deploy")})
        org = _source_repo(
            tmp_path / "org", {"skills/utility/commit.md": _skill(ORG_MARKER), "loops/dev.yaml": ""}
        )
        app = _app(tmp_path, team, org)
        assert ORG in update_shared_sources(app).failures[0]

        message = await _call(app, "run_loop", name="dev")

        assert message.startswith("Error loading loop config 'dev':")
        assert _says_unlocked(message)

    def test_a_validator_from_an_unlocked_source(self, tmp_path: Path) -> None:
        """The org overrides the bundled `run_tests` validator, and its refresh
        failed. Resolving it names the org instead of returning the bundled one."""
        team = _source_repo(tmp_path / "team", {"skills/deploy.md": _other("deploy")})
        org = _source_repo(
            tmp_path / "org",
            {"skills/utility/commit.md": _skill(ORG_MARKER), "validators/run_tests.py": ""},
        )
        app = _app(tmp_path, team, org)
        assert ORG in update_shared_sources(app).failures[0]

        with pytest.raises(ValidatorRunError) as excinfo:
            resolve_validator_path("run_tests", app)

        assert _says_unlocked(str(excinfo.value))

    @pytest.mark.asyncio
    async def test_a_vendored_05_copy_still_resolves(self, tmp_path: Path) -> None:
        """A 0.5 repo with `.dmx/vendor/<name>/` and no lock keeps using it."""
        team = _source_repo(tmp_path / "team", {"skills/deploy.md": _other("deploy")})
        org = _source_repo(tmp_path / "org", {"skills/review.md": _other("review")})
        app = _app(tmp_path, team, org)
        for name in (TEAM, ORG):
            (app / ".dmx" / "vendor" / name / "skills").mkdir(parents=True)
        (app / ".dmx" / "vendor" / ORG / "skills" / "commit.md").write_text(
            _skill(ORG_MARKER), encoding="utf-8"
        )

        assert _which(await _load_commit(app)) == "org"
