"""Loop history recorded as it happens: transitions, reasons, activity, identity (GH-173)."""

from __future__ import annotations

import json
import subprocess
import threading
from typing import TYPE_CHECKING, Any

import pytest
from fastmcp import Client
from pydantic import ValidationError

from dmx.loop_history import (
    ACTIVE_GAP_SECONDS,
    TICKET_FILE,
    activity_summary,
    note_activity,
    record_transition,
    resolve_segment,
)
from dmx.loop_schema import LoopConfig
from dmx.loop_state import (
    find_active_run,
    rename_job,
    supersede_pr_snapshots,
    write_initial_state,
    write_state,
)
from dmx.loop_tools import snapshot_loop_for_pr
from dmx.server import create_app
from tests.test_rework import (
    _CHALLENGE,
    _SCOPE_FAIL,
    JOB,
    _active,
    _fail,
    _install_stubs,
    _job_dir,
    _Session,
    _set_results,
    _state,
    _write_loop,
)

if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The same repo as the rework tests: stub validators and a GH-1 ticket."""
    _install_stubs(tmp_path)
    dmx = tmp_path / ".dmx"
    dmx.mkdir()
    (dmx / "config.md").write_text("branch_base: main\n", encoding="utf-8")
    (dmx / "spec.md").write_text(
        "---\nticket: GH-1\nbranch: feature-gh-1\n---\n# Spec\n", encoding="utf-8"
    )
    monkeypatch.setattr("dmx.loop_tools.current_branch", lambda _root: "feature-gh-1")
    monkeypatch.setattr("dmx.loop_state.current_branch", lambda _root: "feature-gh-1")
    _job_dir(tmp_path).mkdir(parents=True)
    (_job_dir(tmp_path) / "tasks.md").write_text(
        "# GH-1 tasks\n\n## Phase 1: Build it\n\n- [x] Build the thing\n", encoding="utf-8"
    )
    return tmp_path


def _timeline(root: Path, loop: str, task_id: str) -> list[dict[str, Any]]:
    return _state(root, loop, task_id)["timeline"]


def _pairs(timeline: list[dict[str, Any]]) -> list[tuple[str, str | None]]:
    return [(entry["status"], entry.get("reason")) for entry in timeline]


def _paused_reasons(timeline: list[dict[str, Any]]) -> list[str | None]:
    return [entry.get("reason") for entry in timeline if entry["status"] == "paused"]


# ---------------------------------------------------------------------------
# Pause reasons, one per path
# ---------------------------------------------------------------------------


class TestPauseReasons:
    @pytest.mark.asyncio
    async def test_a_human_gate_pause_is_an_approval(self, workspace: Path) -> None:
        async with Client(create_app()) as client:
            s = _Session(client, workspace)
            await s.call("run_loop", name="validate")
            gate = await s.call("loop_advance", output="report written", skill="validate")
            assert "HUMAN GATE" in gate
        loop, task_id = _active(workspace)
        timeline = _timeline(workspace, loop, task_id)
        assert timeline[0]["event"] == "run.started"
        assert _pairs(timeline)[-1] == ("paused", "approval")

    @pytest.mark.asyncio
    async def test_a_failed_check_without_rework(self, workspace: Path) -> None:
        _write_loop(workspace, "challenge", _CHALLENGE.format(failure="    trigger_loop: null"))
        _set_results(workspace, challenge_check=_fail("holds_up", "Race on refund retries"))
        async with Client(create_app()) as client:
            s = _Session(client, workspace)
            await s.call("run_loop", name="challenge")
            await s.finish("challenge", "challenged")
        loop, task_id = _active(workspace)
        assert _paused_reasons(_timeline(workspace, loop, task_id)) == ["approval", "failed_check"]

    @pytest.mark.asyncio
    async def test_rework_starting_is_a_rework_review_not_a_failed_check(
        self, workspace: Path
    ) -> None:
        _set_results(workspace, spec_adherence=_SCOPE_FAIL)
        async with Client(create_app()) as client:
            s = _Session(client, workspace)
            await s.call("run_loop", name="validate")
            await s.finish("validate", "report written")
        loop, task_id = _active(workspace)
        timeline = _timeline(workspace, loop, task_id)
        assert _paused_reasons(timeline) == ["approval", "rework_review"]
        assert "failed_check" not in [entry.get("reason") for entry in timeline]

    @pytest.mark.asyncio
    async def test_rework_without_approval_goes_straight_to_reworking(
        self, workspace: Path
    ) -> None:
        _write_loop(
            workspace,
            "challenge",
            _CHALLENGE.format(
                failure="    rework:\n      loop: dev\n      max_rounds: 1\n      approve: false"
            ),
        )
        _set_results(workspace, challenge_check=_fail("holds_up", "Race on refund retries"))
        async with Client(create_app()) as client:
            s = _Session(client, workspace)
            await s.call("run_loop", name="challenge")
            await s.finish("challenge", "challenged")
        parent = next(
            run
            for run in (
                json.loads(path.read_text(encoding="utf-8"))
                for path in _job_dir(workspace).glob("challenge-*.json")
            )
        )
        statuses = [entry["status"] for entry in parent["timeline"]]
        assert statuses[-2:] == ["validating", "reworking"]
        assert _paused_reasons(parent["timeline"]) == ["approval"]

    @pytest.mark.asyncio
    async def test_rework_exhausted_is_rework_stopped(self, workspace: Path) -> None:
        _write_loop(
            workspace,
            "challenge",
            _CHALLENGE.format(
                failure="    rework:\n      loop: dev\n      max_rounds: 1\n      approve: false"
            ),
        )
        _set_results(workspace, challenge_check=_fail("holds_up", "Race on refund retries"))
        async with Client(create_app()) as client:
            s = _Session(client, workspace)
            await s.call("run_loop", name="challenge")
            await s.finish("challenge", "challenged")
            await s.run_dev_round()
            await s.finish("challenge", "challenged")
        loop, task_id = _active(workspace)
        assert _state(workspace, loop, task_id)["rework"]["stage"] == "exhausted"
        assert _paused_reasons(_timeline(workspace, loop, task_id))[-1] == "rework_stopped"

    @pytest.mark.asyncio
    async def test_a_crashed_validator_is_a_validator_error(self, workspace: Path) -> None:
        _set_results(workspace, spec_adherence="crash")
        async with Client(create_app()) as client:
            s = _Session(client, workspace)
            await s.call("run_loop", name="validate")
            await s.finish("validate", "report")
        loop, task_id = _active(workspace)
        assert _paused_reasons(_timeline(workspace, loop, task_id))[-1] == "validator_error"

    @pytest.mark.asyncio
    async def test_a_check_marked_error_is_a_validator_error(self, workspace: Path) -> None:
        _write_loop(workspace, "challenge", _CHALLENGE.format(failure="    trigger_loop: null"))
        _set_results(
            workspace,
            challenge_check=_fail("holds_up", "timed out", reworkable=False, error=True),
        )
        async with Client(create_app()) as client:
            s = _Session(client, workspace)
            await s.call("run_loop", name="challenge")
            await s.finish("challenge", "challenged")
        loop, task_id = _active(workspace)
        assert _paused_reasons(_timeline(workspace, loop, task_id))[-1] == "validator_error"

    @pytest.mark.asyncio
    async def test_not_reworkable_during_rework_is_rework_stopped(self, workspace: Path) -> None:
        _set_results(workspace, spec_adherence=_SCOPE_FAIL)
        async with Client(create_app()) as client:
            s = _Session(client, workspace)
            await s.call("run_loop", name="validate")
            await s.finish("validate", "report written")
            await s.call("loop_continue")
            await s.run_dev_round()
            _set_results(workspace, spec_adherence="crash")
            await s.finish("validate", "report written")
        loop, task_id = _active(workspace)
        assert _state(workspace, loop, task_id)["rework"]["stage"] == "stopped"
        assert _paused_reasons(_timeline(workspace, loop, task_id))[-1] == "rework_stopped"


# ---------------------------------------------------------------------------
# Timeline mechanics
# ---------------------------------------------------------------------------


class TestTimeline:
    def test_only_a_change_of_status_or_reason_adds_an_entry(self) -> None:
        state: dict[str, Any] = {"task_id": "t", "status": "running"}
        assert record_transition(state)
        assert not record_transition(state)
        state["status"] = "paused"
        assert record_transition(state, reason="approval")
        assert not record_transition(state, reason="approval")
        assert record_transition(state, reason="rework_review")
        assert [entry["event"] for entry in state["timeline"]] == [
            "run.started",
            "run.status",
            "run.status",
        ]

    def test_closing_and_reopening(self) -> None:
        state: dict[str, Any] = {"task_id": "t", "status": "running"}
        record_transition(state)
        state.update(status="failed", outcome="failure")
        record_transition(state)
        state["status"] = "paused"
        record_transition(state, reason="rework_review")
        events = [entry["event"] for entry in state["timeline"]]
        assert events == ["run.started", "run.closed", "run.reopened"]
        assert state["timeline"][1]["outcome"] == "failure"

    def test_entries_have_ids_and_the_dmx_version(self) -> None:
        state: dict[str, Any] = {"task_id": "t", "status": "running", "client": "cursor"}
        record_transition(state)
        entry = state["timeline"][0]
        assert len(entry["id"]) == 36
        assert entry["client"] == "cursor"
        assert "at" in entry

    def test_superseded_snapshot_is_closed(self, tmp_path: Path) -> None:
        write_initial_state(tmp_path, "release", JOB, "old", ["create-pr"], {"status": "complete"})
        supersede_pr_snapshots(tmp_path, JOB, keep_task_id="new")
        path = tmp_path / ".dmx" / "jobs" / JOB / "release-old.json"
        timeline = json.loads(path.read_text(encoding="utf-8"))["timeline"]
        assert timeline[-1]["event"] == "run.closed"
        assert timeline[-1]["outcome"] == "warning"


# ---------------------------------------------------------------------------
# Locking
# ---------------------------------------------------------------------------


def test_concurrent_writers_lose_no_update(tmp_path: Path) -> None:
    write_initial_state(tmp_path, "dev", JOB, "t1", ["implement"], {"status": "running"})
    count = 150

    def writer(prefix: str) -> None:
        for i in range(count):
            write_state(tmp_path, JOB, "dev", "t1", {f"{prefix}{i}": i})

    threads = [threading.Thread(target=writer, args=(p,)) for p in ("a", "b")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    state = json.loads((tmp_path / ".dmx" / "jobs" / JOB / "dev-t1.json").read_text())
    for prefix in ("a", "b"):
        assert all(f"{prefix}{i}" in state for i in range(count)), prefix


# ---------------------------------------------------------------------------
# Activity
# ---------------------------------------------------------------------------


class TestActivity:
    def test_working_time_and_gaps(self) -> None:
        note_activity("act-1", None, now=1000.0)
        note_activity("act-1", "running", now=1060.0)
        note_activity("act-1", "running", now=1060.0 + ACTIVE_GAP_SECONDS + 60)
        assert activity_summary("act-1") == {"agent_working_s": 60, "gaps_min": [11.0]}

    def test_time_while_paused_is_not_counted(self) -> None:
        note_activity("act-2", None, now=0.0)
        note_activity("act-2", "paused", now=5000.0)
        note_activity("act-2", "running", now=5030.0)
        assert activity_summary("act-2") == {"agent_working_s": 30, "gaps_min": []}

    def test_unknown_run_has_no_summary(self) -> None:
        assert activity_summary("never-seen") is None

    @pytest.mark.asyncio
    async def test_derived_figures_reach_the_run_file(self, workspace: Path) -> None:
        async with Client(create_app()) as client:
            s = _Session(client, workspace)
            await s.call("run_loop", name="validate")
            await s.call("loop_advance", output="report written", skill="validate")
        loop, task_id = _active(workspace)
        derived = _state(workspace, loop, task_id)["derived"]
        assert set(derived) == {"agent_working_s", "gaps_min"}

    @pytest.mark.asyncio
    async def test_activity_is_never_staged(self, workspace: Path) -> None:
        subprocess.run(["git", "init", "-q"], cwd=workspace, check=True)
        async with Client(create_app()) as client:
            s = _Session(client, workspace)
            await s.call("run_loop", name="validate")
            await s.call("loop_advance", output="report written", skill="validate")
            await s.call("loop_status")
        subprocess.run(["git", "add", ".dmx/"], cwd=workspace, check=True)
        subprocess.run(["git", "add", "."], cwd=workspace, check=True)
        staged = subprocess.run(
            ["git", "diff", "--cached", "--name-only"],
            cwd=workspace,
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        assert "activity" not in staged
        assert ".cache" not in staged

    @pytest.mark.asyncio
    async def test_loop_status_leaves_the_run_file_unchanged(self, workspace: Path) -> None:
        async with Client(create_app()) as client:
            s = _Session(client, workspace)
            await s.call("run_loop", name="validate")
            await s.call("loop_advance", output="report written", skill="validate")
            loop, task_id = _active(workspace)
            path = _job_dir(workspace) / f"{loop}-{task_id}.json"
            before = path.read_bytes()
            await s.call("loop_status")
            await s.call("loop_status")
        assert path.read_bytes() == before


# ---------------------------------------------------------------------------
# Run settings, ready and identity
# ---------------------------------------------------------------------------


class TestRunSettings:
    @pytest.mark.asyncio
    async def test_a_run_records_its_segment_and_ready_skill(self, workspace: Path) -> None:
        async with Client(create_app()) as client:
            s = _Session(client, workspace)
            await s.call("run_loop", name="validate")
        loop, task_id = _active(workspace)
        state = _state(workspace, loop, task_id)
        assert state["segment"] == "build"
        assert state["ready_after"] == "create-pr"

    def test_segment_resolution(self) -> None:
        assert resolve_segment("spec", None) == "define"
        assert resolve_segment("release", None) == "ready"
        assert resolve_segment("refund-review", None) == "build"
        assert resolve_segment("spec", "build") == "build"

    def test_ready_after_must_be_one_of_the_skills(self) -> None:
        with pytest.raises(ValidationError, match="ready_after"):
            LoopConfig.model_validate(
                {"name": "ship", "skills": ["open-mr"], "ready_after": "open-mrr"}
            )

    @pytest.mark.asyncio
    async def test_a_ticket_file_is_created_once(self, workspace: Path) -> None:
        async with Client(create_app()) as client:
            s = _Session(client, workspace)
            await s.call("run_loop", name="validate")
            first = json.loads((_job_dir(workspace) / TICKET_FILE).read_text())
            await s.finish("validate", "report")
        second = json.loads((_job_dir(workspace) / TICKET_FILE).read_text())
        assert first == second
        assert len(first["ticket_uuid"]) == 36

    def test_the_ticket_file_moves_with_a_renamed_job(self, tmp_path: Path) -> None:
        pending = tmp_path / ".dmx" / "jobs" / "_pending-abc"
        write_initial_state(tmp_path, "spec", "_pending-abc", "t1", ["create-ticket"])
        (pending / TICKET_FILE).write_text('{"ticket_uuid": "u-1"}', encoding="utf-8")
        rename_job(tmp_path, "_pending-abc", "GH-9")
        moved = tmp_path / ".dmx" / "jobs" / "GH-9" / TICKET_FILE
        assert json.loads(moved.read_text())["ticket_uuid"] == "u-1"


class TestReadyMoment:
    def _repo(self, root: Path) -> None:
        subprocess.run(["git", "init", "-q"], cwd=root, check=True)
        subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty"]
            + ["-m", "init"],
            cwd=root,
            check=True,
        )

    def _on_skill(self, root: Path, skills: list[str], ready_after: str) -> None:
        write_initial_state(
            root,
            "release",
            JOB,
            "r1",
            skills,
            {
                "status": "running",
                "current_skill_index": len(skills) - 1,
                "ready_after": ready_after,
            },
        )

    def test_a_retry_records_another_ready_entry(
        self, workspace: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._repo(workspace)
        self._on_skill(workspace, ["prune-jobs", "create-pr"], "create-pr")
        monkeypatch.setattr("dmx.loop_tools._find_active", lambda _root: (JOB, "release", "r1"))
        snapshot_loop_for_pr(workspace)
        again = snapshot_loop_for_pr(workspace)
        assert "already recorded" in again
        timeline = _state(workspace, "release", "r1")["timeline"]
        ready = [entry for entry in timeline if entry["event"] == "ready"]
        assert len(ready) == 2
        assert all(len(entry["sha"]) == 40 for entry in ready)
        assert _state(workspace, "release", "r1")["status"] == "complete"

    def test_a_custom_ready_skill(self, workspace: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self._on_skill(workspace, ["build", "open-mr"], "open-mr")
        monkeypatch.setattr("dmx.loop_tools._find_active", lambda _root: (JOB, "release", "r1"))
        message = snapshot_loop_for_pr(workspace)
        assert "Recorded" in message
        assert _state(workspace, "release", "r1")["status"] == "complete"

    def test_the_wrong_skill_is_refused(
        self, workspace: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._on_skill(workspace, ["build", "open-mr"], "create-pr")
        monkeypatch.setattr("dmx.loop_tools._find_active", lambda _root: (JOB, "release", "r1"))
        assert "not on create-pr" in snapshot_loop_for_pr(workspace)


def test_an_older_run_file_still_resolves(tmp_path: Path) -> None:
    write_initial_state(tmp_path, "dev", JOB, "t1", ["implement"], {"status": "running"})
    path = tmp_path / ".dmx" / "jobs" / JOB / "dev-t1.json"
    data = json.loads(path.read_text())
    for key in ("timeline", "segment", "ready_after", "derived"):
        data.pop(key, None)
    path.write_text(json.dumps(data), encoding="utf-8")
    assert find_active_run(tmp_path, JOB) == ("dev", "t1")
    write_state(tmp_path, JOB, "dev", "t1", {"status": "paused"}, reason="approval")
    assert json.loads(path.read_text())["timeline"][0]["reason"] == "approval"


# ---------------------------------------------------------------------------
# A ticket with known timings, end to end
# ---------------------------------------------------------------------------


class _Clock:
    def __init__(self) -> None:
        self.now = 1_000_000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, minutes: float) -> None:
        self.now += minutes * 60


@pytest.mark.asyncio
async def test_known_timings(workspace: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An approval wait, a failure that goes through rework, and a long idle gap."""
    clock = _Clock()
    monkeypatch.setattr("dmx.loop_history.time.time", clock)
    _set_results(workspace, spec_adherence=_SCOPE_FAIL)
    async with Client(create_app()) as client:
        s = _Session(client, workspace)
        await s.call("run_loop", name="validate")
        _loop, parent_id = _active(workspace)
        clock.advance(2)  # the agent works on the skill
        await s.call("get_skill_definition", name="validate")
        clock.advance(25)  # a long quiet gap mid-skill
        await s.call("loop_advance", output="report written", skill="validate")
        clock.advance(30)  # waiting at the approval gate: not agent time
        await s.call("loop_continue")  # validators fail -> rework review
        clock.advance(45)  # the developer reviews the rework tasks
        await s.call("loop_continue")  # rework starts in dev
        dev_loop, dev_id = _active(workspace)
        clock.advance(3)
        await s.call("loop_advance", output="implemented the rework", skill="implement-next-phase")

    parent = _state(workspace, "validate", parent_id)
    assert _paused_reasons(parent["timeline"]) == ["approval", "rework_review"]
    assert parent["timeline"][-1]["status"] == "reworking"
    # 2 minutes working, then a 25-minute gap; the 30- and 45-minute waits
    # were pauses, so they don't count.
    assert parent["derived"] == {"agent_working_s": 120, "gaps_min": [25.0]}

    child = _state(workspace, dev_loop, dev_id)
    assert child["rework_parent"]["task_id"] == parent_id
    assert child["derived"]["agent_working_s"] == 180
    assert _paused_reasons(child["timeline"]) == ["approval"]


@pytest.mark.asyncio
async def test_first_validator_results_survive_a_later_pass(workspace: Path) -> None:
    """First-pass yield needs the first evaluation, which later rounds replace (GH-176)."""
    _write_loop(workspace, "challenge", _CHALLENGE.format(failure="    trigger_loop: null"))
    _set_results(workspace, challenge_check=_fail("holds_up", "Race on refund retries"))
    async with Client(create_app()) as client:
        s = _Session(client, workspace)
        await s.call("run_loop", name="challenge")
        await s.finish("challenge", "challenged")
        loop, task_id = _active(workspace)
        _set_results(workspace)
        await s.call("loop_continue")
    state = _state(workspace, loop, task_id)
    first = state["first_validator_results"][0]["checks"][0]
    final = state["validator_results"][0]["checks"][0]
    assert first == {"name": "holds_up", "pass": False}
    assert final["pass"] is True
