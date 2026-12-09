"""Where a dmx ticket's time went, and what its checks said (GH-176).

For each ticket, the window runs from its first ``build`` run to its ready
moment: the latest ``ready`` entry, or, without one, the last change to its
last run (flagged). Inside the window every moment is one of:

- **running:** a run is ``running`` or ``validating``. Split into agent
  working, agent quiet and stalled using the run's ``derived`` gaps;
- **waiting on a person**, by the pause's reason;
- **between loops:** no run open.

Overlaps resolve as running over waiting, and a ``reworking`` parent defers
to its rework run. A wait longer than the park threshold is parked instead.

Thresholds are arguments, so changing one reinterprets all history.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from dmx.loop_history import loop_component
from dmx.report.loops import RunRecord, TicketRecord, parse_time

if TYPE_CHECKING:
    from collections.abc import Iterable

__all__ = [
    "DEFAULT_PARK_HOURS",
    "DEFAULT_STALL_MINUTES",
    "UNPLANNED_REASONS",
    "TicketTimes",
    "measure_ticket",
]

DEFAULT_STALL_MINUTES = 120
DEFAULT_PARK_HOURS = 24
UNPLANNED_REASONS = ("failed_check", "rework_stopped", "validator_error")
BETWEEN_LOOPS = "between_loops"
_RUNNING = frozenset({"running", "validating", "pending", "iterating"})
_TERMINAL = frozenset({"complete", "failed"})
_PRECEDENCE = (
    "rework_review",
    "rework_stopped",
    "failed_check",
    "validator_error",
    "approval",
    "error",
    "other",
)


@dataclass
class TicketTimes:
    """One ticket's measures. Hours unless named otherwise."""

    key: str
    job_id: str
    folder: str
    legacy: bool
    started: datetime | None = None
    build_start: datetime | None = None
    ready: datetime | None = None
    ready_from_snapshot: bool = False
    ready_sha: str | None = None
    in_flight: bool = False
    has_timeline: bool = False
    has_activity: bool = False
    build_to_ready: float | None = None
    define: float | None = None
    working: float = 0.0
    quiet: float = 0.0
    stalled: float = 0.0
    waiting: dict[str, float] = field(default_factory=dict)
    parked: dict[str, float] = field(default_factory=dict)
    approval_waits: list[float] = field(default_factory=list)
    validating: list[float] = field(default_factory=list)
    unplanned_stops: int = 0
    approvals: int = 0
    rework_rounds: int = 0
    first_pass: list[tuple[str, bool]] = field(default_factory=list)
    # Checks first evaluated in define or ready runs, such as spec_exists or pr_exists.
    setup_checks: set[str] = field(default_factory=set)
    # The spec's components, component loops' components, and once matched to
    # its PR, the components that PR touched (GH-191).
    components: list[str] = field(default_factory=list)
    conformance: str | None = None
    scope_creep: int = 0
    regressions: int = 0

    @property
    def delivered(self) -> bool:
        """Ready and not in flight. A ticket with a timeline also needs its build start."""
        if self.ready is None or self.in_flight:
            return False
        return self.build_to_ready is not None or not self.has_timeline


def _hours(delta: timedelta) -> float:
    return max(0.0, delta.total_seconds() / 3600)


def _intervals(run: RunRecord, until: datetime) -> list[tuple[datetime, datetime, str, str | None]]:
    """``(start, end, status, reason)`` for each stretch of the run's timeline."""
    timeline = run.timeline
    out = []
    for index, entry in enumerate(timeline):
        start = parse_time(entry.get("at"))
        status = str(entry.get("status") or "")
        if start is None or status in _TERMINAL:
            continue
        nxt = timeline[index + 1] if index + 1 < len(timeline) else None
        end = parse_time(nxt.get("at")) if nxt else until
        if end is None or end <= start:
            continue
        reason = entry.get("reason")
        out.append((start, end, status, reason if isinstance(reason, str) else None))
    return out


def _category(status: str, reason: str | None) -> str | None:
    if status in _RUNNING:
        return "running"
    if status == "paused":
        return reason if reason in _PRECEDENCE else "other"
    return None  # reworking and anything else: the rework run covers it


def _sweep(
    pieces: list[tuple[datetime, datetime, str]], start: datetime, end: datetime
) -> list[tuple[datetime, datetime, str]]:
    """Merged ``(start, end, category)`` covering [start, end], gaps as between loops."""
    edges = sorted({start, end} | {t for a, b, _ in pieces for t in (a, b) if start < t < end})
    order = ("running", *_PRECEDENCE)
    merged: list[tuple[datetime, datetime, str]] = []
    for left, right in zip(edges, edges[1:], strict=False):
        covering = [c for a, b, c in pieces if a <= left and b >= right]
        category = min(covering, key=order.index) if covering else BETWEEN_LOOPS
        if merged and merged[-1][2] == category and merged[-1][1] == left:
            merged[-1] = (merged[-1][0], right, category)
        else:
            merged.append((left, right, category))
    return merged


def _ready(ticket: TicketRecord) -> tuple[datetime | None, str | None, bool]:
    """The latest ready entry's time and SHA, else the last change. Plus whether from a snapshot."""
    latest: tuple[datetime, str | None] | None = None
    for run in ticket.runs:
        for entry in run.timeline:
            if entry.get("event") != "ready":
                continue
            at = parse_time(entry.get("at"))
            sha = entry.get("sha")
            if at is not None and (latest is None or at > latest[0]):
                latest = (at, sha if isinstance(sha, str) else None)
    if latest is not None:
        return latest[0], latest[1], True
    changes = [run.last_change for run in ticket.runs if run.last_change is not None]
    return (max(changes) if changes else None), None, False


