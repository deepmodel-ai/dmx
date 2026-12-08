"""Bundled validator: run_tests.

Runs ``test_command`` from ``.dmx/config.md`` through ``sh -c`` from the
repo root when it is set (GH-142). Otherwise detects the project's test
command from common markers (``pyproject.toml`` + ``uv.lock``,
``package.json`` test script, ``Makefile`` test target, ``go.mod``) and runs
it. Detection is intentionally conservative rather than guessing: a repo
whose tests need more than the detected command sets ``test_command``.

In a repo with ``.dmx/components/`` (GH-89), it runs each touched
component's tests and those of the components that depend on them instead,
as :func:`dmx.component_tests.plan_tests` decides, one after another within
the same time budget, and reports one line per run. The ``tests_pass``
check fails when any run fails or a touched component has no test command.

For rework (GH-115), a failed ``tests_pass`` lists ``findings``: each failed
run and the lines that name a failing test. When nothing failed because of
the code (no test command, a tool not on PATH, a component with no ``test``,
a timeout), it is marked ``reworkable: false`` and ``error: true`` instead
(GH-173). A run whose tests fail without naming a failing test is
``reworkable: false`` but not an error.

Contract
--------
Called by the orchestrator via subprocess. The input contract is written to
stdin as JSON::

    python validators/run_tests.py < contract.json

    {
      "skill_outputs": {...},
      "goal_state": "...",
      "loop_context": {
        ...,
        "workspace_root": "/path/to/repo",
        "timeout_seconds": 630,
        "loop_name": "validate"
      }
    }

Exits 0 on pass, 1 on failure.
Writes JSON to stdout::

    {
      "pass": true,
      "message": "Tests passed — ran `uv run pytest -q`",
      "checks": [{"name": "tests_pass", "pass": true}]
    }

Note: this validator does not measure coverage, so it never reports a
``coverage_threshold`` check. A team that measures coverage should override
this validator and declare that check in its own loop YAML.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

# Bundled validators run under dmx's interpreter and may import dmx. See #12.
from dmx.component_tests import (  # noqa: PLC2701
    KNOWN_FAILURES_KEY,
    TestRun,
    _test_command,
    plan_tests,
)
from dmx.components import COMPONENT_FILE, COMPONENTS_DIR, has_components
from dmx.group_timeout import run_with_group_timeout
from dmx.ticket_routing import read_config_list
from dmx.validator_runner import _where_to_set_timeout

TEST_TIMEOUT_SECONDS = 600
# Leave the runner time to receive this validator's own timeout result.
TIMEOUT_MARGIN_SECONDS = 30


def _detect_test_command(workspace_root: Path) -> list[str] | None:
    if (workspace_root / "pyproject.toml").exists():
        if (workspace_root / "uv.lock").exists():
            return ["uv", "run", "pytest", "-q"]
        return ["pytest", "-q"]

    package_json = workspace_root / "package.json"
    if package_json.exists():
        try:
            pkg = json.loads(package_json.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            pkg = {}
        if "test" in pkg.get("scripts", {}):
            return ["npm", "test", "--silent"]

    makefile = workspace_root / "Makefile"
    if makefile.exists() and "test:" in makefile.read_text(encoding="utf-8"):
        return ["make", "test"]

    # Checked last, so a repo with one of the markers above keeps its command.
    if (workspace_root / "go.mod").exists():
        return ["go", "test", "./..."]

    return None


def _repo_command(workspace_root: Path) -> tuple[list[str], str] | None:
    """The command for a repo without components, and how it is shown.

    ``test_command`` from ``.dmx/config.md`` when it is set (GH-142), run
    through ``sh -c`` as a component's ``test`` is; else the detected one.
    """
    configured = _test_command(workspace_root)
    if configured is not None:
        return ["sh", "-c", configured], configured
    detected = _detect_test_command(workspace_root)
    if detected is None:
        return None
    return detected, " ".join(detected)


def _inner_timeout(timeout_seconds: int | None) -> int:
    """Seconds for the test command.

    When the runner passed ``timeout_seconds``, stay strictly under it so
    this timeout is the one that gets reported. With no contract limit,
    keep :data:`TEST_TIMEOUT_SECONDS`.
    """
    if (
        isinstance(timeout_seconds, bool)
        or not isinstance(timeout_seconds, int)
        or timeout_seconds < 1
    ):
        return TEST_TIMEOUT_SECONDS
    if timeout_seconds > TIMEOUT_MARGIN_SECONDS:
        return timeout_seconds - TIMEOUT_MARGIN_SECONDS
    return max(1, timeout_seconds - 1)


def _timeout_result(
    cmd_str: str,
    inner: int,
    timeout_seconds: int | None,
    loop_name: str | None,
) -> dict[str, Any]:
    where = _where_to_set_timeout(loop_name)
    if timeout_seconds is None:
        detail = f"Test command `{cmd_str}` timed out after {inner}s."
    else:
        detail = (
            f"Test command `{cmd_str}` timed out after {inner}s, "
            f"under `timeout_seconds` ({timeout_seconds})."
        )
    return {
        "pass": False,
        "message": f"{detail} {where}",
        "checks": [{"name": "tests_pass", "pass": False, "reworkable": False, "error": True}],
    }


# Lines that name a failing test: pytest, jest/vitest and go test (GH-115).
_FAILING_TEST_RE = re.compile(r"^(?:FAILED\b|ERROR\b|FAIL\b|--- FAIL:)")


# What ``go test`` prints for each package: a failed one ends with a bare
# ``FAIL`` and ``FAIL\t<package>\t<time>``, others with ``ok`` or ``?`` (GH-151).
_GO_PACKAGE_END_RE = re.compile(r"^(?:FAIL\t|ok\s|\?\s)")
_GO_TEST_RE = re.compile(r"^--- FAIL: (\S+)")


def _without_go_summaries(lines: list[str]) -> list[str]:
    """*lines* without Go's summary of a package whose own tests failed (GH-151).

    ``go test`` ends a failed package with a bare ``FAIL`` and
    ``FAIL\t<package>\t<time>``, and a failed run with one more bare
    ``FAIL``. The bare ones say nothing the package lines don't, so they
    are dropped. A package's line is dropped when the package printed a
    ``--- FAIL:`` line, because those tests decide. A package that failed
    without one (a panic, a build or setup failure, ``TestMain``) keeps it,
    so the run still fails. Lines are in Go's order: each package's
    output, then its summary.
    """
    if not any(line.startswith("FAIL\t") for line in lines):
        return lines
    kept: list[str] = []
    failed_test = False
    for line in lines:
        if line == "FAIL":
            continue
        if line.startswith("--- FAIL:"):
            failed_test = True
        elif _GO_PACKAGE_END_RE.match(line):
            ends_failed_package = failed_test and line.startswith("FAIL\t")
            failed_test = False
            if ends_failed_package:
                continue
        kept.append(line)
    return kept


def _without_go_parents(lines: list[str]) -> list[str]:
    """*lines* without a Go test whose subtests failed; its subtests' lines count (GH-151)."""
    names = [m.group(1) for line in lines if (m := _GO_TEST_RE.match(line))]
    return [
        line
        for line in lines
        if not (m := _GO_TEST_RE.match(line))
        or not any(other.startswith(m.group(1) + "/") for other in names)
    ]


