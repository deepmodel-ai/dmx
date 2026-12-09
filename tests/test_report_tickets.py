"""``dmx report``: where dmx tickets' time went, from the loop history (GH-176)."""

from __future__ import annotations

import json
import os
import subprocess
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytest

from dmx.report import build_report, write_report
from dmx.report.loops import RunRecord, TicketRecord, read_loop_history
from dmx.report.render import render_html, render_tickets_csv
from dmx.report.tickets import measure_ticket

if TYPE_CHECKING:
    from pathlib import Path

T0 = datetime(2026, 3, 2, 9, 0, tzinfo=UTC)
UNTIL = datetime(2026, 6, 30, tzinfo=UTC)


def _at(minutes: float) -> str:
    return (T0 + timedelta(minutes=minutes)).isoformat()


def _run(
    loop: str,
    task: str,
    steps: list[tuple[float, str, str | None]],
    *,
    segment: str | None = None,
    gaps: list[float] | None = None,
    ready: tuple[float, str] | None = None,
    **extra: Any,
) -> dict[str, Any]:
    """A run file: timeline steps are ``(minute, status, reason)``."""
    timeline = [
        {"id": f"{task}-{i}", "at": _at(m), "event": "run.status", "status": st}
        | ({"reason": r} if r else {})
        for i, (m, st, r) in enumerate(steps)
    ]
    if ready:
        timeline.append(
            {"id": f"{task}-ready", "at": _at(ready[0]), "event": "ready", "status": "complete"}
            | {"sha": ready[1]}
        )
    data: dict[str, Any] = {
        "loop_name": loop,
        "job_id": "GH-7",
        "task_id": task,
        "status": steps[-1][1] if not ready else "complete",
        "timeline": timeline,
    }
    if segment:
        data["segment"] = segment
    if gaps is not None:
        data["derived"] = {"agent_working_s": 0, "gaps_min": gaps}
    data.update(extra)
    return data


def _ticket(*runs: dict[str, Any], report: dict[str, Any] | None = None) -> TicketRecord:
    ticket = TicketRecord(key="t-1", folder="GH-7", legacy=False)
    ticket.runs = [RunRecord("GH-7", r) for r in runs]
    ticket.validation_report = report
    return ticket


# The story, in minutes from 09:00:
#   spec      0–20   (define; not in build-to-ready)
#   dev      30–90   running, with a 40-minute quiet gap; paused for approval 90–150
#            150–200 running; complete 200
#   validate 210–240 running, 240–250 validating, failed_check 250–310,
#            310–330 validating, complete 330
#   release  340–360 running, ready at 360
def _story(**dev_extra: Any) -> TicketRecord:
    return _ticket(
        _run("spec", "s1", [(0, "running", None), (20, "complete", None)]),
        _run(
            "dev",
            "d1",
            [
                (30, "running", None),
                (90, "paused", "approval"),
                (150, "running", None),
                (200, "complete", None),
            ],
            gaps=[40.0],
            **dev_extra,
        ),
        _run(
            "validate",
            "v1",
            [
                (210, "running", None),
                (240, "validating", None),
                (250, "paused", "failed_check"),
                (310, "validating", None),
                (330, "complete", None),
            ],
            gaps=[],
            first_validator_results=[
                {"checks": [{"name": "tests_pass", "pass": False}, {"name": "lint", "pass": True}]}
            ],
        ),
        _run("release", "r1", [(340, "running", None)], ready=(360, "abc123")),
        report={
            "scope_items": [{"verdict": "covered"}, {"verdict": "partial"}],
            "scope_creep": [],
            "regressions": [],
        },
    )


