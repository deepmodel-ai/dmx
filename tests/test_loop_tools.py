"""Tests for dmx.loop_tools._finish_loop — validator policy + repeat_until wiring.

``_finish_loop`` is a plain function (no MCP ``Context`` dependency), so it
can be exercised directly without mocking the MCP server plumbing.
"""

from __future__ import annotations

import importlib.resources as pkg
import subprocess
from typing import TYPE_CHECKING

import pytest

from dmx.loop_schema import LoopConfig
from dmx.loop_state import (
    LoopStatus,
    _replace_json,
    find_active_run,
    make_pending_job_id,
    read_state,
    write_initial_state,
    write_state,
)
from dmx.loop_tools import (
    _VALIDATION_TASKS,
    PendingJobPromotionError,
    _commit_dmx_state,
    _dependencies_note,
    _find_active,
    _finish_loop,
    _finish_loop_guarded,
    _maybe_promote_pending_job,
    _resolve_loop,
    _resolve_skill,
    _start_loop,
    loop_status_message,
    snapshot_loop_for_pr,
)
from dmx.shared_sources import SharedSourceError

if TYPE_CHECKING:
    from pathlib import Path

PASSING_VALIDATOR = """\
import json, sys
print(json.dumps({"pass": True, "message": "ok", "checks": [{"name": "check_a", "pass": True}]}))
sys.exit(0)
"""

FAILING_VALIDATOR = """\
import json, sys
print(json.dumps({"pass": False, "message": "bad", "checks": [{"name": "check_a", "pass": False}]}))
sys.exit(1)
"""


def _write_validator(workspace_root: Path, name: str, body: str) -> None:
    path = workspace_root / "validators" / f"{name}.py"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")


def _setup(tmp_path: Path, config: LoopConfig, job_id: str = "J", task_id: str = "T") -> Path:
    (tmp_path / ".dmx").mkdir(exist_ok=True)
    write_initial_state(tmp_path, config.name, job_id, task_id, config.skills)
    return tmp_path


def _allow_spec_loop_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, branch: str = "main"
) -> None:
    """Satisfy the spec loop's require_branch guard for tests that call
    _start_loop directly (no real git repo / .dmx/config.md in tmp_path)."""
    (tmp_path / ".dmx").mkdir(exist_ok=True)
    (tmp_path / ".dmx" / "config.md").write_text(f"branch_base: {branch}\n", encoding="utf-8")
    monkeypatch.setattr("dmx.loop_tools.current_branch", lambda _root: branch)


class TestFinishLoopWithoutRepeatUntil:
    def test_all_checks_pass_completes_and_chains(self, tmp_path: Path) -> None:
        config = LoopConfig.model_validate(
            {
                "name": "spec",
                "skills": ["create-ticket"],
                "validators": [{"tool": "v", "checks": [{"name": "check_a", "required": True}]}],
                "on_complete": {"on_success": {"trigger_loop": "plan"}},
            }
        )
        _write_validator(tmp_path, "v", PASSING_VALIDATOR)
        _setup(tmp_path, config)

        message = _finish_loop(tmp_path, "J", "spec", "T", config, {})

        assert "complete" in message.lower()
        assert "plan" in message
        state = read_state(tmp_path, "J", "spec", "T")
        assert state["status"] == LoopStatus.complete.value
        assert state["outcome"] == "success"

        # on_complete chains automatically — a freshly-started "plan" run is
        # now the active one (job id re-resolves to "unknown": no spec.md
        # or git repo in this bare tmp_path).
        active = find_active_run(tmp_path, "unknown")
        assert active is not None
        assert active[0] == "plan"

    def test_required_failure_with_fail_policy_has_no_active_run(self, tmp_path: Path) -> None:
        config = LoopConfig.model_validate(
            {
                "name": "spec",
                "skills": ["create-ticket"],
                "failure_handling": "fail",
                "validators": [{"tool": "v", "checks": [{"name": "check_a", "required": True}]}],
            }
        )
        _write_validator(tmp_path, "v", FAILING_VALIDATOR)
        _setup(tmp_path, config)

        message = _finish_loop(tmp_path, "J", "spec", "T", config, {})

        assert "paused" not in message.lower()
        assert find_active_run(tmp_path, "J") is None
        state = read_state(tmp_path, "J", "spec", "T")
        assert state["status"] == LoopStatus.failed.value

    def test_required_failure_with_pause_policy_stays_active(self, tmp_path: Path) -> None:
        config = LoopConfig.model_validate(
            {
                "name": "spec",
                "skills": ["create-ticket"],
                "failure_handling": "pause",
                "validators": [{"tool": "v", "checks": [{"name": "check_a", "required": True}]}],
            }
        )
        _write_validator(tmp_path, "v", FAILING_VALIDATOR)
        _setup(tmp_path, config)

        message = _finish_loop(tmp_path, "J", "spec", "T", config, {})

        assert "paused" in message.lower()
        assert find_active_run(tmp_path, "J") is not None
        state = read_state(tmp_path, "J", "spec", "T")
        assert state["status"] == LoopStatus.paused.value


class TestFinishLoopWithRepeatUntil:
    def _dev_config(self) -> LoopConfig:
        return LoopConfig.model_validate(
            {
                "name": "dev",
                "skills": ["implement-next-phase", "commit"],
                "repeat_until": "all_phases_complete",
                "validators": [{"tool": "v", "checks": [{"name": "check_a", "required": True}]}],
                "on_complete": {"on_success": {"trigger_loop": "validate"}},
            }
        )

    def test_condition_not_met_iterates(self, tmp_path: Path) -> None:
        config = self._dev_config()
        _write_validator(tmp_path, "v", PASSING_VALIDATOR)
        _setup(tmp_path, config)
        (tmp_path / ".dmx" / "jobs" / "J" / "tasks.md").write_text(
            "## Phase 1: X\n- [x] Done\n## Phase 2: Y\n- [ ] Not done\n", encoding="utf-8"
        )
        # Simulate having advanced past both skills already.
        from dmx.loop_state import write_state

        write_state(
            tmp_path,
            "J",
            "dev",
            "T",
            {
                "current_skill_index": 2,
                "skills_completed": ["implement-next-phase", "commit"],
            },
        )

        message = _finish_loop(tmp_path, "J", "dev", "T", config, {})

        assert "iterating" in message.lower()
        assert "implement-next-phase" in message
        assert find_active_run(tmp_path, "J") is not None
        state = read_state(tmp_path, "J", "dev", "T")
        assert state["status"] == LoopStatus.running.value
        assert state["iteration_count"] == 1
        assert state["current_skill_index"] == 0
        assert state["skills_completed"] == []

    def test_condition_met_completes_and_chains(self, tmp_path: Path) -> None:
        config = self._dev_config()
        _write_validator(tmp_path, "v", PASSING_VALIDATOR)
        _setup(tmp_path, config)
        (tmp_path / ".dmx" / "jobs" / "J" / "tasks.md").write_text(
            "## Phase 1: X\n- [x] Done\n## Phase 2: Y\n- [x] Also done\n", encoding="utf-8"
        )

        message = _finish_loop(tmp_path, "J", "dev", "T", config, {})

        assert "iterating" not in message.lower()
        assert "validate" in message
        state = read_state(tmp_path, "J", "dev", "T")
        assert state["status"] == LoopStatus.complete.value

        # on_complete chains automatically to the "validate" loop (job id
        # re-resolves to "unknown": no spec.md or git repo in this bare tmp_path).
        active = find_active_run(tmp_path, "unknown")
        assert active is not None
        assert active[0] == "validate"

    def test_repeated_iteration_increments_count(self, tmp_path: Path) -> None:
        config = self._dev_config()
        _write_validator(tmp_path, "v", PASSING_VALIDATOR)
        _setup(tmp_path, config)
        (tmp_path / ".dmx" / "jobs" / "J" / "tasks.md").write_text(
            "- [ ] Still not done\n", encoding="utf-8"
        )

        _finish_loop(tmp_path, "J", "dev", "T", config, {})
        state_after_first = read_state(tmp_path, "J", "dev", "T")
        assert state_after_first["iteration_count"] == 1

        _finish_loop(tmp_path, "J", "dev", "T", config, {})
        state_after_second = read_state(tmp_path, "J", "dev", "T")
        assert state_after_second["iteration_count"] == 2


