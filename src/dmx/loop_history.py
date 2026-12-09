"""What happened during a loop run, recorded as it happens (GH-173).

Three parts:

- **The timeline.** :func:`record_transition` appends an entry to a run's
  ``timeline`` when its status, or the reason for it, changes. The reason
  is set where the code makes the decision: a ``human_gate`` approval, a
  failed check, rework waiting for review, and so on.
- **Agent activity.** :func:`note_activity` keeps the time of the last dmx
  call for each run in the user cache (``$XDG_CACHE_HOME/dmx/activity/``),
  outside the repo, so it is never committed. Each transition copies the
  run's running totals into the run file as ``derived``: seconds of calls
  less than :data:`ACTIVE_GAP_SECONDS` apart, and the length of every longer
  gap. Gaps carry no timestamps.
- **Ticket identity.** :func:`ensure_ticket_file` gives each job folder a
  ``ticket.json`` with a ``ticket_uuid`` that survives the pending-to-real
  job rename and reused branch names.

State writes for one job are serialised with :func:`job_lock`, so the
validator worker thread and a request handler can't overwrite each other's
changes.

This module must not import :mod:`dmx.loop_state`, which imports it.
"""

from __future__ import annotations

import contextlib
import functools
import importlib.metadata
import json
import os
import subprocess
import tempfile
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from dmx.source_cache import cache_home

__all__ = [
    "ACTIVE_GAP_SECONDS",
    "BUNDLED_SEGMENTS",
    "DEFAULT_READY_SKILL",
    "REASON_APPROVAL",
    "REASON_ERROR",
    "REASON_FAILED_CHECK",
    "REASON_REWORK_REVIEW",
    "REASON_REWORK_STOPPED",
    "REASON_VALIDATOR_ERROR",
    "TICKET_FILE",
    "activity_summary",
    "ensure_ticket_file",
    "head_sha",
    "job_lock",
    "loop_component",
    "note_activity",
    "record_transition",
    "resolve_segment",
]

# Calls closer together than this count as the agent working. A longer gap
# is kept as a gap; the report decides whether it was quiet or stalled.
ACTIVE_GAP_SECONDS = 600

REASON_APPROVAL = "approval"
REASON_FAILED_CHECK = "failed_check"
REASON_VALIDATOR_ERROR = "validator_error"
REASON_REWORK_REVIEW = "rework_review"
REASON_REWORK_STOPPED = "rework_stopped"
REASON_ERROR = "error"

# The segment each bundled loop belongs to. A team's copy of a bundled loop
# without ``segment:`` keeps the bundled one, so an older override of
# ``spec`` still counts as ``define``.
BUNDLED_SEGMENTS = {
    "spec": "define",
    "plan": "define",
    "dev": "build",
    "validate": "build",
    "release": "ready",
}
DEFAULT_SEGMENT = "build"
DEFAULT_READY_SKILL = "create-pr"

TICKET_FILE = "ticket.json"

_EVENT_STARTED = "run.started"
_EVENT_STATUS = "run.status"
_EVENT_CLOSED = "run.closed"
_EVENT_REOPENED = "run.reopened"
_TERMINAL = frozenset({"complete", "failed"})
# Time between calls counts towards the agent only while a run is doing work.
_WORKING_STATUSES = frozenset({"running", "validating", "pending", "iterating"})
_GIT_TIMEOUT_SECONDS = 10


# ---------------------------------------------------------------------------
# Locking
# ---------------------------------------------------------------------------

_LOCKS_GUARD = threading.Lock()
_JOB_LOCKS: dict[tuple[str, str], threading.RLock] = {}


def _lock_for(workspace_root: Path, job_id: str) -> threading.RLock:
    key = (str(workspace_root.resolve()), job_id)
    with _LOCKS_GUARD:
        lock = _JOB_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _JOB_LOCKS[key] = lock
        return lock


@contextlib.contextmanager
def job_lock(workspace_root: Path, job_id: str) -> Any:
    """Hold the in-process lock for one job's state files.

    Reentrant, so a state write inside a rename does not deadlock. It does
    not coordinate separate processes.
    """
    lock = _lock_for(workspace_root, job_id)
    with lock:
        yield


# ---------------------------------------------------------------------------
# Timeline
# ---------------------------------------------------------------------------


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


@functools.cache
def _dmx_version() -> str | None:
    try:
        return importlib.metadata.version("deepmodel-dmx")
    except importlib.metadata.PackageNotFoundError:
        return None


