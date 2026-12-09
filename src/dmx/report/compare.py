"""The comparisons ``dmx report`` makes (GH-174).

- **dmx vs non-dmx, like for like:** review time for PRs in the same size
  bucket, counting only months in which both kinds of PR merged. Sparse
  size buckets are merged into wider ones first.
- **Monthly trend:** PRs merged, the share that used dmx, and review time.
- **Before and after adoption:** adoption starts with the repo's first PR
  that used dmx.
- **Adoption rate:** PRs that used dmx, out of every PR counted.

Everything is a population comparison, so the report says "consistent
with", never "caused by".
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from dmx.components import load_components
from dmx.report.history import (
    GitHubPull,
    History,
    Merge,
    MergedPull,
    fetch_changes_after,
    fetch_github_pulls,
    list_merged_pulls,
    read_history,
)
from dmx.report.inside import TicketSection, build_ticket_section
from dmx.report.loops import TicketRecord, read_loop_history
from dmx.report.stats import (
    COARSE_BUCKETS,
    MIN_N_PER_BUCKET,
    SIZE_BUCKETS,
    Summary,
    coarse_bucket,
    summarize,
)
from dmx.report.tickets import DEFAULT_PARK_HOURS, DEFAULT_STALL_MINUTES, measure_ticket

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

__all__ = ["DEFAULT_WINDOW_DAYS", "MonthRow", "Report", "SizeRow", "build_report"]

DEFAULT_WINDOW_DAYS = 180


@dataclass(frozen=True)
class MonthRow:
    month: str
    total: int
    dmx: int
    review_dmx: Summary
    review_other: Summary

    @property
    def share(self) -> float:
        return self.dmx / self.total if self.total else 0.0


@dataclass(frozen=True)
class SizeRow:
    bucket: str
    dmx: Summary
    other: Summary


@dataclass(frozen=True)
class Period:
    """Before or after adoption."""

    prs: int
    months: int
    review: Summary
    sizes: dict[str, int]
    reverted: int


@dataclass
class Report:
    repo: str | None
    branches: list[str]
    since: datetime
    until: datetime
    github: str | None
    merges: list[Merge]
    notes: list[str] = field(default_factory=list)
    months: list[MonthRow] = field(default_factory=list)
    by_size: list[SizeRow] = field(default_factory=list)
    coarse_sizes: bool = False
    compared_months: list[str] = field(default_factory=list)
    adoption_at: datetime | None = None
    before: Period | None = None
    after: Period | None = None
    inside: TicketSection | None = None
    loop_history: list[TicketRecord] = field(default_factory=list)
    # The components the report is limited to, or empty for the whole repo (GH-191).
    components: list[str] = field(default_factory=list)

    @property
    def prs(self) -> list[Merge]:
        """The merges counted as PRs: everything not excluded."""
        return [m for m in self.merges if m.excluded is None]

    @property
    def has_review_times(self) -> bool:
        return any(m.review_hours is not None for m in self.prs)

    @property
    def adoption_rate(self) -> float:
        prs = self.prs
        return sum(m.uses_dmx for m in prs) / len(prs) if prs else 0.0

    @property
    def excluded(self) -> Counter[str]:
        return Counter(m.excluded for m in self.merges if m.excluded)

    @property
    def reverted(self) -> list[Merge]:
        return [m for m in self.prs if m.reverted]


def _month(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m")


def _review(prs: list[Merge]) -> Summary:
    return summarize([m.review_hours for m in prs if m.review_hours is not None])


def _months(prs: list[Merge]) -> list[MonthRow]:
    grouped: dict[str, list[Merge]] = {}
    for pr in prs:
        grouped.setdefault(_month(pr.when), []).append(pr)
    rows = []
    for month in sorted(grouped):
        items = grouped[month]
        dmx = [m for m in items if m.uses_dmx]
        other = [m for m in items if not m.uses_dmx]
        rows.append(MonthRow(month, len(items), len(dmx), _review(dmx), _review(other)))
    return rows


def _by_size(prs: list[Merge]) -> tuple[list[SizeRow], bool, list[str]]:
    """Review time by size bucket, in the months where both kinds of PR merged."""
    months_with = {
        flag: {_month(m.when) for m in prs if m.uses_dmx is flag} for flag in (True, False)
    }
    shared = sorted(months_with[True] & months_with[False])
    pool = [m for m in prs if _month(m.when) in shared]
    coarse = False
    buckets: tuple[str, ...] = SIZE_BUCKETS

    def key(pr: Merge) -> str:
        return coarse_bucket(pr.size) if coarse else pr.size

    counts = Counter((m.size, m.uses_dmx) for m in pool)
    present = [b for b in SIZE_BUCKETS if counts[(b, True)] or counts[(b, False)]]
    if any(counts[(b, flag)] < MIN_N_PER_BUCKET for b in present for flag in (True, False)):
        coarse = True
        buckets = COARSE_BUCKETS
    rows = []
    for bucket in buckets:
        group = [m for m in pool if key(m) == bucket]
        if not group:
            continue
        rows.append(
            SizeRow(
                bucket,
                _review([m for m in group if m.uses_dmx]),
                _review([m for m in group if not m.uses_dmx]),
            )
        )
    return rows, coarse, shared


def _period(prs: list[Merge]) -> Period:
    months = {_month(m.when) for m in prs}
    return Period(
        prs=len(prs),
        months=len(months),
        review=_review(prs),
        sizes=dict(Counter(m.size for m in prs)),
        reverted=sum(m.reverted for m in prs),
    )


def compare(history: History, since: datetime, until: datetime) -> Report:
    """Build the report's comparisons from *history*."""
    report = Report(
        repo=history.repo,
        branches=history.branches,
        since=since,
        until=until,
        github=history.github,
        merges=history.merges,
        notes=list(history.notes),
    )
    prs = report.prs
    report.months = _months(prs)
    report.by_size, report.coarse_sizes, report.compared_months = _by_size(prs)
    first = next((m for m in prs if m.uses_dmx), None)
    if first is not None:
        report.adoption_at = first.when
        before = [m for m in prs if m.when < first.when]
        after = [m for m in prs if m.when >= first.when]
        report.before = _period(before) if before else None
        report.after = _period(after)
    return report