class TestOnCompleteChaining:
    """on_complete.trigger_loop starts the next loop directly — no second
    run_loop round-trip required from the agent."""

    def test_no_trigger_loop_returns_terminal_message_and_has_no_active_run(
        self, tmp_path: Path
    ) -> None:
        config = LoopConfig.model_validate(
            {
                "name": "spec",
                "skills": ["create-ticket"],
                "validators": [{"tool": "v", "checks": [{"name": "check_a", "required": True}]}],
            }
        )
        _write_validator(tmp_path, "v", PASSING_VALIDATOR)
        _setup(tmp_path, config)

        message = _finish_loop(tmp_path, "J", "spec", "T", config, {})

        assert "complete" in message.lower()
        assert find_active_run(tmp_path, "J") is None

    def test_trigger_loop_starts_next_loop_with_fresh_task_id(self, tmp_path: Path) -> None:
        config = LoopConfig.model_validate(
            {
                "name": "spec",
                "skills": ["create-ticket"],
                "validators": [{"tool": "v", "checks": [{"name": "check_a", "required": True}]}],
                "on_complete": {"on_success": {"trigger_loop": "plan"}},
            }
        )
        _write_validator(tmp_path, "v", PASSING_VALIDATOR)
        _setup(tmp_path, config)

        message = _finish_loop(tmp_path, "J", "spec", "T", config, {})

        assert "chaining automatically" in message.lower()
        assert "get_skill_definition" in message
        assert "plan" in message

        # Chained "plan" loop job id re-resolves to "unknown": no spec.md or
        # git repo in this bare tmp_path.
        active = find_active_run(tmp_path, "unknown")
        assert active is not None
        loop_name, task_id = active
        assert loop_name == "plan"
        assert task_id != "T"

        next_state = read_state(tmp_path, "unknown", "plan", task_id)
        assert next_state["status"] == LoopStatus.running.value
        assert next_state["current_skill_index"] == 0

    def test_trigger_loop_applies_to_failure_outcome(self, tmp_path: Path) -> None:
        # trigger_loop targets "validate" rather than "spec": spec declares
        # require_branch, which would reject this chain — that guard is
        # covered separately (see TestBranchGuard), this test is purely
        # about chaining-on-failure mechanics.
        config = LoopConfig.model_validate(
            {
                "name": "dev",
                "skills": ["implement-next-phase"],
                "failure_handling": "fail",
                "validators": [{"tool": "v", "checks": [{"name": "check_a", "required": True}]}],
                "on_complete": {"on_failure": {"trigger_loop": "validate"}},
            }
        )
        _write_validator(tmp_path, "v", FAILING_VALIDATOR)
        _setup(tmp_path, config)

        message = _finish_loop(tmp_path, "J", "dev", "T", config, {})

        assert "chaining automatically" in message.lower()
        active = find_active_run(tmp_path, "unknown")
        assert active is not None
        assert active[0] == "validate"

    def test_unknown_trigger_loop_surfaces_error_without_crashing(self, tmp_path: Path) -> None:
        config = LoopConfig.model_validate(
            {
                "name": "spec",
                "skills": ["create-ticket"],
                "validators": [{"tool": "v", "checks": [{"name": "check_a", "required": True}]}],
                "on_complete": {"on_success": {"trigger_loop": "does-not-exist"}},
            }
        )
        _write_validator(tmp_path, "v", PASSING_VALIDATOR)
        _setup(tmp_path, config)

        message = _finish_loop(tmp_path, "J", "spec", "T", config, {})

        assert "error" in message.lower()
        assert "does-not-exist" in message

    def test_chaining_into_a_require_branch_loop_that_guard_blocks_reports_it_plainly(
        self, tmp_path: Path
    ) -> None:
        """If a (custom) on_complete config chains into a require_branch loop
        while still off its base branch, the message must not claim
        "chaining automatically" and then immediately contradict it with a
        rejection — report the finished loop's own success plainly instead."""
        config = LoopConfig.model_validate(
            {
                "name": "dev",
                "skills": ["implement-next-phase"],
                "validators": [{"tool": "v", "checks": [{"name": "check_a", "required": True}]}],
                "on_complete": {"on_success": {"trigger_loop": "spec"}},
            }
        )
        _write_validator(tmp_path, "v", PASSING_VALIDATOR)
        _setup(tmp_path, config)
        # No .dmx/config.md — the spec loop's require_branch guard can't
        # resolve branch_base, so it should block rather than start.

        message = _finish_loop(tmp_path, "J", "dev", "T", config, {})

        assert "complete" in message.lower()
        assert "chaining automatically" not in message.lower()
        assert "couldn't start" in message.lower()
        assert "cannot start" in message.lower()
        # The finished (dev) loop's own job must not be left dangling —
        # nothing spurious got created for "spec".
        assert find_active_run(tmp_path, "J") is None