def record_transition(
    state: dict[str, Any],
    *,
    reason: str | None = None,
    event: str | None = None,
    fields: dict[str, Any] | None = None,
    dmx_version: str | None = None,
) -> bool:
    """Append a timeline entry to *state* when something worth recording changed.

    Without *event*, an entry is added only when the (status, reason) pair
    differs from the last entry. A terminal status with an outcome closes
    the run; a later change reopens it. *event* forces an entry, such as
    ``ready`` for a PR snapshot or ``run.closed`` for a close that only
    sets the outcome.

    Also copies the run's activity totals into ``derived``. Returns whether
    an entry was added.
    """
    raw = state.get("timeline")
    timeline: list[dict[str, Any]] = raw if isinstance(raw, list) else []
    status = state.get("status")
    last = timeline[-1] if timeline else None
    if event is None:
        if last is not None and (last.get("status"), last.get("reason")) == (status, reason):
            return False
        if last is None:
            event = _EVENT_STARTED
        elif status in _TERMINAL and state.get("outcome"):
            event = _EVENT_CLOSED
        elif _was_closed(timeline) and status not in _TERMINAL:
            event = _EVENT_REOPENED
        else:
            event = _EVENT_STATUS
    entry: dict[str, Any] = {
        "id": str(uuid4()),
        "at": _now_iso(),
        "event": event,
        "status": status,
    }
    if reason:
        entry["reason"] = reason
    if event == _EVENT_CLOSED and state.get("outcome"):
        entry["outcome"] = state["outcome"]
    version = dmx_version or _dmx_version()
    if version:
        entry["dmx_version"] = version
    client = state.get("client")
    if isinstance(client, str) and client:
        entry["client"] = client
    if fields:
        entry.update(fields)
    timeline.append(entry)
    state["timeline"] = timeline
    task_id = state.get("task_id")
    if isinstance(task_id, str) and task_id:
        derived = activity_summary(task_id)
        if derived is not None:
            state["derived"] = derived
    return True


def _was_closed(timeline: list[dict[str, Any]]) -> bool:
    """True when the latest status entry closed the run."""
    for entry in reversed(timeline):
        if entry.get("event") in {_EVENT_STARTED, _EVENT_STATUS, _EVENT_REOPENED}:
            return False
        if entry.get("event") == _EVENT_CLOSED:
            return True
    return False


# ---------------------------------------------------------------------------
# Activity (kept outside the repo)
# ---------------------------------------------------------------------------

_ACTIVITY_GUARD = threading.Lock()


def _activity_path(task_id: str) -> Path:
    return cache_home() / "activity" / f"{task_id}.json"


def _read_activity(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_activity(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle)
        Path(tmp).replace(path)
    except OSError:
        with contextlib.suppress(OSError):
            Path(tmp).unlink()
        raise


def note_activity(task_id: str, status: object, *, now: float | None = None) -> None:
    """Record a dmx call for the run *task_id*, whose status was *status* before it.

    The time since the previous call counts only when the run was working
    in between (``running`` or ``validating``): a call that ends a pause is
    not agent time, and the timeline already measures the pause. A run's
    first call only starts the clock, so a chained run's time before the
    agent picked it up isn't counted. Failures are ignored: activity must
    never break a loop.
    """
    if not task_id:
        return
    moment = time.time() if now is None else now
    path = _activity_path(task_id)
    with _ACTIVITY_GUARD, contextlib.suppress(OSError):
        data = _read_activity(path)
        last = data.get("last_call_at")
        working = float(data.get("working_s") or 0.0)
        gaps = [float(gap) for gap in data.get("gaps_min") or [] if isinstance(gap, int | float)]
        if isinstance(last, int | float) and status in _WORKING_STATUSES:
            elapsed = max(0.0, moment - float(last))
            if elapsed < ACTIVE_GAP_SECONDS:
                working += elapsed
            else:
                gaps.append(round(elapsed / 60, 1))
        _write_activity(
            path,
            {"last_call_at": moment, "working_s": round(working, 3), "gaps_min": gaps},
        )


def activity_summary(task_id: str) -> dict[str, Any] | None:
    """The run's totals for the committed ``derived`` field, or ``None`` if unknown."""
    data = _read_activity(_activity_path(task_id))
    if not data:
        return None
    gaps = [gap for gap in data.get("gaps_min") or [] if isinstance(gap, int | float)]
    return {
        "agent_working_s": round(float(data.get("working_s") or 0.0)),
        "gaps_min": gaps,
    }


# ---------------------------------------------------------------------------
# Run settings and identity
# ---------------------------------------------------------------------------


def resolve_segment(loop_name: str, configured: str | None) -> str:
    """The segment a run of *loop_name* belongs to.

    A component loop such as ``ledger/spec`` takes the bundled ``spec``
    loop's segment unless it sets its own (GH-191).
    """
    if configured:
        return configured
    name = loop_name.rsplit("/", 1)[-1]
    return BUNDLED_SEGMENTS.get(name, DEFAULT_SEGMENT)


def loop_component(loop_name: str) -> str | None:
    """The component a component loop (``<id>/<name>``) belongs to, else ``None``."""
    component, sep, _name = loop_name.partition("/")
    return component if sep and component else None


def ensure_ticket_file(job_dir: Path) -> str | None:
    """Give *job_dir* a ``ticket.json`` with a ``ticket_uuid`` if it has none.

    Returns the ticket's id, or ``None`` if the file can't be read or written.
    """
    path = job_dir / TICKET_FILE
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        ticket = data.get("ticket_uuid") if isinstance(data, dict) else None
        return ticket if isinstance(ticket, str) else None
    ticket = str(uuid4())
    try:
        job_dir.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"ticket_uuid": ticket}, indent=2) + "\n", encoding="utf-8")
    except OSError:
        return None
    return ticket


def head_sha(workspace_root: Path) -> str | None:
    """``git rev-parse HEAD`` in *workspace_root*, or ``None``."""
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=workspace_root,
            capture_output=True,
            text=True,
            timeout=_GIT_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    sha = proc.stdout.strip()
    return sha if proc.returncode == 0 and sha else None