# pytest's own section headers, such as ``____ TestA.test_b ____`` (GH-129).
_SECTION_RE = re.compile(r"^_{3,} (.+?) _{3,}$")
_ERROR_SECTION_RE = re.compile(r"^ERROR (?:at (?:setup|teardown) of |collecting )(.+)$")
_PRETTY_TABLE = "Summary of Failures"
_TRUNCATED = "…"


def _failing_tests(output: str) -> list[str]:
    """The lines of *output* that name a failing test.

    pytest-pretty replaces pytest's ``FAILED`` lines with a table, so when
    there are none and that table is there, the failing tests come from
    pytest's section headers instead, with the table's file paths (GH-129).
    """
    stripped = _without_go_summaries([line.strip() for line in output.splitlines()])
    lines = _without_go_parents([line for line in stripped if _FAILING_TEST_RE.match(line)])
    if lines or _PRETTY_TABLE not in output:
        return lines
    return _pretty_failures(output)


def _pretty_rows(output: str) -> list[tuple[str | None, str]]:
    """``(file, function)`` for each row of pytest-pretty's table; a cut-off file is None."""
    rows: list[tuple[str | None, str]] = []
    for line in output.splitlines():
        if not line.lstrip().startswith("│"):
            continue
        cells = [cell.strip() for cell in line.strip().strip("│").split("│")]
        if len(cells) < 2 or not cells[1]:
            continue
        file = cells[0] if cells[0] and not cells[0].endswith(_TRUNCATED) else None
        rows.append((file, cells[1]))
    return rows


