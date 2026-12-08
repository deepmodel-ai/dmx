"""Tests for bundled validator implementations.

Each validator's ``run()`` function is tested directly for speed. A couple
of end-to-end subprocess tests confirm the stdin/stdout contract wiring
(via ``validator_runner.run_validator``) actually works against the
bundled scripts on disk.
"""

from __future__ import annotations

import importlib.resources as pkg
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from dmx.loop_schema import load_loop
from dmx.validator_runner import run_validator
from dmx.validators import (
    check_plan_complete,
    check_pr_ready,
    check_spec_complete,
    run_tests,
    spec_adherence,
)

# ---------------------------------------------------------------------------
# check_spec_complete
# ---------------------------------------------------------------------------


class TestCheckSpecComplete:
    def _write_spec(self, tmp_path: Path, content: str) -> None:
        dmx = tmp_path / ".dmx"
        dmx.mkdir(parents=True, exist_ok=True)
        (dmx / "spec.md").write_text(content, encoding="utf-8")

    def test_missing_spec_fails(self, tmp_path: Path) -> None:
        result = check_spec_complete.run(tmp_path)
        assert result["pass"] is False
        assert any(c["name"] == "spec_exists" and not c["pass"] for c in result["checks"])

    def test_complete_spec_passes(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(check_spec_complete, "_current_branch", lambda _root: "feature-gh-1")
        self._write_spec(
            tmp_path,
            "---\nticket: GH-1\nbranch: feature-gh-1\n---\n"
            "Q: What?\nA: Rate limiting.\n\n"
            "## Technical Approach\nUse a token bucket per API key, stored in Redis.\n\n"
            "## Scope\n- Add rate limiter middleware\n- Add config for limits\n",
        )
        result = check_spec_complete.run(tmp_path)
        assert result["pass"] is True

    def test_branch_mismatch_fails_identity_check(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(check_spec_complete, "_current_branch", lambda _root: "feature-gh-2")
        self._write_spec(
            tmp_path,
            "---\nticket: GH-1\nbranch: feature-gh-1\n---\n"
            "Q: What?\nA: Rate limiting.\n\n"
            "## Technical Approach\nUse a token bucket per API key, stored in Redis.\n\n"
            "## Scope\n- Add rate limiter middleware\n- Add config for limits\n",
        )
        result = check_spec_complete.run(tmp_path)
        identity = next(c for c in result["checks"] if c["name"] == "spec_identity_matches_branch")
        assert identity["pass"] is False
        assert "feature-gh-1" in identity["message"]
        assert "feature-gh-2" in identity["message"]
        assert result["pass"] is False

    def test_missing_branch_fails_identity_check(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(check_spec_complete, "_current_branch", lambda _root: "feature-gh-2")
        self._write_spec(tmp_path, "---\nticket: GH-1\n---\n# Spec\n")
        result = check_spec_complete.run(tmp_path)
        identity = next(c for c in result["checks"] if c["name"] == "spec_identity_matches_branch")
        assert identity["pass"] is False
        assert "no branch" in identity["message"]

    def test_tbd_answers_fail_qa_check(self, tmp_path: Path) -> None:
        self._write_spec(
            tmp_path,
            "Q: What?\nA: TBD\n\n"
            "## Technical Approach\nUse a token bucket per API key, stored in Redis.\n\n"
            "## Scope\n- Add rate limiter middleware\n",
        )
        result = check_spec_complete.run(tmp_path)
        qa_check = next(c for c in result["checks"] if c["name"] == "qa_answered")
        assert qa_check["pass"] is False

    def test_dmx_create_ticket_numbered_answer_template_passes(self, tmp_path: Path) -> None:
        """The actual template dmx-create-ticket.md Step 9 writes — numbered
        questions with an indented 'Answer:' line, not 'Q:'/'A:'."""
        self._write_spec(
            tmp_path,
            "## Technical Approach\nUse a token bucket per API key, stored in Redis.\n\n"
            "## Scope\n- Add rate limiter middleware\n\n"
            "## Questions\n"
            "1. Should limits be per-key or per-owner?\n"
            "   Answer: Per-owner, matching how tiers are assigned.\n\n"
            "2. What happens on a burst at the boundary?\n"
            "   Answer: Reject with 429 and a Retry-After header.\n",
        )
        result = check_spec_complete.run(tmp_path)
        qa_check = next(c for c in result["checks"] if c["name"] == "qa_answered")
        assert qa_check["pass"] is True

    def test_unfilled_answer_template_fails_qa_check(self, tmp_path: Path) -> None:
        """A bare 'Answer:' with nothing after it — the un-filled-in
        template state — must still count as unanswered."""
        self._write_spec(
            tmp_path,
            "## Technical Approach\nUse a token bucket per API key, stored in Redis.\n\n"
            "## Scope\n- Add rate limiter middleware\n\n"
            "## Questions\n1. Should limits be per-key or per-owner?\n   Answer:\n",
        )
        result = check_spec_complete.run(tmp_path)
        qa_check = next(c for c in result["checks"] if c["name"] == "qa_answered")
        assert qa_check["pass"] is False

    def test_qa_answered_matches_dmx_create_ticket_live_template(self) -> None:
        """Drift guard, not a fixed-format test.

        Extracts the real ``## Questions`` block straight from
        dmx-create-ticket.md at test time, fills in its placeholders, and
        runs it through the actual ``_qa_answered`` check. If a future edit
        to that skill's template changes its answer format, this test
        fails immediately — the same class of bug this file's other tests
        were written to catch after it shipped silently once already.
        """
        skill_path = (
            Path(__file__).parent.parent
            / "src"
            / "dmx"
            / "skills"
            / "workflow"
            / "1-triage"
            / "dmx-create-ticket.md"
        )
        skill_content = skill_path.read_text(encoding="utf-8")

        match = re.search(
            r"^## Questions\n(.*?)(?=^```)",
            skill_content,
            re.MULTILINE | re.DOTALL,
        )
        assert match, "dmx-create-ticket.md '## Questions' template not found — did it move?"

        template_block = match.group(1)
        assert "Answer:" in template_block, (
            "dmx-create-ticket.md no longer scaffolds an 'Answer:' line — "
            "update this test and _qa_answered together"
        )

        filled_block = template_block.replace("{Question}", "Sample clarifying question?")
        filled_block = re.sub(
            r"Answer:\s*$", "Answer: Sample substantive answer.", filled_block, flags=re.MULTILINE
        )

        passed, message = check_spec_complete._qa_answered(filled_block)
        assert passed is True, message


# ---------------------------------------------------------------------------
# check_plan_complete
# ---------------------------------------------------------------------------


class TestCheckPlanComplete:
    def _write_tasks(self, tmp_path: Path, content: str) -> None:
        dmx = tmp_path / ".dmx"
        dmx.mkdir(parents=True, exist_ok=True)
        (dmx / "tasks.md").write_text(content, encoding="utf-8")

    def test_missing_tasks_fails(self, tmp_path: Path) -> None:
        result = check_plan_complete.run(tmp_path)
        assert result["pass"] is False
        assert any(c["name"] == "tasks_file_exists" and not c["pass"] for c in result["checks"])

    def test_complete_plan_passes(self, tmp_path: Path) -> None:
        self._write_tasks(
            tmp_path,
            "# Tasks\n\n## Phase 1: Data Model\n"
            "- [ ] Add RateLimitEntry model to app/models/rate_limit.py\n"
            "- [ ] Add migration for rate_limit_entries table\n",
        )
        result = check_plan_complete.run(tmp_path)
        assert result["pass"] is True

    def test_no_phases_fails(self, tmp_path: Path) -> None:
        self._write_tasks(tmp_path, "# Tasks\n\n- [ ] Do the thing\n")
        result = check_plan_complete.run(tmp_path)
        phases_check = next(c for c in result["checks"] if c["name"] == "phases_defined")
        assert phases_check["pass"] is False

    def test_vague_task_fails_description_check(self, tmp_path: Path) -> None:
        self._write_tasks(tmp_path, "## Phase 1: X\n- [ ] x\n")
        result = check_plan_complete.run(tmp_path)
        desc_check = next(c for c in result["checks"] if c["name"] == "tasks_have_descriptions")
        assert desc_check["pass"] is False


# ---------------------------------------------------------------------------
# spec_adherence
# ---------------------------------------------------------------------------


class TestSpecAdherence:
    """Grades ``.dmx/jobs/{job_id}/validation-report.json``, not skill_outputs prose."""

    def _write_report(self, tmp_path: Path, job_id: str, report: dict[str, object]) -> None:
        job_dir = tmp_path / ".dmx" / "jobs" / job_id
        job_dir.mkdir(parents=True, exist_ok=True)
        (job_dir / "validation-report.json").write_text(json.dumps(report), encoding="utf-8")

    def test_missing_report_fails_every_check(self, tmp_path: Path) -> None:
        result = spec_adherence.run(tmp_path, "main")
        assert result["pass"] is False
        assert {c["name"] for c in result["checks"]} == {
            "scope_matches_spec",
            "edge_cases_addressed",
            "no_regressions",
        }
        assert all(not c["pass"] for c in result["checks"])

    def test_missing_report_is_not_reworkable(self, tmp_path: Path) -> None:
        result = spec_adherence.run(tmp_path, "main")
        assert all(c["reworkable"] is False for c in result["checks"])

    def test_report_without_scope_items_is_not_reworkable(self, tmp_path: Path) -> None:
        self._write_report(tmp_path, "main", {"scope_items": [], "scope_creep": []})
        result = spec_adherence.run(tmp_path, "main")
        scope_check = next(c for c in result["checks"] if c["name"] == "scope_matches_spec")
        assert scope_check["reworkable"] is False

    def test_failed_checks_list_findings(self, tmp_path: Path) -> None:
        self._write_report(
            tmp_path,
            "main",
            {
                "scope_items": [
                    {"item": "Refund endpoint", "verdict": "missing"},
                    {"item": "Audit log", "verdict": "covered"},
                ],
                "scope_creep": [{"description": "Rewrote the logger"}],
                "regressions": [{"description": "Retries dropped"}],
                "edge_cases": [{"description": "Zero amount", "addressed": False}],
            },
        )
        checks = {c["name"]: c for c in spec_adherence.run(tmp_path, "main")["checks"]}
        assert checks["scope_matches_spec"]["findings"] == [
            "Missing scope item: Refund endpoint",
            "Out-of-scope change: Rewrote the logger",
        ]
        assert checks["no_regressions"]["findings"] == ["Regression: Retries dropped"]
        assert checks["edge_cases_addressed"]["findings"] == ["Unaddressed edge case: Zero amount"]
        assert all("reworkable" not in c for c in checks.values())

    def test_malformed_json_fails_every_check(self, tmp_path: Path) -> None:
        job_dir = tmp_path / ".dmx" / "jobs" / "main"
        job_dir.mkdir(parents=True, exist_ok=True)
        (job_dir / "validation-report.json").write_text("not json", encoding="utf-8")
        result = spec_adherence.run(tmp_path, "main")
        assert result["pass"] is False

    def test_scope_items_covered_passes(self, tmp_path: Path) -> None:
        self._write_report(
            tmp_path,
            "main",
            {
                "scope_items": [
                    {
                        "item": "Add rate limiter middleware",
                        "verdict": "covered",
                        "evidence": "app/middleware.py:12",
                    }
                ],
                "scope_creep": [],
                "regressions": [],
                "edge_cases": [],
            },
        )
        result = spec_adherence.run(tmp_path, "main")
        scope_check = next(c for c in result["checks"] if c["name"] == "scope_matches_spec")
        assert scope_check["pass"] is True

    def test_missing_scope_item_fails(self, tmp_path: Path) -> None:
        self._write_report(
            tmp_path,
            "main",
            {
                "scope_items": [
                    {"item": "Add rate limiter middleware", "verdict": "missing", "evidence": ""}
                ],
                "scope_creep": [],
                "regressions": [],
                "edge_cases": [],
            },
        )
        result = spec_adherence.run(tmp_path, "main")
        scope_check = next(c for c in result["checks"] if c["name"] == "scope_matches_spec")
        assert scope_check["pass"] is False

    def test_partial_scope_item_passes_but_is_noted(self, tmp_path: Path) -> None:
        self._write_report(
            tmp_path,
            "main",
            {
                "scope_items": [
                    {
                        "item": "Add rate limiter middleware",
                        "verdict": "partial",
                        "evidence": "app/middleware.py:12",
                    }
                ],
                "scope_creep": [],
                "regressions": [],
                "edge_cases": [],
            },
        )
        result = spec_adherence.run(tmp_path, "main")
        scope_check = next(c for c in result["checks"] if c["name"] == "scope_matches_spec")
        assert scope_check["pass"] is True
        assert "Add rate limiter middleware" in scope_check["message"]

    def test_scope_creep_fails(self, tmp_path: Path) -> None:
        self._write_report(
            tmp_path,
            "main",
            {
                "scope_items": [
                    {
                        "item": "Add rate limiter middleware",
                        "verdict": "covered",
                        "evidence": "app/middleware.py:12",
                    }
                ],
                "scope_creep": [
                    {"description": "Refactored unrelated auth module", "evidence": "app/auth.py:1"}
                ],
                "regressions": [],
                "edge_cases": [],
            },
        )
        result = spec_adherence.run(tmp_path, "main")
        scope_check = next(c for c in result["checks"] if c["name"] == "scope_matches_spec")
        assert scope_check["pass"] is False

    def test_regression_found_fails_no_regressions_check(self, tmp_path: Path) -> None:
        self._write_report(
            tmp_path,
            "main",
            {
                "scope_items": [],
                "scope_creep": [],
                "regressions": [
                    {
                        "description": "Removed input validation used elsewhere",
                        "evidence": "app/api.py:40",
                    }
                ],
                "edge_cases": [],
            },
        )
        result = spec_adherence.run(tmp_path, "main")
        regression_check = next(c for c in result["checks"] if c["name"] == "no_regressions")
        assert regression_check["pass"] is False

    def test_description_mentioning_regression_word_does_not_fail(self, tmp_path: Path) -> None:
        """The whole point of the fix: prose mentioning 'regression' isn't graded at all."""
        self._write_report(
            tmp_path,
            "main",
            {
                "scope_items": [
                    {
                        "item": "Fix login regression",
                        "verdict": "covered",
                        "evidence": "app/login.py:5",
                    }
                ],
                "scope_creep": [],
                "regressions": [],
                "edge_cases": [],
            },
        )
        result = spec_adherence.run(tmp_path, "main")
        regression_check = next(c for c in result["checks"] if c["name"] == "no_regressions")
        assert regression_check["pass"] is True

    def test_unaddressed_edge_case_fails(self, tmp_path: Path) -> None:
        self._write_report(
            tmp_path,
            "main",
            {
                "scope_items": [],
                "scope_creep": [],
                "regressions": [],
                "edge_cases": [{"description": "Empty input", "addressed": False, "evidence": ""}],
            },
        )
        result = spec_adherence.run(tmp_path, "main")
        edge_check = next(c for c in result["checks"] if c["name"] == "edge_cases_addressed")
        assert edge_check["pass"] is False

    def test_stale_report_fails_with_message(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(spec_adherence, "_current_head", lambda _root: "f" * 40)

        self._write_report(
            tmp_path,
            "main",
            {
                "commit": "0" * 40,
                "scope_items": [],
                "scope_creep": [],
                "regressions": [],
                "edge_cases": [],
            },
        )
        result = spec_adherence.run(tmp_path, "main")
        assert result["pass"] is False
        assert "stale" in result["message"].lower()


# ---------------------------------------------------------------------------
# run_tests
# ---------------------------------------------------------------------------


_NEEDS_GO = pytest.mark.skipif(shutil.which("go") is None, reason="needs the go toolchain")


@pytest.fixture(scope="session")
def _go_cache(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return tmp_path_factory.mktemp("go-cache")


@pytest.fixture
def isolated_go(_go_cache: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the developer's Go settings out of a real ``go test`` run.

    A ``GOWORK`` file elsewhere, ``go env -w`` flags, or a cache that is not
    writable would otherwise fail these tests instead of the code under test.
    """
    monkeypatch.setenv("GOENV", "off")
    monkeypatch.setenv("GOWORK", "off")
    monkeypatch.setenv("GOFLAGS", "")
    monkeypatch.setenv("GOTOOLCHAIN", "local")
    monkeypatch.setenv("GOCACHE", str(_go_cache))


def _write_go_module(root: Path, test_body: str | None = None) -> None:
    """Write a ``go.mod``, plus one ``_test.go`` file when *test_body* is given."""
    (root / "go.mod").write_text("module example.com/gh82\n\ngo 1.18\n", encoding="utf-8")
    if test_body is not None:
        (root / "x_test.go").write_text(
            f'package gh82\n\nimport "testing"\n\n{test_body}', encoding="utf-8"
        )


class TestRunTests:
    def test_no_recognized_command_fails(self, tmp_path: Path) -> None:
        result = run_tests.run(tmp_path)
        assert result["pass"] is False
        assert result["checks"] == [
            {"name": "tests_pass", "pass": False, "reworkable": False, "error": True}
        ]

    def test_makefile_target_passing(self, tmp_path: Path) -> None:
        (tmp_path / "Makefile").write_text(
            "test:\n\tpython3 -c \"print('ok')\"\n", encoding="utf-8"
        )
        result = run_tests.run(tmp_path)
        assert result["pass"] is True
        assert result["checks"][0]["name"] == "tests_pass"
        assert result["checks"][0]["pass"] is True

    def test_makefile_target_failing(self, tmp_path: Path) -> None:
        (tmp_path / "Makefile").write_text(
            'test:\n\tpython3 -c "import sys; sys.exit(1)"\n', encoding="utf-8"
        )
        result = run_tests.run(tmp_path)
        assert result["pass"] is False
        assert result["checks"][0]["pass"] is False

    def test_failing_tests_list_findings(self, tmp_path: Path) -> None:
        (tmp_path / "Makefile").write_text(
            "test:\n\t@echo 'collected 2 items'\n"
            "\t@echo 'FAILED tests/test_refund.py::test_partial - AssertionError'\n"
            "\t@echo 'ERROR tests/test_setup.py - ImportError'\n\t@exit 1\n",
            encoding="utf-8",
        )
        result = run_tests.run(tmp_path)
        [check] = result["checks"]
        assert check["pass"] is False
        assert "reworkable" not in check
        assert check["findings"] == [
            "`make test` (exit 2)",
            "FAILED tests/test_refund.py::test_partial - AssertionError",
            "ERROR tests/test_setup.py - ImportError",
        ]

    def test_a_single_command_with_unrecognised_output_says_why(self, tmp_path: Path) -> None:
        (tmp_path / "Makefile").write_text("test:\n\t@echo broken\n\t@exit 1\n", encoding="utf-8")
        (tmp_path / ".dmx").mkdir()
        (tmp_path / ".dmx" / "config.md").write_text(
            "test_known_failures: [test_x]\n", encoding="utf-8"
        )

        result = run_tests.run(tmp_path)

        assert result["pass"] is False
        assert "No failing-test lines were recognised in `make test`'s output" in result["message"]

    def test_passing_tests_have_no_rework_fields(self, tmp_path: Path) -> None:
        (tmp_path / "Makefile").write_text("test:\n\t@true\n", encoding="utf-8")
        [check] = run_tests.run(tmp_path)["checks"]
        assert "findings" not in check
        assert "reworkable" not in check

    def test_detects_pyproject_without_uv_lock(self, tmp_path: Path) -> None:
        (tmp_path / "pyproject.toml").write_text("[project]\nname = 'x'\n", encoding="utf-8")
        cmd = run_tests._detect_test_command(tmp_path)
        assert cmd == ["pytest", "-q"]

    def test_detects_pyproject_with_uv_lock(self, tmp_path: Path) -> None:
        (tmp_path / "pyproject.toml").write_text("[project]\nname = 'x'\n", encoding="utf-8")
        (tmp_path / "uv.lock").write_text("", encoding="utf-8")
        cmd = run_tests._detect_test_command(tmp_path)
        assert cmd == ["uv", "run", "pytest", "-q"]

    def test_detects_package_json_test_script(self, tmp_path: Path) -> None:
        (tmp_path / "package.json").write_text('{"scripts": {"test": "jest"}}', encoding="utf-8")
        cmd = run_tests._detect_test_command(tmp_path)
        assert cmd == ["npm", "test", "--silent"]

    def test_detects_go_mod(self, tmp_path: Path) -> None:
        _write_go_module(tmp_path)
        cmd = run_tests._detect_test_command(tmp_path)
        assert cmd == ["go", "test", "./..."]

    def test_makefile_target_wins_over_go_mod(self, tmp_path: Path) -> None:
        _write_go_module(tmp_path)
        (tmp_path / "Makefile").write_text("test:\n\tgo test ./...\n", encoding="utf-8")
        cmd = run_tests._detect_test_command(tmp_path)
        assert cmd == ["make", "test"]

    def test_package_json_test_script_wins_over_go_mod(self, tmp_path: Path) -> None:
        _write_go_module(tmp_path)
        (tmp_path / "package.json").write_text('{"scripts": {"test": "jest"}}', encoding="utf-8")
        cmd = run_tests._detect_test_command(tmp_path)
        assert cmd == ["npm", "test", "--silent"]

    def test_pyproject_wins_over_go_mod(self, tmp_path: Path) -> None:
        _write_go_module(tmp_path)
        (tmp_path / "pyproject.toml").write_text("[project]\nname = 'x'\n", encoding="utf-8")
        cmd = run_tests._detect_test_command(tmp_path)
        assert cmd == ["pytest", "-q"]

    def test_go_missing_from_path_is_reported_as_not_found(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _write_go_module(tmp_path)
        empty_bin = tmp_path / "empty-bin"
        empty_bin.mkdir()
        monkeypatch.setenv("PATH", str(empty_bin))

        result = run_tests.run(tmp_path)

        assert result["pass"] is False
        assert result["message"] == "Test command `go test ./...` not found on PATH"
        assert result["checks"] == [
            {"name": "tests_pass", "pass": False, "reworkable": False, "error": True}
        ]

    @_NEEDS_GO
    @pytest.mark.usefixtures("isolated_go")
    def test_go_module_passing(self, tmp_path: Path) -> None:
        _write_go_module(tmp_path, "func TestOK(t *testing.T) {}\n")
        result = run_tests.run(tmp_path)
        assert result["pass"] is True, result
        assert "ran `go test ./...`" in result["message"]
        assert result["checks"][0]["pass"] is True

    @_NEEDS_GO
    @pytest.mark.usefixtures("isolated_go")
    def test_go_module_failing(self, tmp_path: Path) -> None:
        _write_go_module(tmp_path, 'func TestFails(t *testing.T) { t.Fatal("boom") }\n')
        result = run_tests.run(tmp_path)
        assert result["pass"] is False
        assert result["checks"][0]["pass"] is False
        assert "boom" in result["checks"][0]["message"]

    def test_no_markers_detects_nothing(self, tmp_path: Path) -> None:
        assert run_tests._detect_test_command(tmp_path) is None

    def test_inner_timeout_stays_under_the_runner_limit(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        (tmp_path / "Makefile").write_text("test:\n\ttrue\n", encoding="utf-8")
        captured: dict[str, int] = {}

        def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            timeout = kwargs["timeout"]
            assert isinstance(timeout, int)
            captured["timeout"] = timeout
            raise subprocess.TimeoutExpired(cmd, timeout)

        monkeypatch.setattr(run_tests, "run_with_group_timeout", fake_run)

        result = run_tests.run(tmp_path, timeout_seconds=630, loop_name="validate")

        assert captured["timeout"] == run_tests.TEST_TIMEOUT_SECONDS
        assert "timed out after 600s" in result["message"]
        assert result["checks"][0]["reworkable"] is False
        assert "`timeout_seconds` (630)" in result["message"]
        assert "your `.dmx/loops/validate.yaml` if you have one" in result["message"]
        assert "shared source that provides the loop" in result["message"]
        assert (
            "If you use the bundled loop, copy it to `.dmx/loops/validate.yaml` first"
            in result["message"]
        )
        assert result["checks"][0]["pass"] is False

    def test_inner_timeout_defaults_to_600_without_a_contract_limit(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        (tmp_path / "Makefile").write_text("test:\n\ttrue\n", encoding="utf-8")
        captured: dict[str, int] = {}

        def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            timeout = kwargs["timeout"]
            assert isinstance(timeout, int)
            captured["timeout"] = timeout
            raise subprocess.TimeoutExpired(cmd, timeout)

        monkeypatch.setattr(run_tests, "run_with_group_timeout", fake_run)

        result = run_tests.run(tmp_path)

        assert captured["timeout"] == run_tests.TEST_TIMEOUT_SECONDS
        assert "timed out after 600s" in result["message"]
        assert "in the loop YAML" in result["message"]
        assert "shared source that provides the loop" in result["message"]
        assert "copy it into `.dmx/loops/` first" in result["message"]

    def test_bool_timeout_is_not_one_second(self) -> None:
        assert run_tests._inner_timeout(True) == run_tests.TEST_TIMEOUT_SECONDS

    def test_bundled_run_tests_inner_limit_is_under_the_runner(self) -> None:
        loops = Path(str(pkg.files("dmx") / "loops"))
        for name in ("dev", "validate"):
            cfg = load_loop(loops / f"{name}.yaml")
            validator = next(item for item in cfg.validators if item.tool == "run_tests")
            assert validator.timeout_seconds == 630
            inner = run_tests._inner_timeout(validator.timeout_seconds)
            assert inner == run_tests.TEST_TIMEOUT_SECONDS
            assert validator.timeout_seconds is not None
            assert inner < validator.timeout_seconds


# ---------------------------------------------------------------------------
# check_pr_ready
# ---------------------------------------------------------------------------


def _test_command(root: Path, line: str) -> None:
    """Write *line* (``test_command: ...`` and any more settings) to ``.dmx/config.md``."""
    (root / ".dmx").mkdir(exist_ok=True)
    (root / ".dmx" / "config.md").write_text(f"branch_base: main\n{line}\n", encoding="utf-8")


class TestConfiguredTestCommand:
    """``test_command`` in a repo without components (GH-142)."""

    def test_it_runs_instead_of_the_detected_command(self, tmp_path: Path) -> None:
        (tmp_path / "Makefile").write_text("test:\n\t@exit 1\n", encoding="utf-8")
        _test_command(tmp_path, "test_command: echo unit && echo integration")

        result = run_tests.run(tmp_path)

        assert result["pass"] is True, result
        assert result["message"] == ("Tests passed — ran `echo unit && echo integration` (exit 0)")

    def test_it_runs_where_nothing_is_detected(self, tmp_path: Path) -> None:
        _test_command(tmp_path, "test_command: true")

        result = run_tests.run(tmp_path)

        assert result["pass"] is True, result
        assert run_tests._detect_test_command(tmp_path) is None

    def test_quotes_are_removed(self, tmp_path: Path) -> None:
        _test_command(tmp_path, 'test_command: "echo ok"')

        assert run_tests._repo_command(tmp_path) == (["sh", "-c", "echo ok"], "echo ok")

    def test_without_it_the_command_is_detected(self, tmp_path: Path) -> None:
        _write_go_module(tmp_path)
        _test_command(tmp_path, "test_known_failures: [TestX]")

        assert run_tests._repo_command(tmp_path) == (["go", "test", "./..."], "go test ./...")

    def test_a_failure_lists_findings(self, tmp_path: Path) -> None:
        _test_command(
            tmp_path,
            "test_command: echo 'FAILED tests/test_refund.py::test_partial' && exit 1",
        )

        [check] = run_tests.run(tmp_path)["checks"]

        assert check["pass"] is False
        assert "reworkable" not in check
        assert check["findings"] == [
            "`echo 'FAILED tests/test_refund.py::test_partial' && exit 1` (exit 1)",
            "FAILED tests/test_refund.py::test_partial",
        ]

    def test_known_failures_apply(self, tmp_path: Path) -> None:
        _test_command(
            tmp_path,
            "test_command: echo 'FAILED tests/test_flaky.py::test_net' && exit 1\n"
            "test_known_failures: [test_flaky.py]",
        )

        result = run_tests.run(tmp_path)

        assert result["pass"] is True, result
        assert "known failures only" in result["message"]

    def test_no_command_says_where_to_set_one(self, tmp_path: Path) -> None:
        result = run_tests.run(tmp_path)

        assert "Set `test_command` in `.dmx/config.md`." in result["message"]

    def test_sh_missing_from_path_is_not_reworkable(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _test_command(tmp_path, "test_command: true")
        empty_bin = tmp_path / "empty-bin"
        empty_bin.mkdir()
        monkeypatch.setenv("PATH", str(empty_bin))

        result = run_tests.run(tmp_path)

        assert result["message"].startswith("`sh` not found on PATH, needed to run `true`")
        assert result["checks"] == [
            {"name": "tests_pass", "pass": False, "reworkable": False, "error": True}
        ]

    @_NEEDS_GO
    @pytest.mark.usefixtures("isolated_go")
    def test_go_unit_and_integration_tests(self, tmp_path: Path) -> None:
        _write_go_module(tmp_path, "func TestUnit(t *testing.T) {}\n")
        (tmp_path / "x_integration_test.go").write_text(
            '//go:build integration\n\npackage gh82\n\nimport "testing"\n\n'
            'func TestIntegration(t *testing.T) { t.Fatal("fixtures down") }\n',
            encoding="utf-8",
        )
        assert run_tests.run(tmp_path)["pass"] is True

        _test_command(tmp_path, "test_command: go test ./... && go test -tags integration ./...")
        result = run_tests.run(tmp_path)

        assert result["pass"] is False
        [check] = result["checks"]
        assert "fixtures down" in check["message"]
        assert "--- FAIL: TestIntegration (0.00s)" in check["findings"]


_GO_KNOWN = """package gh151

import "testing"

func TestKnown(t *testing.T) { t.Fatal("environment") }

func TestParent(t *testing.T) {
	t.Run("sub", func(t *testing.T) { t.Fatal("environment") })
	t.Run("fine", func(t *testing.T) {})
}

func TestPasses(t *testing.T) {}
"""


class TestGoKnownFailures:
    """Known failures for ``go test`` output (GH-151)."""

    def _output(self, root: Path, text: str) -> None:
        """A ``test_command`` that prints *text* and fails, as ``go test`` would."""
        (root / "out.txt").write_text(text, encoding="utf-8")
        _test_command(root, "test_command: cat out.txt; exit 1\ntest_known_failures: [TestUDF]")

    def test_package_summary_lines_are_not_new_failures(self, tmp_path: Path) -> None:
        self._output(
            tmp_path,
            "--- FAIL: TestUDF (0.09s)\n    udf_test.go:10: disabled\nFAIL\n"
            "FAIL\tgithub.com/x/y\t15.306s\nok  \tgithub.com/x/y/lz4\t1.2s\n",
        )

        result = run_tests.run(tmp_path)

        assert result["pass"] is True, result
        assert "known failures only" in result["message"]

    def test_a_package_that_failed_without_a_test_still_fails(self, tmp_path: Path) -> None:
        self._output(
            tmp_path,
            "--- FAIL: TestUDF (0.09s)\nFAIL\nFAIL\tgithub.com/x/y\t15.306s\n"
            "panic: boom\nFAIL\tgithub.com/x/z\t0.105s\n"
            "FAIL\tgithub.com/x/w [build failed]\n",
        )

        result = run_tests.run(tmp_path)

        assert result["pass"] is False
        [check] = result["checks"]
        assert check["findings"][1:] == [
            "FAIL\tgithub.com/x/z\t0.105s",
            "FAIL\tgithub.com/x/w [build failed]",
        ]
        assert "Not in known_failures: FAIL\tgithub.com/x/z\t0.105s" in result["message"]

    def test_jest_file_lines_still_count(self, tmp_path: Path) -> None:
        self._output(tmp_path, "FAIL src/refund.test.js\n")

        assert run_tests.run(tmp_path)["pass"] is False

    @_NEEDS_GO
    @pytest.mark.usefixtures("isolated_go")
    def test_a_real_go_module(self, tmp_path: Path) -> None:
        (tmp_path / "go.mod").write_text("module example.com/gh151\n\ngo 1.18\n", encoding="utf-8")
        (tmp_path / "x_test.go").write_text(_GO_KNOWN, encoding="utf-8")
        (tmp_path / ".dmx").mkdir()
        config = tmp_path / ".dmx" / "config.md"

        config.write_text("test_known_failures: [TestKnown, TestParent/sub]\n", encoding="utf-8")
        listed = run_tests.run(tmp_path)
        assert listed["pass"] is True, listed
        assert "Known failures: TestKnown, TestParent/sub" in listed["message"]

        config.write_text("test_known_failures: [TestKnown]\n", encoding="utf-8")
        unlisted = run_tests.run(tmp_path)
        assert unlisted["pass"] is False
        assert "Not in known_failures: --- FAIL: TestParent/sub" in unlisted["message"]
        assert "--- FAIL: TestParent (" not in unlisted["message"]


class TestNotReworkableValidators:
    def test_check_pr_ready_failures_are_not_reworkable(self, tmp_path: Path) -> None:
        result = check_pr_ready.run(tmp_path, {"ticket_ref": None})
        failed = [c for c in result["checks"] if not c["pass"]]
        assert failed
        assert all(c["reworkable"] is False for c in failed)

    def test_spec_and_plan_failures_are_not_reworkable(self, tmp_path: Path) -> None:
        for module in (check_spec_complete, check_plan_complete):
            failed = [c for c in module.run(tmp_path, {})["checks"] if not c["pass"]]
            assert failed
            assert all(c["reworkable"] is False for c in failed)


class TestCheckPrReady:
    def test_no_ticket_ref_passes_ticket_check(self, tmp_path: Path) -> None:
        result = check_pr_ready.run(tmp_path, {"ticket_ref": None})
        ticket_check = next(c for c in result["checks"] if c["name"] == "ticket_transitioned")
        assert ticket_check["pass"] is True

    def test_ticket_ref_reports_manual_confirmation(self, tmp_path: Path) -> None:
        result = check_pr_ready.run(tmp_path, {"ticket_ref": "gh-123"})
        ticket_check = next(c for c in result["checks"] if c["name"] == "ticket_transitioned")
        assert ticket_check["pass"] is True
        assert "gh-123" in ticket_check["message"]

    def test_no_memory_bank_files_fails_memory_check(self, tmp_path: Path) -> None:
        result = check_pr_ready.run(tmp_path, {"ticket_ref": None})
        memory_check = next(c for c in result["checks"] if c["name"] == "memory_updated")
        assert memory_check["pass"] is False

    def test_active_context_present_passes_memory_check(self, tmp_path: Path) -> None:
        dmx = tmp_path / ".dmx"
        dmx.mkdir(parents=True, exist_ok=True)
        (dmx / "activeContext.md").write_text("# Active Context\n", encoding="utf-8")
        result = check_pr_ready.run(tmp_path, {"ticket_ref": None})
        memory_check = next(c for c in result["checks"] if c["name"] == "memory_updated")
        assert memory_check["pass"] is True

    def test_uncommitted_dmx_changes_fail_memory_check(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """GH-15: a skill that edits .dmx/ without committing (e.g.
        update-memory chained after create-pr already opened the PR) must
        not be reported as "memory updated" — the edits aren't actually in
        the PR until they're committed."""
        dmx = tmp_path / ".dmx"
        dmx.mkdir(parents=True, exist_ok=True)
        (dmx / "activeContext.md").write_text("# Active Context\n", encoding="utf-8")
        monkeypatch.setattr(check_pr_ready, "_dirty_dmx_files", lambda _root: ["activeContext.md"])

        result = check_pr_ready.run(tmp_path, {"ticket_ref": None})

        memory_check = next(c for c in result["checks"] if c["name"] == "memory_updated")
        assert memory_check["pass"] is False
        assert "uncommitted" in memory_check["message"].lower()
        assert "activeContext.md" in memory_check["message"]

    def test_clean_tree_does_not_trigger_dirty_check(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        dmx = tmp_path / ".dmx"
        dmx.mkdir(parents=True, exist_ok=True)
        (dmx / "activeContext.md").write_text("# Active Context\n", encoding="utf-8")
        monkeypatch.setattr(check_pr_ready, "_dirty_dmx_files", lambda _root: [])

        result = check_pr_ready.run(tmp_path, {"ticket_ref": None})

        memory_check = next(c for c in result["checks"] if c["name"] == "memory_updated")
        assert memory_check["pass"] is True

    def test_dirty_dmx_files_returns_empty_outside_a_git_repo(self, tmp_path: Path) -> None:
        """The real (non-monkeypatched) implementation must not raise or
        misreport when run outside a git repo — same fail-open behavior as
        the pre-existing HEAD~1 diff check."""
        assert check_pr_ready._dirty_dmx_files(tmp_path) == []

    def _run_git(self, tmp_path: Path, *args: str) -> None:
        import subprocess

        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)

    def test_dirty_dmx_files_detects_real_uncommitted_changes(self, tmp_path: Path) -> None:
        """End-to-end against a real git repo — an uncommitted .dmx/ edit is
        detected regardless of whether it's staged."""
        self._run_git(tmp_path, "init", "-q")
        self._run_git(tmp_path, "config", "user.email", "test@example.com")
        self._run_git(tmp_path, "config", "user.name", "Test")
        dmx = tmp_path / ".dmx"
        dmx.mkdir()
        (dmx / "activeContext.md").write_text("initial\n", encoding="utf-8")
        self._run_git(tmp_path, "add", ".")
        self._run_git(tmp_path, "commit", "-q", "-m", "initial commit")

        assert check_pr_ready._dirty_dmx_files(tmp_path) == []

        # Unstaged edit.
        (dmx / "activeContext.md").write_text("edited without committing\n", encoding="utf-8")
        assert check_pr_ready._dirty_dmx_files(tmp_path) == [".dmx/activeContext.md"]

        # Staged edit.
        self._run_git(tmp_path, "add", ".")
        assert check_pr_ready._dirty_dmx_files(tmp_path) == [".dmx/activeContext.md"]

        result = check_pr_ready.run(tmp_path, {"ticket_ref": None})
        memory_check = next(c for c in result["checks"] if c["name"] == "memory_updated")
        assert memory_check["pass"] is False

    def test_dirty_job_state_does_not_fail_memory_check(self, tmp_path: Path) -> None:
        """GH-37: an uncommitted .dmx/jobs/ write (the loop runtime's own
        bookkeeping — see GH-23) is not a memory-bank edit and must not
        fail memory_updated, even though it's genuinely dirty under .dmx/.

        Mirrors the real release-loop sequence: create-pr commits
        .dmx/*.md, then loop_advance writes the paused job-state JSON
        without committing it, then check_pr_ready runs against that tree.
        """
        self._run_git(tmp_path, "init", "-q")
        self._run_git(tmp_path, "config", "user.email", "test@example.com")
        self._run_git(tmp_path, "config", "user.name", "Test")
        dmx = tmp_path / ".dmx"
        dmx.mkdir()
        (dmx / "activeContext.md").write_text("committed by create-pr\n", encoding="utf-8")
        self._run_git(tmp_path, "add", ".")
        self._run_git(tmp_path, "commit", "-q", "-m", "chore: sync memory bank")

        # Simulate loop_advance's uncommitted pause-state write.
        jobs_dir = dmx / "jobs" / "PAY-1"
        jobs_dir.mkdir(parents=True)
        (jobs_dir / "release-task1.json").write_text('{"status": "paused"}\n', encoding="utf-8")

        assert check_pr_ready._dirty_dmx_files(tmp_path) == []

        result = check_pr_ready.run(tmp_path, {"ticket_ref": None})
        memory_check = next(c for c in result["checks"] if c["name"] == "memory_updated")
        assert memory_check["pass"] is True

    def test_dirty_memory_bank_file_still_fails_alongside_dirty_job_state(
        self, tmp_path: Path
    ) -> None:
        """A genuinely forgotten .dmx/*.md edit must still fail even when
        .dmx/jobs/ is also dirty at the same time."""
        self._run_git(tmp_path, "init", "-q")
        self._run_git(tmp_path, "config", "user.email", "test@example.com")
        self._run_git(tmp_path, "config", "user.name", "Test")
        dmx = tmp_path / ".dmx"
        dmx.mkdir()
        (dmx / "activeContext.md").write_text("initial\n", encoding="utf-8")
        self._run_git(tmp_path, "add", ".")
        self._run_git(tmp_path, "commit", "-q", "-m", "initial commit")

        (dmx / "activeContext.md").write_text("edited without committing\n", encoding="utf-8")
        jobs_dir = dmx / "jobs" / "PAY-1"
        jobs_dir.mkdir(parents=True)
        (jobs_dir / "release-task1.json").write_text('{"status": "paused"}\n', encoding="utf-8")

        assert check_pr_ready._dirty_dmx_files(tmp_path) == [".dmx/activeContext.md"]

        result = check_pr_ready.run(tmp_path, {"ticket_ref": None})
        memory_check = next(c for c in result["checks"] if c["name"] == "memory_updated")
        assert memory_check["pass"] is False

    def test_dirty_non_markdown_top_level_file_still_fails(self, tmp_path: Path) -> None:
        """The fix for GH-37 excludes .dmx/jobs/ specifically — it must not
        widen into "only .md files count". A dirty top-level non-.md file
        (e.g. shared-sources.yaml) must still be caught, same as before."""
        self._run_git(tmp_path, "init", "-q")
        self._run_git(tmp_path, "config", "user.email", "test@example.com")
        self._run_git(tmp_path, "config", "user.name", "Test")
        dmx = tmp_path / ".dmx"
        dmx.mkdir()
        (dmx / "activeContext.md").write_text("initial\n", encoding="utf-8")
        (dmx / "shared-sources.yaml").write_text("shared_sources: []\n", encoding="utf-8")
        self._run_git(tmp_path, "add", ".")
        self._run_git(tmp_path, "commit", "-q", "-m", "initial commit")

        (dmx / "shared-sources.yaml").write_text(
            "shared_sources: [{name: acme}]\n", encoding="utf-8"
        )

        assert check_pr_ready._dirty_dmx_files(tmp_path) == [".dmx/shared-sources.yaml"]

        result = check_pr_ready.run(tmp_path, {"ticket_ref": None})
        memory_check = next(c for c in result["checks"] if c["name"] == "memory_updated")
        assert memory_check["pass"] is False


# ---------------------------------------------------------------------------
# End-to-end subprocess contract (bundled scripts on disk)
# ---------------------------------------------------------------------------


class TestBundledValidatorSubprocessContract:
    def test_check_plan_complete_via_subprocess(self, tmp_path: Path) -> None:
        dmx = tmp_path / ".dmx"
        dmx.mkdir(parents=True, exist_ok=True)
        (dmx / "tasks.md").write_text(
            "## Phase 1: X\n- [ ] Add RateLimitEntry model\n", encoding="utf-8"
        )
        result = run_validator("check_plan_complete", tmp_path, {}, "goal", {"job_id": "J"})
        assert result["pass"] is True
        assert result["tool"] == "check_plan_complete"

    def test_check_pr_ready_via_subprocess(self, tmp_path: Path) -> None:
        result = run_validator(
            "check_pr_ready", tmp_path, {}, "goal", {"job_id": "J", "ticket_ref": None}
        )
        assert result["pass"] is False
        names = {c["name"] for c in result["checks"]}
        assert names == {"pr_exists", "ticket_transitioned", "memory_updated"}

    @_NEEDS_GO
    @pytest.mark.usefixtures("isolated_go")
    def test_run_tests_on_a_go_module_via_subprocess(self, tmp_path: Path) -> None:
        _write_go_module(tmp_path, "func TestOK(t *testing.T) {}\n")
        result = run_validator("run_tests", tmp_path, {}, "goal", {"job_id": "J"})
        assert result["pass"] is True, result
        assert result["tool"] == "run_tests"
        assert "ran `go test ./...`" in result["message"]