def build_report(
    root: Path,
    *,
    since: datetime | None = None,
    until: datetime | None = None,
    fetch_pulls: Callable[[str, str, list[int]], tuple[dict[int, GitHubPull], str | None]]
    | None = fetch_github_pulls,
    fetch_changes: Callable[[str, str, str, str], int | None] | None = fetch_changes_after,
    list_pulls: Callable[[str, str, str, datetime], tuple[list[MergedPull], str | None]]
    | None = list_merged_pulls,
    stall_minutes: float = DEFAULT_STALL_MINUTES,
    park_hours: float = DEFAULT_PARK_HOURS,
    components: list[str] | None = None,
) -> Report:
    """Read the repo's history and build the report.

    *until* defaults to now and *since* to :data:`DEFAULT_WINDOW_DAYS` before
    *until*. *fetch_pulls* reads PR details from GitHub and *fetch_changes*
    the lines changed after a ticket's ready moment; ``None`` skips either.
    The stall and park thresholds only change how dmx tickets' time is
    split (GH-176). *components* limits the report to PRs and tickets that
    touched any of them (GH-191); an unknown id raises ``RuntimeError``.
    """
    end = until or datetime.now(UTC)
    start = since or end - timedelta(days=DEFAULT_WINDOW_DAYS)
    history = read_history(root, start, end, fetch_pulls=fetch_pulls, list_pulls=list_pulls)
    wanted = sorted(set(components or []))
    if wanted:
        _check_components(root, history, wanted)
    all_merges = list(history.merges)
    if wanted:
        history.merges = [m for m in all_merges if set(m.components) & set(wanted)]
    report = compare(history, start, end)
    report.components = wanted
    if history.refs:
        tickets = read_loop_history(root, history.refs, history.jobs_path, end)
        report.loop_history = tickets
        measured = [
            measure_ticket(t, end, stall_minutes=stall_minutes, park_hours=park_hours)
            for t in tickets
        ]
        # Linked against every merge, so a ticket gets its PR's components first.
        section = build_ticket_section(
            measured,
            all_merges,
            start,
            end,
            repo=history.repo,
            stall_minutes=stall_minutes,
            park_hours=park_hours,
            fetch_changes=fetch_changes if fetch_pulls is not None else None,
        )
        if wanted:
            _limit_tickets(section, set(wanted))
            kept = {t.key for t in (*section.tickets, *section.open_tickets)}
            report.loop_history = [t for t in tickets if t.key in kept]
        report.inside = section
    return report


def _check_components(root: Path, history: History, wanted: list[str]) -> None:
    current = load_components(root).ids
    if not current and not history.has_components:
        raise RuntimeError(
            "This repo has no components (`.dmx/components/`), so --component doesn't apply."
        )
    known = set(current) | {c for m in history.merges for c in m.components}
    unknown = [c for c in wanted if c not in known]
    if unknown:
        raise RuntimeError(
            f"Unknown component: {', '.join(unknown)}. Components: {', '.join(sorted(known))}."
        )


def _limit_tickets(section: TicketSection, wanted: set[str]) -> None:
    section.tickets = [t for t in section.tickets if set(t.components) & wanted]
    section.open_tickets = [t for t in section.open_tickets if set(t.components) & wanted]
    section.in_flight = len(section.open_tickets)