class TestMeasure:
    def test_build_to_ready_and_categories(self) -> None:
        t = measure_ticket(_story(), UNTIL)
        assert t.delivered
        assert t.ready_from_snapshot and t.ready_sha == "abc123"
        assert t.build_to_ready == pytest.approx(5.5)  # 30 → 360 minutes
        assert t.define == pytest.approx(0.5)
        assert t.waiting["approval"] == pytest.approx(1.0)
        assert t.waiting["failed_check"] == pytest.approx(1.0)
        # Gaps with no run open: 200–210, 330–340.
        assert t.waiting["between_loops"] == pytest.approx(20 / 60)
        running = 60 + 50 + 30 + 10 + 20 + 20  # dev, dev, validate, validating ×2, release
        assert t.working + t.quiet + t.stalled == pytest.approx(running / 60)
        assert t.quiet == pytest.approx(40 / 60)
        assert t.stalled == 0

    def test_counts_and_quality(self) -> None:
        t = measure_ticket(_story(), UNTIL)
        assert t.unplanned_stops == 1
        assert t.approvals == 1
        assert t.approval_waits == [pytest.approx(1.0)]
        assert sorted(t.first_pass) == [("lint", True), ("tests_pass", False)]
        assert t.conformance == "partial"
        assert [round(v, 2) for v in t.validating] == [0.17, 0.33]

    def test_a_lower_stall_threshold_moves_quiet_to_stalled(self) -> None:
        default = measure_ticket(_story(), UNTIL)
        strict = measure_ticket(_story(), UNTIL, stall_minutes=15)
        assert strict.quiet == pytest.approx(15 / 60)
        assert strict.stalled == pytest.approx(25 / 60)
        total = default.working + default.quiet + default.stalled
        assert strict.working + strict.quiet + strict.stalled == pytest.approx(total)

    def test_a_long_wait_is_parked(self) -> None:
        t = measure_ticket(_story(), UNTIL, park_hours=0.5)
        assert "approval" not in t.waiting
        assert t.parked["approval"] == pytest.approx(1.0)
        assert t.approval_waits == []

    def test_without_a_snapshot_the_last_run_end_counts(self) -> None:
        ticket = _ticket(
            _run("dev", "d1", [(0, "running", None), (60, "complete", None)]),
        )
        t = measure_ticket(ticket, UNTIL)
        assert not t.ready_from_snapshot
        assert t.delivered and t.build_to_ready == pytest.approx(1.0)

    def test_an_open_run_is_in_flight(self) -> None:
        ticket = _ticket(_run("dev", "d1", [(0, "running", None), (60, "paused", "approval")]))
        assert measure_ticket(ticket, UNTIL).in_flight

    def test_a_reworking_parent_defers_to_its_rework_run(self) -> None:
        ticket = _ticket(
            _run(
                "validate",
                "v1",
                [
                    (0, "running", None),
                    (30, "reworking", None),
                    (90, "running", None),
                    (100, "complete", None),
                ],
            ),
            _run(
                "dev",
                "d2",
                [(35, "running", None), (85, "complete", None)],
                rework_parent={"loop_name": "validate", "task_id": "v1"},
            ),
        )
        t = measure_ticket(ticket, UNTIL)
        # 30–35 and 85–90: the parent waits on a child that isn't running.
        assert t.waiting["between_loops"] == pytest.approx(10 / 60)
        assert t.working == pytest.approx(90 / 60)

    def test_a_ticket_from_before_the_timeline(self) -> None:
        ticket = _ticket(
            {
                "loop_name": "dev",
                "job_id": "GH-1",
                "task_id": "old",
                "status": "complete",
                "timestamp": _at(0),
                "updated_at": _at(120),
                "validator_results": [{"checks": [{"name": "tests_pass", "pass": True}]}],
            }
        )
        t = measure_ticket(ticket, UNTIL)
        assert not t.has_timeline
        assert t.first_pass == []  # its final results may not have been its first
        # Counted as delivered, but its only ready moment is the file's last
        # change, which a rewrite can move: no time measures.
        assert t.delivered
        assert t.build_to_ready is None
        assert t.working == 0.0

    def test_first_results_fall_back_to_final_ones_only_when_they_must_be_first(self) -> None:
        clean = _run(
            "validate",
            "v",
            [(0, "running", None), (10, "complete", None)],
            validator_results=[{"checks": [{"name": "a", "pass": True}]}],
        )
        failed = _run(
            "validate",
            "w",
            [(0, "running", None), (5, "paused", "failed_check"), (10, "complete", None)],
            validator_results=[{"checks": [{"name": "a", "pass": True}]}],
        )
        assert measure_ticket(_ticket(clean), UNTIL).first_pass == [("a", True)]
        assert measure_ticket(_ticket(failed), UNTIL).first_pass == []


# ---------------------------------------------------------------------------
# Reading from git, end to end
# ---------------------------------------------------------------------------


def _git(root: Path, *args: str, when: str = "2026-03-03T10:00:00Z") -> str:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Dev",
        "GIT_AUTHOR_EMAIL": "dev@example.com",
        "GIT_COMMITTER_NAME": "Dev",
        "GIT_COMMITTER_EMAIL": "dev@example.com",
        "GIT_AUTHOR_DATE": when,
        "GIT_COMMITTER_DATE": when,
    }
    return subprocess.run(
        ["git", "-C", str(root), *args], check=True, capture_output=True, text=True, env=env
    ).stdout.strip()


def _write_job(root: Path, folder: str, files: dict[str, Any]) -> None:
    job = root / ".dmx" / "jobs" / folder
    job.mkdir(parents=True, exist_ok=True)
    for name, data in files.items():
        text = data if isinstance(data, str) else json.dumps(data)
        (job / name).write_text(text, encoding="utf-8")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path
    _git(root, "init", "-q", "-b", "main")
    _git(root, "remote", "add", "origin", "https://github.com/acme/app.git")
    (root / ".dmx").mkdir()
    (root / ".dmx/config.md").write_text("branch_base: main\n", encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "Initial", when="2026-03-01T10:00:00Z")
    story = _story()
    files: dict[str, Any] = {"spec.md": "# Spec\n", "ticket.json": {"ticket_uuid": "u-7"}}
    for run in story.runs:
        files[f"{run.loop_name}-{run.task_id}.json"] = run.data
    files["validation-report.json"] = story.validation_report
    _write_job(root, "GH-7", files)
    (root / "src.py").write_text("x = 1\n" * 30, encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "Add x (#7)", when="2026-03-03T10:00:00Z")
    # A later release prunes the folder; the history still has it.
    _git(root, "rm", "-q", "-r", ".dmx/jobs/GH-7")
    _git(root, "commit", "-q", "-m", "Release (#8)", when="2026-03-10T10:00:00Z")
    # 0.4.2 kept runs of several tickets here: not counted.
    _write_job(root, "none", {"dev-z.json": _run("dev", "z", [(0, "running", None)])})
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "Old leftovers (#9)", when="2026-03-11T10:00:00Z")
    return root


