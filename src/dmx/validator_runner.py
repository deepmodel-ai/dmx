"""Validator subprocess runner and policy engine.

Resolution
----------
Validators are plain Python scripts at ``validators/{name}.py``. The app
repo takes precedence; the bundled ``src/dmx/validators/`` directory is the
fallback. Resolution is always deterministic — no registry, no guessing.

Invocation
----------
Each validator is invoked as a subprocess::

    python validators/{name}.py

The input contract is written to stdin as JSON::

    {
        "skill_outputs": {...},   # keyed by skill name
        "goal_state": "...",
        "loop_context": {
            "job_id": "...", "task_id": "...", "loop_name": "...",
            "branch": "...", "ticket_ref": "...", "workspace_root": "...",
            "timeout_seconds": 630
        }
    }

The validator prints its result to stdout as JSON and exits 0 (pass) or 1
(fail)::

    {"pass": bool, "message": str, "checks": [{"name": str, "pass": bool}]}

A failed check may also carry ``"findings": [str, ...]`` (one line each) and
``"reworkable": false``. A loop with ``on_failure.rework`` turns each failed
required check into a task from its message and findings, unless one is
marked not reworkable (GH-115).

A check that failed for a reason other than the code (a timeout, a missing
tool or command, a crash, a stale input) may also carry ``"error": true``.
When every failed required check has it, the run's pause is recorded as a
validator error rather than a failed check (GH-173). The runner sets it on
its own synthetic result when a validator can't be run.

The orchestrator does not care what happens inside — deterministic tool
calls, LLM calls, or both. Non-determinism lives inside the validator.

Policy engine
-------------
Required vs optional is a loop config concern, not a validator concern.
``evaluate_validator_results`` maps each declared check (from the loop
config) to its reported pass/fail and applies ``failure_handling`` /
``on_optional_failure`` to decide the next state.
"""

from __future__ import annotations

import importlib.resources as pkg
import json
import logging
import subprocess
import sys
from pathlib import Path
from typing import Any

from dmx.group_timeout import run_with_group_timeout
from dmx.loop_schema import FailureHandling, LoopConfig, OnOptionalFailure, ValidatorConfig
from dmx.loop_state import LoopOutcome, LoopStatus
from dmx.shared_sources import SharedSourceError, read_shared_sources, source_root

__all__ = [
    "ValidatorRunError",
    "resolve_validator_path",
    "run_validator",
    "run_validators",
    "evaluate_validator_results",
]

logger = logging.getLogger(__name__)

# At least the bundled run_tests inner limit (600s) plus its 30s margin.
# A loop file that omits timeout_seconds must not give the suite less time
# than the old 120s runner cap.
VALIDATOR_TIMEOUT_SECONDS = 630


class ValidatorRunError(Exception):
    """Raised when a validator cannot be resolved or run correctly."""


def _bundled_validators_dir() -> Path:
    return Path(str(pkg.files("dmx") / "validators"))


def resolve_validator_path(
    name: str, workspace_root: Path, *, component: str | None = None
) -> Path:
    """Resolve a validator name to a script path.

    For a validator a component adds (GH-90), the component's own
    ``validators/`` comes first. Then app repo ``validators/{name}.py``,
    then declared ``shared_sources`` in order, then the bundled fallback
    shipped with dmx.

    Raises:
        ValidatorRunError: If the validator is not found in any location.
    """
    checked: list[Path] = []
    if component is not None:
        # Imported here: component_config imports the loop schema and tools.
        from dmx.component_config import component_dirs  # noqa: PLC0415

        for folder in component_dirs(workspace_root, component, "validators"):
            path = folder / f"{name}.py"
            checked.append(path)
            if path.exists():
                return path

    app_path = workspace_root / "validators" / f"{name}.py"
    if app_path.exists():
        return app_path

    checked.append(app_path)
    try:
        shared_sources = read_shared_sources(workspace_root)
    except SharedSourceError as exc:
        raise ValidatorRunError(f"Error reading .dmx/shared-sources.yaml: {exc}") from exc
    for source in shared_sources:
        try:
            source_path = source_root(workspace_root, source) / "validators" / f"{name}.py"
        except SharedSourceError as exc:
            raise ValidatorRunError(str(exc)) from exc
        checked.append(source_path)
        if source_path.exists():
            return source_path

    bundled_path = _bundled_validators_dir() / f"{name}.py"
    checked.append(bundled_path)
    if bundled_path.exists():
        return bundled_path

    locations = " or ".join(str(p) for p in checked)
    raise ValidatorRunError(f"Validator '{name}' not found at {locations}")