class TestLoopMemoryHooks:
    """Loop-level memory hooks: read Open Learnings/Decisions before running,
    write a Session Notes breadcrumb when finishing."""

    def test_start_loop_surfaces_the_jobs_open_learnings(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("dmx.loop_tools.resolve_job_id", lambda _root: "GH-1")
        active_context = tmp_path / ".dmx" / "jobs" / "GH-1" / "activeContext.md"
        active_context.parent.mkdir(parents=True)
        active_context.write_text(
            "## Open Learnings\n- validators must print JSON on stdout only\n\n"
            "## Open Decisions\n\n## Session Notes\n",
            encoding="utf-8",
        )

        message = _start_loop(tmp_path, "dev").message

        assert "Memory context (from `.dmx/jobs/GH-1/activeContext.md`)" in message
        assert "validators must print JSON on stdout only" in message
        assert "get_skill_definition" in message
        assert "implement-next-phase" in message

    def test_spec_loop_does_not_surface_another_tickets_learnings(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # A new ticket starts in its own pending folder; a 0.5 root inbox and
        # other tickets' inboxes are not its context.
        _allow_spec_loop_start(tmp_path, monkeypatch)
        (tmp_path / ".dmx" / "activeContext.md").write_text(
            "## Open Learnings\n- belongs to an earlier ticket\n", encoding="utf-8"
        )

        message = _start_loop(tmp_path, "spec").message

        assert "Memory context" not in message
        assert "belongs to an earlier ticket" not in message

    def test_start_loop_without_memory_file_has_no_context_block(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _allow_spec_loop_start(tmp_path, monkeypatch)
        message = _start_loop(tmp_path, "spec").message

        assert "Memory context" not in message
        assert "get_skill_definition" in message
        assert "create-ticket" in message

    def test_finish_loop_writes_session_note_on_completion(self, tmp_path: Path) -> None:
        config = LoopConfig.model_validate(
            {
                "name": "spec",
                "skills": ["create-ticket"],
                "validators": [{"tool": "v", "checks": [{"name": "check_a", "required": True}]}],
            }
        )
        _write_validator(tmp_path, "v", PASSING_VALIDATOR)
        _setup(tmp_path, config)

        _finish_loop(tmp_path, "J", "spec", "T", config, {})

        active_context = tmp_path / ".dmx" / "jobs" / "J" / "activeContext.md"
        assert active_context.exists()
        content = active_context.read_text(encoding="utf-8")
        assert "## Session Notes" in content
        assert "spec loop completed" in content
        assert "J" in content

    def test_finish_loop_writes_session_note_on_validator_pause(self, tmp_path: Path) -> None:
        config = LoopConfig.model_validate(
            {
                "name": "spec",
                "skills": ["create-ticket"],
                "failure_handling": "pause",
                "validators": [{"tool": "v", "checks": [{"name": "check_a", "required": True}]}],
            }
        )
        _write_validator(tmp_path, "v", FAILING_VALIDATOR)
        _setup(tmp_path, config)

        _finish_loop(tmp_path, "J", "spec", "T", config, {})

        content = (tmp_path / ".dmx" / "jobs" / "J" / "activeContext.md").read_text(
            encoding="utf-8"
        )
        assert "paused for validator review" in content

    def test_finish_loop_writes_session_note_on_iterating(self, tmp_path: Path) -> None:
        config = LoopConfig.model_validate(
            {
                "name": "dev",
                "skills": ["implement-next-phase", "commit"],
                "repeat_until": "all_phases_complete",
                "validators": [{"tool": "v", "checks": [{"name": "check_a", "required": True}]}],
            }
        )
        _write_validator(tmp_path, "v", PASSING_VALIDATOR)
        _setup(tmp_path, config)
        (tmp_path / ".dmx" / "jobs" / "J" / "tasks.md").write_text(
            "## Phase 1: X\n- [ ] Not done\n", encoding="utf-8"
        )

        _finish_loop(tmp_path, "J", "dev", "T", config, {})

        content = (tmp_path / ".dmx" / "jobs" / "J" / "activeContext.md").read_text(
            encoding="utf-8"
        )
        assert "iterating (round 1)" in content


class TestBranchGuard:
    """GH-9: the spec loop declares require_branch: base — _start_loop must
    reject starting it anywhere else, and must never resolve a real job id
    up front (any pre-existing spec.md/branch is a stale leftover by
    definition for a loop that's about to create a brand new ticket)."""

    def test_blocks_start_from_wrong_branch(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _allow_spec_loop_start(tmp_path, monkeypatch, branch="main")
        monkeypatch.setattr("dmx.loop_tools.current_branch", lambda _root: "feature/gh-1-old-work")

        message = _start_loop(tmp_path, "spec").message

        assert "cannot start" in message.lower()
        assert "main" in message
        assert "feature/gh-1-old-work" in message
        assert "get_skill_definition" not in message

    def test_blocks_start_when_branch_base_not_configured(self, tmp_path: Path) -> None:
        (tmp_path / ".dmx").mkdir(exist_ok=True)

        message = _start_loop(tmp_path, "spec").message

        assert "cannot start" in message.lower()
        assert "/dmx/init" in message

    def test_blocks_start_when_branch_unresolvable(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _allow_spec_loop_start(tmp_path, monkeypatch, branch="main")
        monkeypatch.setattr("dmx.loop_tools.current_branch", lambda _root: None)

        message = _start_loop(tmp_path, "spec").message

        assert "cannot start" in message.lower()
        assert "no commits yet" not in message.lower()

    def test_blocks_start_with_specific_message_on_a_zero_commit_repo(self, tmp_path: Path) -> None:
        """A freshly `git init`'d repo (no commits yet) makes
        `git rev-parse --abbrev-ref HEAD` fail (unborn HEAD), even though the
        branch name is perfectly real and resolvable via `git symbolic-ref`.
        This must surface a specific, actionable message rather than the
        generic "could not determine branch" one."""
        (tmp_path / ".dmx").mkdir(exist_ok=True)
        (tmp_path / ".dmx" / "config.md").write_text("branch_base: main\n", encoding="utf-8")
        subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)

        message = _start_loop(tmp_path, "spec").message

        assert "cannot start" in message.lower()
        assert "no commits yet" in message.lower()
        assert "commit something" in message.lower()
        assert "get_skill_definition" not in message

    def test_zero_commit_guard_does_not_fire_outside_a_git_repo(self, tmp_path: Path) -> None:
        """A plain non-git directory must still get the generic message, not
        be misreported as a zero-commit git repo."""
        (tmp_path / ".dmx").mkdir(exist_ok=True)
        (tmp_path / ".dmx" / "config.md").write_text("branch_base: main\n", encoding="utf-8")

        message = _start_loop(tmp_path, "spec").message

        assert "cannot start" in message.lower()
        assert "no commits yet" not in message.lower()

    def test_zero_commit_guard_does_not_fire_once_a_commit_exists(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
        subprocess.run(
            ["git", "config", "user.email", "test@example.com"], cwd=tmp_path, check=True
        )
        subprocess.run(["git", "config", "user.name", "Test"], cwd=tmp_path, check=True)
        (tmp_path / "README.md").write_text("hi\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "initial"], cwd=tmp_path, check=True)
        _allow_spec_loop_start(tmp_path, monkeypatch, branch="main")

        message = _start_loop(tmp_path, "spec").message

        assert "get_skill_definition" in message

    def test_allows_start_from_configured_base_branch(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _allow_spec_loop_start(tmp_path, monkeypatch, branch="main")

        message = _start_loop(tmp_path, "spec").message

        assert "get_skill_definition" in message
        assert "create-ticket" in message

    def test_pending_finish_writes_the_next_run_once_already_in_progress(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A chained run must not be visible as pending before its flags land."""
        (tmp_path / ".dmx").mkdir(exist_ok=True)
        writes: list[dict[str, object]] = []

        def spy(path: Path, payload: dict[str, object]) -> None:
            if "jobs" in path.parts and path.suffix == ".json":
                writes.append(dict(payload))
            _replace_json(path, payload)

        monkeypatch.setattr("dmx.loop_state._replace_json", spy)

        started = _start_loop(tmp_path, "dev", pending_finish=True)

        assert started.job_id is not None
        assert len(writes) == 1
        assert writes[0]["status"] == LoopStatus.running.value
        assert writes[0]["validation_started_at"]
        assert writes[0]["finish_message"] is None

    def test_loops_without_require_branch_are_unaffected(self, tmp_path: Path) -> None:
        # No .dmx/config.md, no branch mocking — "dev" has no require_branch
        # so the guard must not even run.
        (tmp_path / ".dmx").mkdir(exist_ok=True)
        message = _start_loop(tmp_path, "dev").message
        assert "cannot start" not in message.lower()
        assert "get_skill_definition" in message

    def test_spec_loop_starts_under_a_pending_job_id_not_resolve_job_id(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Even if a stale spec.md from a previous ticket is still sitting in
        .dmx/ (e.g. main hasn't been cleaned up yet), starting a fresh spec
        loop must not adopt its ticket id — see GH-9."""
        _allow_spec_loop_start(tmp_path, monkeypatch, branch="main")
        (tmp_path / ".dmx" / "spec.md").write_text(
            "---\nticket: OLD-999\n---\n# Stale spec", encoding="utf-8"
        )

        _start_loop(tmp_path, "spec")

        jobs_dir = tmp_path / ".dmx" / "jobs"
        job_names = {p.name for p in jobs_dir.iterdir()}
        assert "OLD-999" not in job_names
        assert any(name.startswith("_pending-") for name in job_names)

    def test_second_start_while_a_pending_job_is_already_in_progress_is_rejected(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Starting `spec` twice in a row (e.g. an accidental retry) before
        the first run's identity resolves must not silently create a second
        _pending-* folder — that would only surface later as an opaque
        AmbiguousActiveRun on the next loop_advance/loop_continue call."""
        _allow_spec_loop_start(tmp_path, monkeypatch, branch="main")

        first_message = _start_loop(tmp_path, "spec").message
        assert "get_skill_definition" in first_message

        second_message = _start_loop(tmp_path, "spec").message

        assert "cannot start" in second_message.lower()
        assert "already in progress" in second_message.lower()
        assert "loop_continue" in second_message

        jobs_dir = tmp_path / ".dmx" / "jobs"
        pending_dirs = [p for p in jobs_dir.iterdir() if p.name.startswith("_pending-")]
        assert len(pending_dirs) == 1


class TestFindActiveAndPendingPromotion:
    """_find_active / _maybe_promote_pending_job wiring used by loop_advance
    and loop_continue (see dmx.loop_state for the underlying scan logic)."""

    def test_find_active_falls_back_to_pending_job(self, tmp_path: Path) -> None:
        (tmp_path / ".dmx").mkdir(exist_ok=True)
        pending_id = make_pending_job_id("task-1")
        write_initial_state(tmp_path, "spec", pending_id, "task-1", ["create-ticket"])

        found = _find_active(tmp_path)

        assert found == (pending_id, "spec", "task-1")

    def test_find_active_prefers_resolved_job_over_pending(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        (tmp_path / ".dmx").mkdir(exist_ok=True)
        (tmp_path / ".dmx" / "spec.md").write_text(
            "---\nticket: GH-7\nbranch: feature-gh-7\n---\n# Spec", encoding="utf-8"
        )
        monkeypatch.setattr("dmx.loop_state.current_branch", lambda _root: "feature-gh-7")
        monkeypatch.setattr("dmx.loop_tools.current_branch", lambda _root: "feature-gh-7")
        write_initial_state(tmp_path, "plan", "GH-7", "task-real", ["plan"])
        write_initial_state(
            tmp_path, "spec", make_pending_job_id("task-old"), "task-old", ["create-ticket"]
        )

        found = _find_active(tmp_path)

        assert found == ("GH-7", "plan", "task-real")

    def test_find_active_returns_none_when_nothing_active(self, tmp_path: Path) -> None:
        (tmp_path / ".dmx").mkdir(exist_ok=True)
        assert _find_active(tmp_path) is None

    def test_promote_renames_once_real_identity_resolvable(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        (tmp_path / ".dmx").mkdir(exist_ok=True)
        pending_id = make_pending_job_id("task-1")
        write_initial_state(tmp_path, "spec", pending_id, "task-1", ["create-ticket"])
        monkeypatch.setattr("dmx.loop_tools.current_branch", lambda _root: "feature-gh-9")
        (tmp_path / ".dmx" / "spec.md").write_text(
            "---\nticket: GH-9\nbranch: feature-gh-9\n---\n# Spec", encoding="utf-8"
        )

        real_job_id = _maybe_promote_pending_job(tmp_path, pending_id)

        assert real_job_id == "GH-9"
        assert not (tmp_path / ".dmx" / "jobs" / pending_id).exists()
        state = read_state(tmp_path, "GH-9", "spec", "task-1")
        assert state["job_id"] == "GH-9"

    def test_stale_spec_leaves_the_pending_job_in_place(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        (tmp_path / ".dmx").mkdir(exist_ok=True)
        pending_id = make_pending_job_id("task-1")
        write_initial_state(tmp_path, "spec", pending_id, "task-1", ["create-ticket"])
        monkeypatch.setattr("dmx.loop_tools.current_branch", lambda _root: "feature-gh-2")
        (tmp_path / ".dmx" / "spec.md").write_text(
            "---\nticket: GH-1\nbranch: feature-gh-1\n---\n# Spec", encoding="utf-8"
        )

        result = _maybe_promote_pending_job(tmp_path, pending_id)

        assert result == pending_id
        assert (tmp_path / ".dmx" / "jobs" / pending_id).exists()
        assert not (tmp_path / ".dmx" / "jobs" / "GH-1").exists()

    def test_promote_succeeds_once_spec_names_the_current_branch(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        (tmp_path / ".dmx").mkdir(exist_ok=True)
        pending_id = make_pending_job_id("task-1")
        write_initial_state(tmp_path, "spec", pending_id, "task-1", ["create-ticket"])
        monkeypatch.setattr("dmx.loop_tools.current_branch", lambda _root: "feature-gh-2")
        spec = tmp_path / ".dmx" / "spec.md"
        spec.write_text("---\nticket: GH-1\nbranch: feature-gh-1\n---\n# Spec", encoding="utf-8")
        assert _maybe_promote_pending_job(tmp_path, pending_id) == pending_id

        spec.write_text("---\nticket: GH-2\nbranch: feature-gh-2\n---\n# Spec", encoding="utf-8")
        assert _maybe_promote_pending_job(tmp_path, pending_id) == "GH-2"
        assert not (tmp_path / ".dmx" / "jobs" / pending_id).exists()
        assert read_state(tmp_path, "GH-2", "spec", "task-1")["job_id"] == "GH-2"

    def test_promote_refuses_a_job_that_already_has_runs(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        (tmp_path / ".dmx").mkdir(exist_ok=True)
        write_initial_state(tmp_path, "spec", "GH-1", "old-task", ["create-ticket"])
        write_state(
            tmp_path,
            "GH-1",
            "spec",
            "old-task",
            {"status": "complete", "outcome": "success"},
        )
        pending_id = make_pending_job_id("task-1")
        write_initial_state(tmp_path, "spec", pending_id, "task-1", ["create-ticket"])
        monkeypatch.setattr("dmx.loop_tools.current_branch", lambda _root: "feature-gh-2")
        (tmp_path / ".dmx" / "spec.md").write_text(
            "---\nticket: GH-1\nbranch: feature-gh-2\n---\n# Spec", encoding="utf-8"
        )

        with pytest.raises(PendingJobPromotionError, match="GH-1") as exc:
            _maybe_promote_pending_job(tmp_path, pending_id)

        message = str(exc.value)
        assert pending_id in message
        assert "update the frontmatter and retry" in message
        assert "move or delete `.dmx/jobs/GH-1/`" in message
        assert (tmp_path / ".dmx" / "jobs" / pending_id).exists()
        assert (tmp_path / ".dmx" / "jobs" / "GH-1" / "spec-old-task.json").exists()

    def test_none_ticketing_promotes_each_branch_into_its_own_folder(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        (tmp_path / ".dmx").mkdir(exist_ok=True)
        current = {"name": "feature-add-rate-limiting"}
        monkeypatch.setattr("dmx.loop_tools.current_branch", lambda _root: current["name"])
        spec = tmp_path / ".dmx" / "spec.md"

        first = make_pending_job_id("task-1")
        write_initial_state(tmp_path, "spec", first, "task-1", ["create-ticket"])
        spec.write_text(
            "---\nticket: none\nbranch: feature-add-rate-limiting\n---\n# Spec",
            encoding="utf-8",
        )
        assert _maybe_promote_pending_job(tmp_path, first) == "feature-add-rate-limiting"

        current["name"] = "feature-add-logging"
        second = make_pending_job_id("task-2")
        write_initial_state(tmp_path, "spec", second, "task-2", ["create-ticket"])
        spec.write_text(
            "---\nticket: none\nbranch: feature-add-logging\n---\n# Spec",
            encoding="utf-8",
        )
        assert _maybe_promote_pending_job(tmp_path, second) == "feature-add-logging"

        jobs = tmp_path / ".dmx" / "jobs"
        assert (jobs / "feature-add-rate-limiting").is_dir()
        assert (jobs / "feature-add-logging").is_dir()
        assert not (jobs / "none").exists()

    def test_promote_is_noop_when_identity_still_unresolvable(self, tmp_path: Path) -> None:
        (tmp_path / ".dmx").mkdir(exist_ok=True)
        pending_id = make_pending_job_id("task-1")
        write_initial_state(tmp_path, "spec", pending_id, "task-1", ["create-ticket"])

        result = _maybe_promote_pending_job(tmp_path, pending_id)

        assert result == pending_id
        assert (tmp_path / ".dmx" / "jobs" / pending_id).exists()

    def test_promote_is_noop_for_non_pending_job_id(self, tmp_path: Path) -> None:
        (tmp_path / ".dmx").mkdir(exist_ok=True)
        assert _maybe_promote_pending_job(tmp_path, "GH-9") == "GH-9"


def _init_real_git_repo(root: Path) -> None:
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=root, check=True)
    (root / "README.md").write_text("hi\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=root, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "initial"], cwd=root, check=True)


def _dmx_dirty(root: Path) -> str:
    result = subprocess.run(
        ["git", "status", "--short", "--", ".dmx/"],
        cwd=root,
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout


def _install_rejecting_pre_commit_hook(root: Path) -> None:
    """Install a pre-commit hook that always rejects the commit, so
    `git commit` fails deterministically regardless of the host's git
    identity configuration."""
    hooks_dir = root / ".git" / "hooks"
    hooks_dir.mkdir(parents=True, exist_ok=True)
    hook_path = hooks_dir / "pre-commit"
    hook_path.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    hook_path.chmod(0o755)


def _commit_count(root: Path) -> int:
    result = subprocess.run(
        ["git", "rev-list", "--count", "HEAD"],
        cwd=root,
        capture_output=True,
        text=True,
        check=True,
    )
    return int(result.stdout.strip())


class TestCommitDmxState:
    """GH-23: .dmx/jobs/*.json (and other .dmx/ writes made by _finish_loop,
    e.g. the activeContext.md session note) must not be left as an
    uncommitted, local-only change once a loop run has genuinely finished —
    otherwise a terminal loop like `release`, with nothing downstream to
    commit on its behalf, permanently loses that final state the moment
    close-ticket force-deletes the branch."""

    def test_commits_dirty_dmx_changes(self, tmp_path: Path) -> None:
        _init_real_git_repo(tmp_path)
        (tmp_path / ".dmx").mkdir(exist_ok=True)
        (tmp_path / ".dmx" / "activeContext.md").write_text("note\n", encoding="utf-8")
        before = _commit_count(tmp_path)

        result = _commit_dmx_state(tmp_path, "chore: sync loop state")

        assert result is None
        assert _dmx_dirty(tmp_path) == ""
        assert _commit_count(tmp_path) == before + 1

    def test_noop_when_nothing_dirty(self, tmp_path: Path) -> None:
        _init_real_git_repo(tmp_path)
        before = _commit_count(tmp_path)

        result = _commit_dmx_state(tmp_path, "chore: sync loop state")

        assert result is None
        assert _commit_count(tmp_path) == before

    def test_noop_outside_a_git_repo(self, tmp_path: Path) -> None:
        (tmp_path / ".dmx").mkdir(exist_ok=True)
        (tmp_path / ".dmx" / "activeContext.md").write_text("note\n", encoding="utf-8")

        result = _commit_dmx_state(tmp_path, "chore: sync loop state")  # must not raise

        assert result is None
        assert not (tmp_path / ".git").exists()

    def test_returns_a_warning_string_when_commit_is_attempted_but_fails(
        self, tmp_path: Path
    ) -> None:
        """A commit can be attempted and still fail (rejected by a
        pre-commit hook, GPG signing failure, disk full, etc.) — that must
        never be swallowed silently, since silent failure here defeats the
        entire point of this function (durability of the loop's final
        state). Forced here via an always-failing pre-commit hook, which
        reliably fails `git commit` regardless of the host's git identity
        configuration (unlike unsetting user.name/email, which a global
        config can silently paper over)."""
        _init_real_git_repo(tmp_path)
        _install_rejecting_pre_commit_hook(tmp_path)
        (tmp_path / ".dmx").mkdir(exist_ok=True)
        (tmp_path / ".dmx" / "activeContext.md").write_text("note\n", encoding="utf-8")

        result = _commit_dmx_state(tmp_path, "chore: sync loop state")

        assert result is not None
        assert "could not auto-commit" in result.lower()
        # The failed commit must leave the change sitting uncommitted, not
        # silently discarded — an operator following the warning's advice
        # to inspect/commit manually still has something to find.
        assert "activeContext.md" in _dmx_dirty(tmp_path)

    def test_release_style_loop_with_no_chain_target_commits_final_state(
        self, tmp_path: Path
    ) -> None:
        """End-to-end: a terminal loop (on_complete -> null, matching the
        bundled `release` loop) leaves .dmx/ clean after _finish_loop
        returns, instead of stranding the job state JSON + session note as
        an uncommitted change nothing downstream will ever pick up."""
        _init_real_git_repo(tmp_path)
        config = LoopConfig.model_validate(
            {
                "name": "release",
                "skills": ["create-pr"],
                "validators": [{"tool": "v", "checks": [{"name": "check_a", "required": True}]}],
            }
        )
        _write_validator(tmp_path, "v", PASSING_VALIDATOR)
        _setup(tmp_path, config, job_id="GH-1", task_id="T")
        before = _commit_count(tmp_path)

        message = _finish_loop(tmp_path, "GH-1", "release", "T", config, {})

        assert "complete" in message.lower()
        assert _dmx_dirty(tmp_path) == ""
        assert _commit_count(tmp_path) == before + 1

    def test_a_chaining_loop_leaves_its_state_for_the_next_commit(self, tmp_path: Path) -> None:
        """GH-122: chaining makes no commit of its own; the chain's end does."""
        _init_real_git_repo(tmp_path)
        loops = tmp_path / ".dmx" / "loops"
        loops.mkdir(parents=True)
        (loops / "second.yaml").write_text(
            "name: second\nskills: [finish]\n"
            "validators:\n  - tool: v\n    checks:\n      - name: check_a\n",
            encoding="utf-8",
        )
        first = LoopConfig.model_validate(
            {
                "name": "first",
                "skills": ["work"],
                "validators": [{"tool": "v", "checks": [{"name": "check_a", "required": True}]}],
                "on_complete": {"on_success": {"trigger_loop": "second"}},
            }
        )
        _write_validator(tmp_path, "v", PASSING_VALIDATOR)
        _setup(tmp_path, first, job_id="GH-1", task_id="T")
        before = _commit_count(tmp_path)

        message = _finish_loop(tmp_path, "GH-1", "first", "T", first, {})

        assert "chaining automatically to **second**" in message.lower()
        assert _commit_count(tmp_path) == before
        assert _dmx_dirty(tmp_path) != ""

    def test_release_style_loop_surfaces_a_warning_when_the_commit_attempt_fails(
        self, tmp_path: Path
    ) -> None:
        """A failed auto-commit must be visible in the loop's own response,
        not just a server-side log line an operator has no reason to go
        looking for."""
        _init_real_git_repo(tmp_path)
        _install_rejecting_pre_commit_hook(tmp_path)
        config = LoopConfig.model_validate(
            {
                "name": "release",
                "skills": ["create-pr"],
                "validators": [{"tool": "v", "checks": [{"name": "check_a", "required": True}]}],
            }
        )
        _write_validator(tmp_path, "v", PASSING_VALIDATOR)
        _setup(tmp_path, config, job_id="GH-1", task_id="T")

        message = _finish_loop(tmp_path, "GH-1", "release", "T", config, {})

        stored = read_state(tmp_path, "GH-1", "release", "T")["finish_message"]
        assert "complete" in message.lower()
        assert "could not auto-commit" in message.lower()
        assert "could not auto-commit" in stored.lower()

    def test_worker_exception_is_stored_as_a_failed_run(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        config = LoopConfig.model_validate(
            {
                "name": "release",
                "skills": ["create-pr"],
                "validators": [{"tool": "v", "checks": [{"name": "check_a", "required": True}]}],
            }
        )
        _setup(tmp_path, config, job_id="GH-1", task_id="T")

        def explode(*_args: object, **_kwargs: object) -> None:
            raise RuntimeError("validator boom")

        monkeypatch.setattr("dmx.loop_tools.run_validators", explode)

        _finish_loop_guarded(tmp_path, "GH-1", "release", "T", config, {})

        state = read_state(tmp_path, "GH-1", "release", "T")
        assert state["status"] == "failed"
        assert state["outcome"] == "failure"
        assert "validator boom" in state["finish_message"]


# ---------------------------------------------------------------------------
# _resolve_loop / _resolve_skill — GH-27 phase 1 shared_sources tier
# ---------------------------------------------------------------------------


def _write_shared_sources_config(root: Path, sources: list[tuple[str, str]]) -> None:
    """Write ``.dmx/shared-sources.yaml`` declaring *sources* as ``(name, source)`` pairs."""
    config_path = root / ".dmx" / "shared-sources.yaml"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    lines = ["shared_sources:"]
    for name, source in sources:
        lines.append(f"  - name: {name}")
        lines.append(f'    source: "{source}"')
    config_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _write_loop_yaml(root: Path, subdir: Path, loop_name: str) -> Path:
    path = subdir / f"{loop_name}.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f'name: {loop_name}\nskills: ["dmx-commit"]\n', encoding="utf-8")
    return path


class TestResolveLoopSharedSources:
    def test_missing_shared_sources_file_falls_through_to_bundled(self, tmp_path: Path) -> None:
        # No .dmx/shared-sources.yaml at all — behaves exactly as before GH-27.
        config = _resolve_loop("spec", tmp_path)
        assert config.name == "spec"

    def test_shared_source_used_when_no_app_override(self, tmp_path: Path) -> None:
        _write_shared_sources_config(tmp_path, [("acme", "git::https://x//?ref=v1")])
        _write_loop_yaml(tmp_path, tmp_path / ".dmx" / "vendor" / "acme" / "loops", "custom")
        config = _resolve_loop("custom", tmp_path)
        assert config.name == "custom"

    def test_app_repo_beats_shared_source(self, tmp_path: Path) -> None:
        _write_shared_sources_config(tmp_path, [("acme", "git::https://x//?ref=v1")])
        shared_path = _write_loop_yaml(
            tmp_path, tmp_path / ".dmx" / "vendor" / "acme" / "loops", "custom"
        )
        shared_path.write_text('name: custom\nskills: ["shared-skill"]\n', encoding="utf-8")
        app_path = _write_loop_yaml(tmp_path, tmp_path / ".dmx" / "loops", "custom")
        app_path.write_text('name: custom\nskills: ["app-skill"]\n', encoding="utf-8")
        config = _resolve_loop("custom", tmp_path)
        assert config.skills == ["app-skill"]

    def test_declared_order_is_precedence_order(self, tmp_path: Path) -> None:
        _write_shared_sources_config(
            tmp_path,
            [("first", "git::https://x//?ref=v1"), ("second", "git::https://y//?ref=v1")],
        )
        first_path = _write_loop_yaml(
            tmp_path, tmp_path / ".dmx" / "vendor" / "first" / "loops", "custom"
        )
        first_path.write_text('name: custom\nskills: ["first-skill"]\n', encoding="utf-8")
        second_path = _write_loop_yaml(
            tmp_path, tmp_path / ".dmx" / "vendor" / "second" / "loops", "custom"
        )
        second_path.write_text('name: custom\nskills: ["second-skill"]\n', encoding="utf-8")
        config = _resolve_loop("custom", tmp_path)
        assert config.skills == ["first-skill"]

    def test_not_found_anywhere_lists_shared_source_loops_too(self, tmp_path: Path) -> None:
        _write_shared_sources_config(tmp_path, [("acme", "git::https://x//?ref=v1")])
        _write_loop_yaml(tmp_path, tmp_path / ".dmx" / "vendor" / "acme" / "loops", "custom")
        try:
            _resolve_loop("nonexistent", tmp_path)
        except FileNotFoundError as exc:
            assert "custom" in str(exc)
        else:
            raise AssertionError("expected FileNotFoundError")

    def test_malformed_shared_sources_file_raises(self, tmp_path: Path) -> None:
        config_path = tmp_path / ".dmx" / "shared-sources.yaml"
        config_path.parent.mkdir(parents=True, exist_ok=True)
        config_path.write_text("shared_sources: not-a-list\n", encoding="utf-8")
        try:
            _resolve_loop("spec", tmp_path)
        except SharedSourceError:
            pass
        else:
            raise AssertionError("expected SharedSourceError")


class TestResolveSkillSharedSources:
    def test_missing_shared_sources_file_falls_through_to_bundled(self, tmp_path: Path) -> None:
        resolved = _resolve_skill("commit", tmp_path)
        assert resolved is not None
        assert resolved.root_path is None

    def test_shared_source_used_when_no_app_override(self, tmp_path: Path) -> None:
        _write_shared_sources_config(tmp_path, [("acme", "git::https://x//?ref=v1")])
        skill_path = tmp_path / ".dmx" / "vendor" / "acme" / "skills" / "custom-skill.md"
        skill_path.parent.mkdir(parents=True, exist_ok=True)
        skill_path.write_text("# Custom skill from acme\n", encoding="utf-8")
        resolved = _resolve_skill("custom-skill", tmp_path)
        assert resolved is not None
        assert resolved.raw == "# Custom skill from acme\n"
        assert resolved.root_path is None

    def test_app_repo_beats_shared_source(self, tmp_path: Path) -> None:
        _write_shared_sources_config(tmp_path, [("acme", "git::https://x//?ref=v1")])
        shared_path = tmp_path / ".dmx" / "vendor" / "acme" / "skills" / "custom-skill.md"
        shared_path.parent.mkdir(parents=True, exist_ok=True)
        shared_path.write_text("# shared\n", encoding="utf-8")
        app_path = tmp_path / ".dmx" / "skills" / "custom-skill.md"
        app_path.parent.mkdir(parents=True, exist_ok=True)
        app_path.write_text("# app\n", encoding="utf-8")
        resolved = _resolve_skill("custom-skill", tmp_path)
        assert resolved is not None
        assert resolved.raw == "# app\n"

    def test_dmx_prefixed_candidate_also_checked_in_shared_source(self, tmp_path: Path) -> None:
        _write_shared_sources_config(tmp_path, [("acme", "git::https://x//?ref=v1")])
        skill_path = tmp_path / ".dmx" / "vendor" / "acme" / "skills" / "dmx-custom-skill.md"
        skill_path.parent.mkdir(parents=True, exist_ok=True)
        skill_path.write_text("# dmx-prefixed shared\n", encoding="utf-8")
        resolved = _resolve_skill("custom-skill", tmp_path)
        assert resolved is not None
        assert resolved.raw == "# dmx-prefixed shared\n"

    def test_not_found_returns_none(self, tmp_path: Path) -> None:
        _write_shared_sources_config(tmp_path, [("acme", "git::https://x//?ref=v1")])
        (tmp_path / ".dmx" / "vendor" / "acme" / "skills").mkdir(parents=True)
        assert _resolve_skill("totally-nonexistent-skill", tmp_path) is None

    def test_unlocked_source_without_a_vendored_copy_raises(self, tmp_path: Path) -> None:
        """GH-167: an unlocked source isn't skipped, so the bundled skill doesn't load quietly."""
        _write_shared_sources_config(tmp_path, [("acme", "git::https://x//?ref=v1")])
        with pytest.raises(SharedSourceError, match="`acme` is in `.dmx/shared-sources.yaml`"):
            _resolve_skill("commit", tmp_path)

    def test_path_traversal_name_rejected_even_when_target_exists(self, tmp_path: Path) -> None:
        """GH-40 review: a `../`-laden name must never escape .dmx/skills/,
        a shared source's skills/, or the bundled skills dir — reject it
        outright rather than letting it resolve to a real file elsewhere."""
        workspace_root = tmp_path / "workspace"
        (workspace_root / ".dmx" / "skills").mkdir(parents=True)
        outside = tmp_path / "outside-workspace"
        outside.mkdir()
        (outside / "evil.md").write_text("# should never resolve\n", encoding="utf-8")

        assert _resolve_skill("../outside-workspace/evil", workspace_root) is None

    def test_folder_shaped_path_traversal_name_rejected(self, tmp_path: Path) -> None:
        workspace_root = tmp_path / "workspace"
        (workspace_root / ".dmx" / "skills").mkdir(parents=True)
        outside = tmp_path / "outside-workspace"
        outside.mkdir()
        (outside / "SKILL.md").write_text("# should never resolve\n", encoding="utf-8")

        assert _resolve_skill("../outside-workspace", workspace_root) is None

    def test_absolute_path_name_rejected(self, tmp_path: Path) -> None:
        workspace_root = tmp_path / "workspace"
        (workspace_root / ".dmx" / "skills").mkdir(parents=True)
        assert _resolve_skill("/etc/passwd", workspace_root) is None

    def test_leading_hyphen_name_rejected(self, tmp_path: Path) -> None:
        # Mirrors shared_sources._NAME_RE's own restriction — a leading
        # "-" could be misread as a flag by anything that later shells out
        # using this name; reject it here too, defensively.
        workspace_root = tmp_path / "workspace"
        (workspace_root / ".dmx" / "skills").mkdir(parents=True)
        assert _resolve_skill("-rf", workspace_root) is None

    def test_ordinary_hyphenated_skill_name_still_resolves(self, tmp_path: Path) -> None:
        # Confirm the guard doesn't collaterally break real skill names,
        # which are routinely hyphenated (e.g. "create-ticket").
        skill_path = tmp_path / ".dmx" / "skills" / "my-real-skill.md"
        skill_path.parent.mkdir(parents=True, exist_ok=True)
        skill_path.write_text("# real skill\n", encoding="utf-8")
        resolved = _resolve_skill("my-real-skill", tmp_path)
        assert resolved is not None
        assert resolved.raw == "# real skill\n"

    def test_folder_shaped_skill_found_as_fallback_after_flat(self, tmp_path: Path) -> None:
        _write_shared_sources_config(tmp_path, [("acme", "git::https://x//?ref=v1")])
        skill_dir = tmp_path / ".dmx" / "vendor" / "acme" / "skills" / "custom-skill"
        skill_dir.mkdir(parents=True, exist_ok=True)
        (skill_dir / "SKILL.md").write_text("# folder-shaped\n", encoding="utf-8")

        resolved = _resolve_skill("custom-skill", tmp_path)

        assert resolved is not None
        assert resolved.raw == "# folder-shaped\n"
        assert resolved.root_path == ".dmx/vendor/acme/skills/custom-skill"

    def test_flat_form_beats_folder_shaped_form_in_the_same_source(self, tmp_path: Path) -> None:
        _write_shared_sources_config(tmp_path, [("acme", "git::https://x//?ref=v1")])
        flat_path = tmp_path / ".dmx" / "vendor" / "acme" / "skills" / "custom-skill.md"
        flat_path.parent.mkdir(parents=True, exist_ok=True)
        flat_path.write_text("# flat\n", encoding="utf-8")
        skill_dir = tmp_path / ".dmx" / "vendor" / "acme" / "skills" / "custom-skill"
        skill_dir.mkdir(parents=True, exist_ok=True)
        (skill_dir / "SKILL.md").write_text("# folder-shaped\n", encoding="utf-8")

        resolved = _resolve_skill("custom-skill", tmp_path)

        assert resolved is not None
        assert resolved.raw == "# flat\n"
        assert resolved.root_path is None

    def test_dmx_prefixed_folder_shaped_skill_is_found(self, tmp_path: Path) -> None:
        _write_shared_sources_config(tmp_path, [("acme", "git::https://x//?ref=v1")])
        skill_dir = tmp_path / ".dmx" / "vendor" / "acme" / "skills" / "dmx-custom-skill"
        skill_dir.mkdir(parents=True, exist_ok=True)
        (skill_dir / "SKILL.md").write_text("# dmx-prefixed folder-shaped\n", encoding="utf-8")

        resolved = _resolve_skill("custom-skill", tmp_path)

        assert resolved is not None
        assert resolved.raw == "# dmx-prefixed folder-shaped\n"
        assert resolved.root_path == ".dmx/vendor/acme/skills/dmx-custom-skill"

    def test_folder_shaped_skill_resolves_from_app_repos_own_dmx_skills(
        self, tmp_path: Path
    ) -> None:
        """GH-40: the folder-shaped form isn't shared-source-only — a
        project's own .dmx/skills/ gets the same fallback."""
        skill_dir = tmp_path / ".dmx" / "skills" / "custom-skill"
        skill_dir.mkdir(parents=True, exist_ok=True)
        (skill_dir / "SKILL.md").write_text("# app repo folder-shaped\n", encoding="utf-8")

        resolved = _resolve_skill("custom-skill", tmp_path)

        assert resolved is not None
        assert resolved.raw == "# app repo folder-shaped\n"
        assert resolved.root_path == ".dmx/skills/custom-skill"

    def test_dmx_prefixed_folder_shaped_skill_resolves_from_app_repo(self, tmp_path: Path) -> None:
        skill_dir = tmp_path / ".dmx" / "skills" / "dmx-custom-skill"
        skill_dir.mkdir(parents=True, exist_ok=True)
        (skill_dir / "SKILL.md").write_text("# app repo dmx-prefixed\n", encoding="utf-8")

        resolved = _resolve_skill("custom-skill", tmp_path)

        assert resolved is not None
        assert resolved.raw == "# app repo dmx-prefixed\n"
        assert resolved.root_path == ".dmx/skills/dmx-custom-skill"

    def test_app_repo_flat_form_still_beats_app_repo_folder_shaped_form(
        self, tmp_path: Path
    ) -> None:
        flat_path = tmp_path / ".dmx" / "skills" / "custom-skill.md"
        flat_path.parent.mkdir(parents=True, exist_ok=True)
        flat_path.write_text("# app flat\n", encoding="utf-8")
        skill_dir = tmp_path / ".dmx" / "skills" / "custom-skill"
        skill_dir.mkdir(parents=True, exist_ok=True)
        (skill_dir / "SKILL.md").write_text("# app folder-shaped\n", encoding="utf-8")

        resolved = _resolve_skill("custom-skill", tmp_path)

        assert resolved is not None
        assert resolved.raw == "# app flat\n"
        assert resolved.root_path is None

    def test_app_repo_folder_shaped_beats_shared_source_and_bundled(self, tmp_path: Path) -> None:
        """Tier precedence (app repo > shared sources > bundled) still
        holds when the app repo's match is folder-shaped."""
        _write_shared_sources_config(tmp_path, [("acme", "git::https://x//?ref=v1")])
        shared_path = tmp_path / ".dmx" / "vendor" / "acme" / "skills" / "custom-skill.md"
        shared_path.parent.mkdir(parents=True, exist_ok=True)
        shared_path.write_text("# shared flat\n", encoding="utf-8")
        skill_dir = tmp_path / ".dmx" / "skills" / "custom-skill"
        skill_dir.mkdir(parents=True, exist_ok=True)
        (skill_dir / "SKILL.md").write_text("# app folder-shaped\n", encoding="utf-8")

        resolved = _resolve_skill("custom-skill", tmp_path)

        assert resolved is not None
        assert resolved.raw == "# app folder-shaped\n"
        assert resolved.root_path == ".dmx/skills/custom-skill"

    def test_folder_shaped_bundled_skill_resolves_with_root_path(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """GH-40: the bundled tier also gets the folder-shaped fallback —
        including nested category subdirectories, matching how bundled
        skills are actually laid out (e.g. workflow/0-init/dmx-init.md)."""
        bundled_dir = tmp_path / "bundled-skills"
        skill_dir = bundled_dir / "utility" / "custom-bundled-skill"
        skill_dir.mkdir(parents=True, exist_ok=True)
        (skill_dir / "SKILL.md").write_text("# bundled folder-shaped\n", encoding="utf-8")
        monkeypatch.setattr("dmx.loop_tools._bundled_skills_dir", lambda: bundled_dir)

        workspace_root = tmp_path / "workspace"
        workspace_root.mkdir()
        resolved = _resolve_skill("custom-bundled-skill", workspace_root)

        assert resolved is not None
        assert resolved.raw == "# bundled folder-shaped\n"
        # skill_dir is outside workspace_root — falls back to an absolute path.
        assert resolved.root_path == skill_dir.as_posix()

    def test_folder_shaped_bundled_skill_not_shadowed_by_app_repo_or_shared_source(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        bundled_dir = tmp_path / "bundled-skills"
        skill_dir = bundled_dir / "custom-bundled-only"
        skill_dir.mkdir(parents=True, exist_ok=True)
        (skill_dir / "SKILL.md").write_text("# bundled only\n", encoding="utf-8")
        monkeypatch.setattr("dmx.loop_tools._bundled_skills_dir", lambda: bundled_dir)

        resolved = _resolve_skill("custom-bundled-only", tmp_path)

        assert resolved is not None
        assert resolved.raw == "# bundled only\n"


class TestDependenciesNote:
    def test_list_dependencies(self) -> None:
        raw = '---\ndependencies: ["requests", "pyyaml"]\n---\n\nbody\n'
        note = _dependencies_note(raw)
        assert note is not None
        assert "requests" in note
        assert "pyyaml" in note
        assert "not auto-installed" in note

    def test_string_dependency(self) -> None:
        raw = "---\ndependencies: requests\n---\n\nbody\n"
        note = _dependencies_note(raw)
        assert note is not None
        assert "requests" in note

    def test_no_dependencies_key_returns_none(self) -> None:
        raw = "---\ntitle: Foo\n---\n\nbody\n"
        assert _dependencies_note(raw) is None

    def test_no_frontmatter_at_all_returns_none(self) -> None:
        assert _dependencies_note("just a plain body, no frontmatter\n") is None

    def test_empty_dependencies_list_returns_none(self) -> None:
        raw = "---\ndependencies: []\n---\n\nbody\n"
        assert _dependencies_note(raw) is None


def _stub_branch(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    monkeypatch.setattr("dmx.loop_state.current_branch", lambda _root: name)
    monkeypatch.setattr("dmx.loop_tools.current_branch", lambda _root: name)


def _release_job(root: Path, *, status: str = "running", branch: str = "feature-gh-49") -> None:
    (root / ".dmx").mkdir(exist_ok=True)
    (root / ".dmx" / "spec.md").write_text(
        f"---\nticket: GH-49\nbranch: {branch}\n---\n# Spec\n", encoding="utf-8"
    )
    write_initial_state(root, "release", "GH-49", "task-49", ["create-pr"])
    write_state(root, "GH-49", "release", "task-49", {"status": status})


class TestPrSnapshot:
    """GH-49: the release job file committed with the PR must not stay running."""

    def test_snapshot_marks_the_active_loop_complete(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _release_job(tmp_path)
        _stub_branch(monkeypatch, "feature-gh-49")

        message = snapshot_loop_for_pr(tmp_path)

        state = read_state(tmp_path, "GH-49", "release", "task-49")
        assert state["status"] == "complete"
        assert state["outcome"] is None
        assert state["validator_results"] == []
        assert "complete" in message

    def test_snapshot_with_no_active_loop_is_a_noop(self, tmp_path: Path) -> None:
        assert snapshot_loop_for_pr(tmp_path) == "No active loop run. Nothing to snapshot."

    def test_feature_branch_still_sees_the_snapshot(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _release_job(tmp_path, status="complete")
        (tmp_path / ".dmx" / "config.md").write_text(
            "branch_base: main\nproduction_branch: main\n", encoding="utf-8"
        )
        _stub_branch(monkeypatch, "feature-gh-49")

        assert _find_active(tmp_path) == ("GH-49", "release", "task-49")

    def test_integration_branch_ignores_the_snapshot(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _release_job(tmp_path, status="complete")
        (tmp_path / ".dmx" / "config.md").write_text(
            "branch_base: main\nproduction_branch: main\n", encoding="utf-8"
        )
        _stub_branch(monkeypatch, "main")

        assert _find_active(tmp_path) is None

    def test_finished_loop_with_an_outcome_is_not_a_snapshot(self, tmp_path: Path) -> None:
        _release_job(tmp_path, status="complete")
        write_state(
            tmp_path,
            "GH-49",
            "release",
            "task-49",
            {"outcome": "success", "validator_results": [{"tool": "check_pr_ready", "pass": True}]},
        )

        assert snapshot_loop_for_pr(tmp_path) == "No active loop run. Nothing to snapshot."

    def test_create_pr_skill_snapshots_before_the_commit(self) -> None:
        skill = (pkg.files("dmx") / "skills/workflow/5-ship/dmx-create-pr.md").read_text(
            encoding="utf-8"
        )
        snapshot_at = skill.index("snapshot_loop_for_pr")
        commit_at = skill.index("git commit -m")
        assert snapshot_at < commit_at

    def test_loop_mode_rule_searches_the_current_job_only(self) -> None:
        rule = (pkg.files("dmx") / "rules/system-prompt.md").read_text(encoding="utf-8")
        # GH-158: loop_status finds the current job's run (pending spec runs
        # and PR snapshots included), so the rule no longer globs state files.
        assert ".dmx/jobs/**" not in rule
        assert "*.json" not in rule
        assert "I call `loop_status`" in rule
        assert "It finds the current ticket's loop" in rule
        assert "skill name" in rule

    def test_snapshot_does_nothing_unless_the_current_skill_is_create_pr(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        (tmp_path / ".dmx").mkdir(exist_ok=True)
        (tmp_path / ".dmx" / "spec.md").write_text(
            "---\nticket: GH-49\nbranch: feature-gh-49\n---\n", encoding="utf-8"
        )
        _stub_branch(monkeypatch, "feature-gh-49")
        write_initial_state(
            tmp_path, "dev", "GH-49", "task-dev", ["implement-next-phase", "commit"]
        )
        write_state(
            tmp_path,
            "GH-49",
            "dev",
            "task-dev",
            {"status": "paused", "current_skill_index": 1},
        )

        message = snapshot_loop_for_pr(tmp_path)

        state = read_state(tmp_path, "GH-49", "dev", "task-dev")
        assert state["status"] == "paused"
        assert message == "The active loop is not on create-pr. Nothing to snapshot."

    def test_a_later_snapshot_closes_the_earlier_one(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _release_job(tmp_path)
        _stub_branch(monkeypatch, "feature-gh-49")
        snapshot_loop_for_pr(tmp_path)
        write_initial_state(tmp_path, "release", "GH-49", "task-50", ["create-pr"])
        write_state(tmp_path, "GH-49", "release", "task-50", {"status": "running"})

        message = snapshot_loop_for_pr(tmp_path)

        first = read_state(tmp_path, "GH-49", "release", "task-49")
        second = read_state(tmp_path, "GH-49", "release", "task-50")
        assert first["outcome"] == "warning"
        assert second["status"] == "complete"
        assert second["outcome"] is None
        assert "complete" in message
        assert _find_active(tmp_path) == ("GH-49", "release", "task-50")


class TestCommitDmxStateProtectedBranch:
    def test_does_not_commit_on_the_integration_branch(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _init_real_git_repo(tmp_path)
        (tmp_path / ".dmx").mkdir(exist_ok=True)
        (tmp_path / ".dmx" / "config.md").write_text("branch_base: main\n", encoding="utf-8")
        (tmp_path / ".dmx" / "activeContext.md").write_text("note\n", encoding="utf-8")
        monkeypatch.setattr("dmx.loop_tools.current_branch", lambda _root: "main")
        before = _commit_count(tmp_path)

        result = _commit_dmx_state(tmp_path, "chore: sync loop state")

        assert result is not None
        assert "integration" in result.lower()
        assert _commit_count(tmp_path) == before

    def test_pushes_when_the_branch_has_an_open_pr(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo = tmp_path / "repo"
        repo.mkdir()
        bare = tmp_path / "origin.git"
        _init_real_git_repo(repo)
        subprocess.run(["git", "init", "--bare", "-q", str(bare)], check=True)
        subprocess.run(["git", "remote", "add", "origin", str(bare)], cwd=repo, check=True)
        branch = subprocess.run(
            ["git", "branch", "--show-current"],
            cwd=repo,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        subprocess.run(["git", "push", "-u", "origin", "HEAD"], cwd=repo, check=True)
        monkeypatch.setattr("dmx.loop_tools._has_open_pr", lambda _root: True)
        (repo / ".dmx").mkdir(exist_ok=True)
        (repo / ".dmx" / "activeContext.md").write_text("note\n", encoding="utf-8")

        result = _commit_dmx_state(repo, "chore: sync loop state")

        assert result is None
        pushed = subprocess.run(
            ["git", "--git-dir", str(bare), "log", "-1", "--format=%s", branch],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        assert pushed == "chore: sync loop state"

    def test_does_not_push_when_other_commits_are_unpushed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo = tmp_path / "repo"
        repo.mkdir()
        bare = tmp_path / "origin.git"
        _init_real_git_repo(repo)
        subprocess.run(["git", "init", "--bare", "-q", str(bare)], check=True)
        subprocess.run(["git", "remote", "add", "origin", str(bare)], cwd=repo, check=True)
        branch = subprocess.run(
            ["git", "branch", "--show-current"],
            cwd=repo,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        subprocess.run(["git", "push", "-u", "origin", "HEAD"], cwd=repo, check=True)
        (repo / "README.md").write_text("unpushed\n", encoding="utf-8")
        subprocess.run(["git", "add", "README.md"], cwd=repo, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "unpushed work"], cwd=repo, check=True)
        monkeypatch.setattr("dmx.loop_tools._has_open_pr", lambda _root: True)
        (repo / ".dmx").mkdir(exist_ok=True)
        (repo / ".dmx" / "activeContext.md").write_text("note\n", encoding="utf-8")

        result = _commit_dmx_state(repo, "chore: sync loop state")

        assert result is not None
        assert "other unpushed commits" in result
        pushed = subprocess.run(
            ["git", "--git-dir", str(bare), "log", "-1", "--format=%s", branch],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        assert pushed == "initial"


class _LiveWorker:
    def done(self) -> bool:
        return False


def test_status_reports_a_live_worker_when_no_run_is_active(tmp_path: Path) -> None:
    (tmp_path / ".dmx").mkdir()
    _VALIDATION_TASKS["orphan"] = _LiveWorker()  # type: ignore[assignment]
    try:
        message = loop_status_message(tmp_path)
    finally:
        _VALIDATION_TASKS.pop("orphan", None)
    assert message.startswith("Validators are running")