class TestFromGit:
    def test_pruned_tickets_are_read_from_history(self, repo: Path) -> None:
        tickets = read_loop_history(repo, ["main"], ".dmx/jobs", UNTIL)
        assert [t.key for t in tickets] == ["u-7"]
        assert {r.loop_name for r in tickets[0].runs} == {"spec", "dev", "validate", "release"}
        assert tickets[0].validation_report is not None

    def test_the_newest_committed_version_wins(self, repo: Path) -> None:
        story = _story()
        newer = dict(story.runs[1].data, status="complete", note="newer")
        _write_job(repo, "GH-7", {"dev-d1.json": newer, "ticket.json": {"ticket_uuid": "u-7"}})
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "-m", "Touch (#10)", when="2026-03-12T10:00:00Z")
        tickets = read_loop_history(repo, ["main"], ".dmx/jobs", UNTIL)
        dev = next(r for r in tickets[0].runs if r.loop_name == "dev")
        assert dev.data["note"] == "newer"

    def test_the_report_section(self, repo: Path) -> None:
        report = build_report(
            repo,
            since=datetime(2026, 1, 1, tzinfo=UTC),
            until=UNTIL,
            fetch_pulls=None,
            fetch_changes=None,
        )
        section = report.inside
        assert section is not None
        assert [t.job_id for t in section.tickets] == ["GH-7"]
        assert section.sizes == {"u-7": "S"}
        assert section.build_to_ready().p50 == pytest.approx(5.5)
        page = render_html(report, UNTIL)
        assert "dmx tickets: where the time went" in page
        assert "Spec conformance, self-assessed" in page
        assert "between_loops" not in page
        rows = render_tickets_csv(report).splitlines()
        assert len(rows) == 2 and rows[1].startswith("u-7,GH-7,")

    def test_changes_after_ready(self, repo: Path) -> None:
        def pulls(owner: str, name: str, numbers: list[int]):  # type: ignore[no-untyped-def]
            from dmx.report.history import GitHubPull  # noqa: PLC0415

            return {
                n: GitHubPull(
                    number=n,
                    created_at=datetime(2026, 3, 2, tzinfo=UTC),
                    merged_at=datetime(2026, 3, 3, 10, tzinfo=UTC),
                    head_ref="feature",
                    author_is_bot=False,
                    head_oid=f"head{n}",
                )
                for n in numbers
            }, None

        calls = []

        def changes(owner: str, name: str, base: str, head: str) -> int:
            calls.append((owner, name, base, head))
            return 12

        report = build_report(
            repo,
            since=datetime(2026, 1, 1, tzinfo=UTC),
            until=UNTIL,
            fetch_pulls=pulls,
            fetch_changes=changes,
            list_pulls=lambda *_args: ([], None),
        )
        assert calls == [("acme", "app", "abc123", "head7")]
        assert report.inside is not None
        assert report.inside.changes_after == {"u-7": 12}

    def test_three_files_are_written(self, repo: Path) -> None:
        report = build_report(
            repo, since=datetime(2026, 1, 1, tzinfo=UTC), until=UNTIL, fetch_pulls=None
        )
        paths = write_report(report, repo, today=datetime(2026, 6, 30, 12, tzinfo=UTC))
        assert [p.name for p in paths] == [
            "dmx-report-2026-06-30.html",
            "dmx-report-2026-06-30.csv",
            "dmx-report-2026-06-30-tickets.csv",
        ]


def test_setup_checks_fold_into_one_line() -> None:
    """Checks from define and ready runs aren't listed with the build checks (GH-184)."""
    from dmx.report.inside import TicketSection  # noqa: PLC0415
    from dmx.report.render import _quality_section  # noqa: PLC0415

    story = _story()
    spec = story.runs[0]
    spec.data["first_validator_results"] = [{"checks": [{"name": "spec_exists", "pass": True}]}]
    measured = measure_ticket(story, UNTIL)
    assert measured.setup_checks == {"spec_exists"}
    section = TicketSection(stall_minutes=120, park_hours=24, tickets=[measured])
    html = _quality_section(section)
    assert "Tests pass" in html
    assert "Spec exists" not in html
    assert "Setup checks in the spec, plan and release loops: 1 of 1 passed first time." in html