def _effective_timeout(timeout_seconds: int | None) -> int:
    """The runner limit: the loop's ``timeout_seconds``, or the default."""
    if timeout_seconds is None:
        return VALIDATOR_TIMEOUT_SECONDS
    return timeout_seconds


def _where_to_set_timeout(loop_name: object) -> str:
    """Where to edit ``timeout_seconds``, without assuming which file won."""
    if isinstance(loop_name, str) and loop_name:
        path = f".dmx/loops/{loop_name}.yaml"
        return (
            "Set `timeout_seconds` on this validator in the loop's YAML: "
            f"your `{path}` if you have one, otherwise the shared source that "
            "provides the loop. If you use the bundled loop, copy it to "
            f"`{path}` first; that file replaces it."
        )
    return (
        "Set `timeout_seconds` on this validator in the loop YAML: "
        "your `.dmx/loops/` copy if you have one, otherwise the shared source "
        "that provides the loop. If you use the bundled loop, copy it into "
        "`.dmx/loops/` first; that file replaces it."
    )


def _timeout_message(name: str, limit: int, loop_name: object) -> str:
    return f"`{name}` exceeded `timeout_seconds` ({limit}). {_where_to_set_timeout(loop_name)}"


def run_validator(
    name: str,
    workspace_root: Path,
    skill_outputs: dict[str, str],
    goal_state: str,
    loop_context: dict[str, Any],
    timeout_seconds: int | None = None,
    *,
    component: str | None = None,
) -> dict[str, Any]:
    """Resolve and run a single validator via subprocess.

    ``timeout_seconds`` is the limit from the loop YAML. When it is omitted
    the runner uses :data:`VALIDATOR_TIMEOUT_SECONDS`. The effective limit
    is also written to ``loop_context.timeout_seconds`` so a validator that
    starts its own subprocess can finish first and report its own timeout.

    Returns:
        The validator's parsed output: ``{"pass", "message", "checks"}``,
        with ``tool`` added to identify which validator produced it.

    Raises:
        ValidatorRunError: If resolution, execution, or parsing fails.
    """
    path = resolve_validator_path(name, workspace_root, component=component)
    limit = _effective_timeout(timeout_seconds)

    contract = {
        "skill_outputs": skill_outputs,
        "goal_state": goal_state,
        "loop_context": {
            **loop_context,
            "workspace_root": str(workspace_root),
            "timeout_seconds": limit,
        },
    }

    try:
        proc = run_with_group_timeout(
            [sys.executable, str(path)],
            timeout=limit,
            input=json.dumps(contract),
            cwd=str(workspace_root),
        )
    except subprocess.TimeoutExpired as exc:
        raise ValidatorRunError(
            _timeout_message(name, limit, loop_context.get("loop_name"))
        ) from exc

    if proc.returncode not in (0, 1):
        raise ValidatorRunError(
            f"Validator '{name}' exited with unexpected code {proc.returncode}: "
            f"{proc.stderr.strip()}"
        )

    try:
        result = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise ValidatorRunError(
            f"Validator '{name}' did not return valid JSON on stdout: {proc.stdout[:500]!r}"
        ) from exc

    if not isinstance(result, dict) or "pass" not in result or "checks" not in result:
        raise ValidatorRunError(
            f"Validator '{name}' output missing required 'pass'/'checks' fields: {result!r}"
        )

    result.setdefault("message", "")
    result["tool"] = name
    return result


def _owned_result(validator_cfg: ValidatorConfig, result: dict[str, Any]) -> dict[str, Any]:
    """Name a component validator's result and checks after the component (GH-90)."""
    owner = validator_cfg.owner
    checks = [
        {**check, "name": f"{owner}/{check['name']}"}
        for check in result.get("checks") or []
        if isinstance(check, dict) and isinstance(check.get("name"), str)
    ]
    if validator_cfg.require_reported and not checks:
        checks = [
            {
                "name": validator_cfg.tool,
                "pass": bool(result.get("pass")),
                "message": result.get("message", ""),
            }
        ]
    return {**result, "tool": validator_cfg.tool, "checks": checks}