def _first_results(run: RunRecord) -> list[dict[str, Any]]:
    """The run's first validator results, or its final ones when they must be the first."""
    first = run.data.get("first_validator_results")
    if isinstance(first, list):
        return [r for r in first if isinstance(r, dict)]
    if not run.timeline:
        # Without a timeline there's no telling whether the final results
        # were also the first.
        return []
    reasons = {entry.get("reason") for entry in run.timeline}
    rework = run.data.get("rework")
    if reasons & set(UNPLANNED_REASONS) or (isinstance(rework, dict) and rework.get("history")):
        return []
    final = run.data.get("validator_results")
    return [r for r in final if isinstance(r, dict)] if isinstance(final, list) else []


def _conformance(report: dict[str, Any] | None) -> tuple[str | None, int, int]:
    if report is None:
        return None, 0, 0
    items = [i for i in report.get("scope_items") or [] if isinstance(i, dict)]
    verdicts = Counter(str(i.get("verdict")) for i in items)
    creep = len(report.get("scope_creep") or [])
    regressions = len(report.get("regressions") or [])
    if verdicts["missing"]:
        label = "missing"
    elif verdicts["partial"]:
        label = "partial"
    elif creep or regressions:
        label = "creep or regressions"
    else:
        label = "as specified"
    return label, creep, regressions


def measure_ticket(
    ticket: TicketRecord,
    until: datetime,
    *,
    stall_minutes: float = DEFAULT_STALL_MINUTES,
    park_hours: float = DEFAULT_PARK_HOURS,
) -> TicketTimes:
    """Measure one ticket. *until* closes stretches that are still open."""
    times = TicketTimes(
        key=ticket.key, job_id=ticket.job_id, folder=ticket.folder, legacy=ticket.legacy
    )
    runs = ticket.runs
    from_loops = {c for run in runs if (c := loop_component(run.loop_name))}
    times.components = sorted(set(ticket.spec_components) | from_loops)
    times.has_timeline = any(run.timeline for run in runs)
    starts = [run.started for run in runs if run.started is not None]
    times.started = min(starts) if starts else None
    build_starts = [
        run.started for run in runs if run.segment != "define" and run.started is not None
    ]
    times.build_start = min(build_starts) if build_starts else None
    ready, sha, from_snapshot = _ready(ticket)
    times.ready_from_snapshot = from_snapshot
    times.ready_sha = sha
    open_runs = [r for r in runs if r.status not in _TERMINAL and not from_snapshot]
    times.in_flight = ready is None or bool(open_runs)
    times.ready = ready

    for run in runs:
        for entry in run.timeline:
            if entry.get("status") != "paused":
                continue
            if entry.get("reason") in UNPLANNED_REASONS:
                times.unplanned_stops += 1
            elif entry.get("reason") == "approval":
                times.approvals += 1
        for start, end, status, _reason in _intervals(run, until):
            if status == "validating":
                times.validating.append(_hours(end - start))
        rework = run.data.get("rework")
        if isinstance(rework, dict):
            times.rework_rounds = max(times.rework_rounds, len(rework.get("history") or []))
        for result in _first_results(run):
            for check in result.get("checks") or []:
                if isinstance(check, dict) and isinstance(check.get("name"), str):
                    if check.get("error") is True:
                        continue
                    times.first_pass.append((check["name"], bool(check.get("pass"))))
                    if run.segment != "build":
                        times.setup_checks.add(check["name"])
    times.conformance, times.scope_creep, times.regressions = _conformance(ticket.validation_report)

    # Without a timeline the ready moment is only the run file's last change,
    # which a later rewrite such as a layout migration can move, so these
    # tickets get no time measures.
    if not times.has_timeline:
        return times
    if times.build_start is None or ready is None or ready <= times.build_start:
        return times
    times.build_to_ready = _hours(ready - times.build_start)
    if times.started is not None and times.started < times.build_start:
        times.define = _hours(times.build_start - times.started)

    pieces = [
        (max(a, times.build_start), min(b, ready), c)
        for run in runs
        if run.segment != "define"
        for a, b, status, reason in _intervals(run, until)
        if (c := _category(status, reason)) is not None
        and min(b, ready) > max(a, times.build_start)
    ]
    park = timedelta(hours=park_hours)
    running = 0.0
    for left, right, category in _sweep(pieces, times.build_start, ready):
        length = _hours(right - left)
        if category == "running":
            running += length
        elif right - left > park:
            times.parked[category] = times.parked.get(category, 0.0) + length
        else:
            times.waiting[category] = times.waiting.get(category, 0.0) + length
            if category == "approval":
                times.approval_waits.append(length)

    gaps = list(_gaps(r for r in runs if r.segment == "build"))
    times.has_activity = any(r.derived for r in runs if r.segment == "build")
    stall = stall_minutes / 60
    quiet = sum(min(g, stall) for g in gaps)
    stalled = sum(max(0.0, g - stall) for g in gaps)
    if quiet + stalled > running:
        scale = running / (quiet + stalled) if quiet + stalled else 0.0
        quiet, stalled = quiet * scale, stalled * scale
    times.quiet = quiet
    times.stalled = stalled
    times.working = running - quiet - stalled
    return times


def _gaps(runs: Iterable[RunRecord]) -> Iterable[float]:
    """Gap lengths, in hours, from the runs' ``derived`` figures."""
    for run in runs:
        derived = run.derived or {}
        for gap in derived.get("gaps_min") or []:
            if isinstance(gap, int | float):
                yield float(gap) / 60