def _test_id(name: str) -> str:
    """``TestA.test_b[x.y]`` → ``TestA::test_b[x.y]``: dots in parameters stay."""
    head, bracket, params = name.partition("[")
    return head.replace(".", "::") + bracket + params


def _pretty_failures(output: str) -> list[str]:
    rows = _pretty_rows(output)
    found: list[str] = []
    for line in output.splitlines():
        match = _SECTION_RE.match(line.strip())
        if not match:
            continue
        name = match.group(1)
        error = _ERROR_SECTION_RE.match(name)
        if error:
            found.append(f"ERROR {_test_id(error.group(1))}")
            continue
        file = None
        for index, (row_file, function) in enumerate(rows):
            if function == name or (
                function.endswith(_TRUNCATED) and name.startswith(function[: -len(_TRUNCATED)])
            ):
                file = row_file
                del rows[index]
                break
        test = _test_id(name)
        found.append(f"FAILED {file}::{test}" if file else f"FAILED {test}")
    return found


_KNOWN_FAILURES_HINT = (
    "A test that fails on the base branch too, or only on some machines, can be listed under "
    "`known_failures` in the component's `test` entry (or `test_known_failures` in "
    "`.dmx/config.md`). An entry matches every failing test whose line contains it, so a file, "
    "a class or a test name covers all the tests in it. Only list failures this change didn't "
    "cause; `dmx check` shows them."
)
_NOTHING_RECOGNISED = (
    "No failing-test lines were recognised in {label}'s output, so its known_failures couldn't "
    "match. dmx reads pytest's `FAILED`/`ERROR` lines (and pytest-pretty's table), Jest's "
    "`FAIL` and Go's `--- FAIL:`; check whether a plugin or flag changes that output."
)

# A run that passed, or failed only on listed known failures (GH-118).
_PASSING = frozenset({"passed", "known failures"})

# pytest exits 5 when it collected nothing (GH-117).
_NO_TESTS_EXIT = 5


def _set_test(component_id: str) -> str:
    """How to give *component_id* a test command."""
    path = f"{COMPONENTS_DIR}/{component_id}/{COMPONENT_FILE}"
    return "set `test: {cmd: ..., cwd: ...}` in " + path


def _nothing_collected(proc: subprocess.CompletedProcess[str]) -> bool:
    return proc.returncode == _NO_TESTS_EXIT and "no tests ran" in (proc.stdout + proc.stderr)


def _judge(
    proc: subprocess.CompletedProcess[str], known: tuple[str, ...]
) -> tuple[str, list[str], list[str], list[str]]:
    """``(status, unlisted failing lines, known ids that failed, known ids that didn't)``.

    A failed run whose failing-test lines all name a known failure passes as
    ``known failures`` (GH-118). One with no recognisable lines still fails.
    """
    failing = _failing_tests(proc.stdout + proc.stderr) if proc.returncode != 0 else []
    unlisted = [line for line in failing if not any(k in line for k in known)]
    seen = [k for k in known if any(k in line for line in failing)]
    unseen = [k for k in known if k not in seen]
    if proc.returncode == 0:
        return "passed", [], [], unseen
    if failing and not unlisted:
        return "known failures", [], seen, unseen
    return "failed", unlisted, seen, unseen


def _not_listed(failing: list[str]) -> str:
    """Name the failing lines no known failure covers, so the cause is plain (GH-151)."""
    shown = failing[:10]
    more = f" (and {len(failing) - len(shown)} more)" if len(failing) > len(shown) else ""
    return f"Not in known_failures: {'; '.join(shown)}{more}"


def _known_notes(seen: list[str], unseen: list[str]) -> list[str]:
    notes: list[str] = []
    if seen:
        notes.append(f"Known failures: {', '.join(seen)}")
    if unseen:
        notes.append(
            f"Listed known failures that didn't fail: {', '.join(unseen)} "
            "(remove them from known_failures if they pass now)"
        )
    return notes


# A summary line shows at most this much of a command (GH-137). The full
# command is in component.yaml, and in dmx check.
_SHOWN_COMMAND = 100


def _shown(command: str) -> str:
    """*command*, with the middle of a long one left out."""
    if len(command) <= _SHOWN_COMMAND:
        return command
    head = _SHOWN_COMMAND * 2 // 3
    tail = _SHOWN_COMMAND - head - 3
    return f"{command[:head]} … {command[-tail:]}"


def _tail(proc: subprocess.CompletedProcess[str]) -> str:
    return "\n".join((proc.stdout + proc.stderr).strip().splitlines()[-20:])