def run_validators(
    config: LoopConfig,
    workspace_root: Path,
    skill_outputs: dict[str, str],
    loop_context: dict[str, Any],
) -> list[dict[str, Any]]:
    """Run every validator declared in *config* and return raw results.

    A validator that raises :class:`ValidatorRunError` produces a synthetic
    failing result for each of its declared checks rather than aborting the
    whole run — the policy engine needs a result per declared check to make
    a proceed/pause/fail decision.
    """
    results: list[dict[str, Any]] = []
    for validator_cfg in config.validators:
        owner = validator_cfg.owner
        name = validator_cfg.tool.split("/", 1)[1] if owner else validator_cfg.tool
        try:
            result = run_validator(
                name,
                workspace_root,
                skill_outputs,
                config.goal_state,
                loop_context,
                timeout_seconds=validator_cfg.timeout_seconds,
                component=owner,
            )
            if owner:
                result = _owned_result(validator_cfg, result)
        except ValidatorRunError as exc:
            logger.warning("validator '%s' failed to run: %s", validator_cfg.tool, exc)
            result = {
                "tool": validator_cfg.tool,
                "pass": False,
                "message": f"Validator error: {exc}",
                "error": True,
                "checks": [
                    {"name": check.name, "pass": False, "error": True}
                    for check in validator_cfg.checks
                ]
                or (
                    [
                        {
                            "name": validator_cfg.tool,
                            "pass": False,
                            "message": f"Validator error: {exc}",
                            "error": True,
                        }
                    ]
                    if validator_cfg.require_reported
                    else []
                ),
            }
        results.append(result)
    return results


def evaluate_validator_results(
    config: LoopConfig,
    validator_results: list[dict[str, Any]],
) -> dict[str, str]:
    """Apply loop config policy to validator results.

    Required/optional is a loop config concern — the same validator check
    can be required in one loop and optional in another. This function maps
    each check *declared in the config* to its reported pass/fail and
    applies ``failure_handling`` (required checks) or ``on_optional_failure``
    (optional checks) to decide what happens next.

    Returns:
        ``{"outcome": ..., "next_status": ..., "message": ...}`` where
        outcome is a :class:`LoopOutcome` value and next_status is a
        :class:`LoopStatus` value.
    """
    declared_required: dict[str, bool] = {}
    for validator_cfg in config.validators:
        for check in validator_cfg.checks:
            declared_required[check.name] = check.required

    reported: dict[str, bool] = {}
    for result in validator_results:
        for check in result.get("checks", []):
            reported[check["name"]] = bool(check.get("pass"))

    failed_required = sorted(
        name
        for name, required in declared_required.items()
        if required and not reported.get(name, False)
    )
    failed_optional = sorted(
        name
        for name, required in declared_required.items()
        if not required and not reported.get(name, False)
    )

    if failed_required:
        checks_desc = ", ".join(failed_required)
        if config.failure_handling == FailureHandling.fail:
            return {
                "outcome": LoopOutcome.failure.value,
                "next_status": LoopStatus.failed.value,
                "message": f"Required checks failed: {checks_desc}",
            }
        return {
            "outcome": LoopOutcome.failure.value,
            "next_status": LoopStatus.paused.value,
            "message": (
                f"Required checks failed: {checks_desc}. "
                "Review and address, then call loop_continue to re-run validators."
            ),
        }

    if failed_optional:
        checks_desc = ", ".join(failed_optional)
        if config.on_optional_failure == OnOptionalFailure.warn:
            return {
                "outcome": LoopOutcome.warning.value,
                "next_status": LoopStatus.complete.value,
                "message": f"All required checks passed. Optional checks failed: {checks_desc}",
            }
        return {
            "outcome": LoopOutcome.success.value,
            "next_status": LoopStatus.complete.value,
            "message": f"All required checks passed (optional failures ignored: {checks_desc})",
        }

    return {
        "outcome": LoopOutcome.success.value,
        "next_status": LoopStatus.complete.value,
        "message": "All checks passed.",
    }
