"""Inside dmx tickets: the report's section on dmx's own history (GH-176).

Built from each ticket's measures (:mod:`dmx.report.tickets`), and linked
to the PR that delivered it (:mod:`dmx.report.history`) for its size and
for the lines changed after it was marked ready.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from dmx.report.stats import (
    COARSE_BUCKETS,
    MIN_N_PER_BUCKET,
    SIZE_BUCKETS,
    Summary,
    coarse_bucket,
    summarize,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from datetime import datetime

    from dmx.report.history import Merge
    from dmx.report.tickets import TicketTimes

__all__ = ["CheckYield", "TicketSection", "build_ticket_section"]


@dataclass(frozen=True)
class CheckYield:
    name: str
    passed: int
    total: int

    @property
    def rate(self) -> float:
        return self.passed / self.total if self.total else 0.0


@dataclass
class TicketSection:
    stall_minutes: float
    park_hours: float
    tickets: list[TicketTimes] = field(default_factory=list)
    in_flight: int = 0
    open_tickets: list[TicketTimes] = field(default_factory=list)
    sizes: dict[str, str] = field(default_factory=dict)
    changes_after: dict[str, int] = field(default_factory=dict)
    delivered_by: dict[str, Merge] = field(default_factory=dict)

    @property
    def timed(self) -> list[TicketTimes]:
        """Delivered tickets with a timeline: the ones time categories come from."""
        return [t for t in self.tickets if t.has_timeline]

    def build_to_ready(self) -> Summary:
        return summarize([t.build_to_ready for t in self.tickets if t.build_to_ready is not None])

    def build_to_ready_by_size(self) -> tuple[list[tuple[str, Summary]], bool]:
        sized = [(self.sizes[t.key], t) for t in self.tickets if t.key in self.sizes]
        counts = Counter(size for size, _ in sized)
        coarse = any(0 < counts[b] < MIN_N_PER_BUCKET for b in SIZE_BUCKETS)
        buckets = COARSE_BUCKETS if coarse else SIZE_BUCKETS
        rows = []
        for bucket in buckets:
            values = [
                t.build_to_ready
                for size, t in sized
                if (coarse_bucket(size) if coarse else size) == bucket
                and t.build_to_ready is not None
            ]
            if values:
                rows.append((bucket, summarize(values)))
        return rows, coarse

    def totals(self) -> dict[str, float]:
        """Hours by category across timed tickets, waits by reason and parked by reason."""
        out: dict[str, float] = {}

        def add(key: str, hours: float) -> None:
            out[key] = out.get(key, 0.0) + hours

        for t in self.timed:
            add("agent working", t.working)
            add("agent quiet", t.quiet)
            add("stalled", t.stalled)
            for reason, hours in t.waiting.items():
                add(f"waiting: {reason}", hours)
            for reason, hours in t.parked.items():
                add(f"parked: {reason}", hours)
        return out

    def agent_share(self) -> float | None:
        timed = [t for t in self.timed if t.build_to_ready]
        total = sum(t.build_to_ready or 0.0 for t in timed)
        return sum(t.working for t in timed) / total if total else None

    def unplanned_per_ticket(self) -> float | None:
        return sum(t.unplanned_stops for t in self.timed) / len(self.timed) if self.timed else None

    def approval_wait(self) -> Summary:
        return summarize([w for t in self.timed for w in t.approval_waits])

    def validation_time(self) -> Summary:
        return summarize([v for t in self.tickets for v in t.validating])

    def first_pass(self) -> list[CheckYield]:
        passed: Counter[str] = Counter()
        total: Counter[str] = Counter()
        for t in self.tickets:
            for name, ok in t.first_pass:
                total[name] += 1
                passed[name] += ok
        return [CheckYield(name, passed[name], total[name]) for name in sorted(total)]

    def setup_checks(self) -> set[str]:
        """Checks evaluated in define or ready runs rather than build runs."""
        return {name for t in self.tickets for name in t.setup_checks}

    def rework(self) -> tuple[int, Summary]:
        reworked = [t.rework_rounds for t in self.tickets if t.rework_rounds]
        return len(reworked), summarize([float(r) for r in reworked])

    def conformance(self) -> Counter[str]:
        return Counter(t.conformance or "no report" for t in self.tickets)

    def changes_after_ready(self) -> Summary:
        return summarize([float(v) for v in self.changes_after.values()])

    def notes(self) -> list[str]:
        notes = []
        counts = {
            "from before dmx kept loop history, so they have no time measures": sum(
                not t.has_timeline for t in self.tickets
            ),
            "with no activity figures, so their running time all counts as working": sum(
                t.has_timeline and not t.has_activity for t in self.tickets
            ),
            "with no ready snapshot; their last run's end is used as the ready moment": sum(
                not t.ready_from_snapshot for t in self.tickets
            ),
            "keyed by job folder, from before tickets had an ID": sum(
                t.legacy for t in self.tickets
            ),
        }
        for text, count in counts.items():
            if count:
                notes.append(f"{count} ticket{'' if count == 1 else 's'} {text}.")
        if self.in_flight:
            notes.append(
                f"{self.in_flight} ticket{'' if self.in_flight == 1 else 's'} still in "
                "flight, not counted."
            )
        return notes


def _owner_name(repo: str | None) -> tuple[str, str] | None:
    if not repo or "/" not in repo:
        return None
    owner, name = repo.split("/", 1)
    return owner, name


def build_ticket_section(
    measured: list[TicketTimes],
    merges: list[Merge],
    since: datetime,
    until: datetime,
    *,
    repo: str | None,
    stall_minutes: float,
    park_hours: float,
    fetch_changes: Callable[[str, str, str, str], int | None] | None,
) -> TicketSection:
    """The section for tickets ready between *since* and *until*."""
    section = TicketSection(stall_minutes=stall_minutes, park_hours=park_hours)
    for t in measured:
        if t.in_flight:
            if t.started is not None and t.started <= until:
                section.in_flight += 1
                section.open_tickets.append(t)
            continue
        if t.delivered and t.ready is not None and since <= t.ready <= until:
            section.tickets.append(t)
    section.tickets.sort(key=lambda t: (t.ready, t.key))

    by_folder: dict[str, Merge] = {}
    for delivered in sorted(merges, key=lambda m: m.when):
        if delivered.excluded is not None:
            continue
        for folder in delivered.dmx_folders:
            by_folder.setdefault(folder, delivered)
    origin = _owner_name(repo)
    for t in section.tickets:
        merge = by_folder.get(t.folder)
        if merge is None:
            continue
        section.sizes[t.key] = merge.size
        section.delivered_by[t.key] = merge
        t.components = sorted(set(t.components) | set(merge.components))
        if fetch_changes and origin and t.ready_sha and merge.head_oid:
            changed = fetch_changes(origin[0], origin[1], t.ready_sha, merge.head_oid)
            if changed is not None:
                section.changes_after[t.key] = changed
    return section