def _run_one(root: Path, test: TestRun, remaining: float) -> dict[str, Any]:
    """Run *test* within *remaining* seconds. ``status`` is passed, failed, missing or timeout."""
    record: dict[str, Any] = {
        "components": list(test.components),
        "command": test.command,
        "cwd": test.cwd,
    }
    try:
        proc = run_with_group_timeout(
            list(test.argv), timeout=max(1, int(remaining)), cwd=str(root / test.cwd)
        )
    except FileNotFoundError:
        line = f"`{test.argv[0]}` not found on PATH"
        if test.argv[0] == "sh" and sys.platform == "win32":
            line += " (`test` and `test_command` run through `sh`: install Git for Windows)"
        return {**record, "status": "missing", "line": line}
    except subprocess.TimeoutExpired:
        limit = max(1, int(remaining))
        return {
            **record,
            "status": "timeout",
            "line": f"{_shown(test.command)} timed out after {limit}s",
        }
    where = f" in {test.cwd}" if test.cwd != "." else ""
    if _nothing_collected(proc):
        return {
            **record,
            "status": "no tests",
            "exit": proc.returncode,
            "line": f"{_shown(test.command)}{where} collected no tests (exit 5)",
        }
    status, failing, seen, unseen = _judge(proc, test.known_failures)
    only = ", known failures only" if status == "known failures" else ""
    return {
        **record,
        "status": status,
        "exit": proc.returncode,
        "line": f"{_shown(test.command)}{where} (exit {proc.returncode}{only})",
        "output": "" if status != "failed" else _tail(proc),
        "failing": failing,
        "known": seen,
        "unseen": unseen if status != "failed" else [],
        "listed": bool(test.known_failures),
        "recognised": bool(failing or seen),
    }


def run_components(
    workspace_root: Path,
    timeout_seconds: int | None = None,
    loop_name: str | None = None,
) -> dict[str, Any]:
    """Run each touched component's tests and its dependents' (GH-89)."""
    plan = plan_tests(workspace_root)
    deadline = time.monotonic() + _inner_timeout(timeout_seconds)
    runs: list[dict[str, Any]] = []
    for test in plan.runs:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            runs.append(
                {
                    "components": list(test.components),
                    "command": test.command,
                    "cwd": test.cwd,
                    "status": "not run",
                    "line": f"{_shown(test.command)} not run: the time budget was used up",
                }
            )
            continue
        runs.append(_run_one(workspace_root, test, remaining))

    lines: list[str] = []
    failures: list[str] = []
    notes: list[str] = []
    for record in runs:
        notes.extend(_known_notes(record.get("known") or [], record.get("unseen") or []))
    for record in runs:
        mark = "✓" if record["status"] in _PASSING else "✗"
        label = ", ".join(record["components"])
        lines.append(f"{mark} {label} — {record['line']}")
        if record["status"] == "no tests":
            fixes = "; ".join(_set_test(cid) for cid in record["components"])
            failures.append(f"{label} — {record['line']}: {fixes}")
        elif record["status"] not in _PASSING:
            detail = f"{label} — {record['line']}"
            output = record.get("output")
            failures.append(f"{detail}:\n{output}" if output else detail)
    for component_id in plan.unconfigured:
        note = f"not configured: {_set_test(component_id)}"
        lines.append(f"✗ {component_id} — {note}")
        failures.append(f"{component_id} — {note}")

    findings: list[str] = []
    for record in runs:
        if record["status"] == "failed":
            findings.append(f"{', '.join(record['components'])} — {record['line']}")
            findings.extend(record.get("failing") or [])
    # A missing toolchain, an unconfigured component or a timeout isn't a
    # code task, so rework leaves the whole check alone (GH-115).
    reworkable = not plan.unconfigured and all(
        record["status"] in {*_PASSING, "failed"} for record in runs
    )

    failed = sum(1 for record in runs if record["status"] not in _PASSING) + len(plan.unconfigured)
    total = len(runs) + len(plan.unconfigured)
    passed = failed == 0 and total > 0
    if passed:
        header = f"Tests passed — {total} run{'' if total == 1 else 's'}"
    elif total == 0:
        header = "Tests failed — nothing to run"
    else:
        header = f"Tests failed — {failed} of {total} run{'' if total == 1 else 's'} failed"
    if any(record["status"] == "timeout" for record in runs):
        lines.append(_where_to_set_timeout(loop_name))
    if any(record.get("failing") for record in runs):
        lines.append(_KNOWN_FAILURES_HINT)
    for record in runs:
        if record["status"] == "failed" and record.get("listed") and not record.get("recognised"):
            lines.append(_NOTHING_RECOGNISED.format(label=", ".join(record["components"])))
        if record["status"] == "failed" and record.get("listed") and record.get("failing"):
            label = ", ".join(record["components"])
            lines.append(f"{label}: {_not_listed(record['failing'])}")
    check: dict[str, Any] = {"name": "tests_pass", "pass": passed, "message": "\n\n".join(failures)}
    if not passed:
        if reworkable and findings:
            check["findings"] = findings
        else:
            check["reworkable"] = False
        if not reworkable:
            # A missing toolchain, an unconfigured component or a timeout:
            # not a code failure (GH-173).
            check["error"] = True
    return {
        "pass": passed,
        "message": "\n".join([header, *lines, *notes]),
        "checks": [check],
        "runs": runs,
    }


def run(
    workspace_root: Path,
    timeout_seconds: int | None = None,
    loop_name: str | None = None,
) -> dict[str, Any]:
    if isinstance(timeout_seconds, bool):
        timeout_seconds = None
    if has_components(workspace_root):
        return run_components(workspace_root, timeout_seconds, loop_name)
    found = _repo_command(workspace_root)
    if found is None:
        return {
            "pass": False,
            "message": (
                "No recognized test command found "
                "(pyproject.toml, package.json test script, Makefile test target, or go.mod). "
                "Set `test_command` in `.dmx/config.md`."
            ),
            "checks": [{"name": "tests_pass", "pass": False, "reworkable": False, "error": True}],
        }

    cmd, cmd_str = found
    inner = _inner_timeout(timeout_seconds)
    try:
        proc = run_with_group_timeout(
            cmd,
            timeout=inner,
            cwd=str(workspace_root),
        )
    except FileNotFoundError:
        message = f"Test command `{cmd_str}` not found on PATH"
        if cmd[0] == "sh":
            message = f"`sh` not found on PATH, needed to run `{cmd_str}`"
            if sys.platform == "win32":
                message += " (`test_command` runs through `sh`: install Git for Windows)"
        return {
            "pass": False,
            "message": message,
            "checks": [{"name": "tests_pass", "pass": False, "reworkable": False, "error": True}],
        }
    except subprocess.TimeoutExpired:
        return _timeout_result(cmd_str, inner, timeout_seconds, loop_name)

    if _nothing_collected(proc):
        return {
            "pass": False,
            "message": f"Tests failed — `{cmd_str}` collected no tests (exit 5)",
            "checks": [{"name": "tests_pass", "pass": False, "reworkable": False, "error": True}],
        }
    known = tuple(read_config_list(workspace_root, KNOWN_FAILURES_KEY) or ())
    status, failing, seen, unseen = _judge(proc, known)
    passed = status in _PASSING
    only = ", known failures only" if status == "known failures" else ""
    tail = "\n".join((proc.stdout + proc.stderr).strip().splitlines()[-20:])
    notes = _known_notes(seen, unseen if passed else [])
    if not passed and known and not failing and not seen:
        notes.append(_NOTHING_RECOGNISED.format(label=f"`{cmd_str}`"))
    if not passed and known and failing:
        notes.append(_not_listed(failing))

    result: dict[str, Any] = {
        "pass": passed,
        "message": "\n".join(
            [
                f"{'Tests passed' if passed else 'Tests failed'} — ran `{cmd_str}` "
                f"(exit {proc.returncode}{only})",
                *notes,
            ]
        ),
        "checks": [{"name": "tests_pass", "pass": passed, "message": tail}],
    }
    if not passed:
        result["checks"][0]["findings"] = [f"`{cmd_str}` (exit {proc.returncode})", *failing]
    return result


if __name__ == "__main__":
    contract = json.loads(sys.stdin.read() or "{}")
    loop_context = contract.get("loop_context") or {}
    workspace_root = loop_context.get("workspace_root") or "."
    timeout_seconds = loop_context.get("timeout_seconds")
    if isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, int):
        timeout_seconds = None
    loop_name = loop_context.get("loop_name")
    if not isinstance(loop_name, str) or not loop_name:
        loop_name = None
    result = run(Path(workspace_root), timeout_seconds=timeout_seconds, loop_name=loop_name)
    print(json.dumps(result))
    sys.exit(0 if result["pass"] else 1)
