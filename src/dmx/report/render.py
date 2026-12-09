"""HTML and CSV output for ``dmx report`` (GH-174).

The HTML is one self-contained file: inline CSS and SVG, no scripts and no
network requests. Both files go to ``.dmx/reports/`` by default. That
folder holds its own ``.gitignore`` (``*``), written before the first
report, because ``create-pr`` runs ``git add .dmx/``.

With the same inputs the output is the same, apart from the generation time
in the HTML's ``<meta>``.
"""

from __future__ import annotations

import csv
import html
import io
import re
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from dmx.report.stats import MIN_N_P85, Summary, summarize

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from dmx.report.compare import Period, Report
    from dmx.report.history import Merge
    from dmx.report.inside import TicketSection

__all__ = ["REPORTS_DIR", "render_csv", "render_html", "render_tickets_csv", "write_report"]

REPORTS_DIR = ".dmx/reports"
_CSV_COLUMNS = (
    "base",
    "merge_sha",
    "pr_number",
    "merged_at",
    "opened_at",
    "review_hours",
    "lines",
    "files",
    "size",
    "uses_dmx",
    "reverted",
    "excluded",
    "components",
)


def _e(value: object) -> str:
    return html.escape(str(value), quote=True)


def _date(moment: datetime | None) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%d") if moment else ""


def _stamp(moment: datetime | None) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ") if moment else ""


def _hours(value: float | None) -> str:
    """A duration given in hours, in seconds, minutes, hours or days as it suits."""
    if value is None:
        return "—"
    seconds = value * 3600
    if seconds < 60:
        return f"{round(seconds)} s"
    if value < 1:
        return f"{round(seconds / 60)} min"
    if value >= 48:
        return f"{value / 24:.1f} d"
    return f"{value:.1f} h"


_CODE_RE = re.compile(r"`([^`]+)`")


def _text(value: str) -> str:
    """Escape *value*, then show `backticks` as code."""
    return _CODE_RE.sub(r"<code>\1</code>", _e(value))


def _summary(summary: Summary, *, fmt: Callable[[float | None], str] | None = None) -> str:
    """``p50 · p85 · N``. Each value is in the CSVs."""
    if summary.n == 0:
        return '<span class="muted">none</span>'
    show = fmt or _hours
    parts = [f"p50 {show(summary.p50)}"]
    if summary.p85 is not None:
        parts.append(f"p85 {show(summary.p85)}")
    parts.append(f'<span class="muted">N {summary.n}</span>')
    return " · ".join(parts)


def _lines(value: float | None) -> str:
    return "—" if value is None else f"{value:g} lines"


def _share(value: float | None) -> str:
    return "—" if value is None else f"{value:.0%}"


_STYLE = """
:root { --bg:#ffffff; --fg:#1d1d1f; --muted:#6b6b70; --line:#e3e3e8; --card:#f6f6f8;
  --dmx:#3b6fd8; --other:#a7a9b4; }
@media (prefers-color-scheme: dark) {
  :root { --bg:#151517; --fg:#ececf0; --muted:#9a9aa3; --line:#2c2c31; --card:#1e1e22;
    --dmx:#7aa2ff; --other:#5b5d67; }
}
* { box-sizing: border-box; }
body { margin:0; background:var(--bg); color:var(--fg);
  font: 15px/1.5 -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; }
main { max-width: 960px; margin: 0 auto; padding: 32px 16px 64px; }
h1 { font-size: 26px; margin: 0 0 4px; }
h2 { font-size: 18px; margin: 40px 0 10px; padding-top: 16px; border-top: 1px solid var(--line); }
h3 { font-size: 15px; margin: 24px 0 8px; }
p, li { max-width: 72ch; }
.muted { color: var(--muted); }
.small { font-size: 13px; }
.row-label { color: var(--muted); font-size: 13px; margin: 18px 0 6px; text-transform: uppercase;
  letter-spacing: .04em; }
.tiles { display:grid; grid-template-columns: repeat(auto-fit, minmax(190px, 1fr)); gap:12px; }
.tile { background:var(--card); border-radius:10px; padding:14px 16px; }
.tile .label { color:var(--muted); font-size:13px; }
.tile .value { font-size:22px; font-weight:600; }
.tile .sub { font-size:13px; color:var(--muted); }
table { width:100%; border-collapse: collapse; font-size:14px; }
th, td { text-align:left; padding:7px 8px; border-bottom:1px solid var(--line);
  vertical-align: top; }
th { color:var(--muted); font-weight:500; }
td.num, th.num { text-align:right; font-variant-numeric: tabular-nums; }
.wrap { overflow-x:auto; }
details summary { cursor:pointer; color:var(--muted); margin: 8px 0; }
.legend span { display:inline-block; width:10px; height:10px; border-radius:2px;
  margin:0 4px 0 12px; }
svg text { fill: var(--muted); font-size: 11px; }
"""


def _tile(label: str, value: str, sub: str = "") -> str:
    sub_html = f'<div class="sub">{sub}</div>' if sub else ""
    return (
        f'<div class="tile"><div class="label">{_e(label)}</div>'
        f'<div class="value">{value}</div>{sub_html}</div>'
    )


def _tiles(label: str, tiles: list[str]) -> str:
    return f'<div class="row-label">{_e(label)}</div><div class="tiles">{"".join(tiles)}</div>'


def _table(
    headers: list[str], rows: list[list[str]], *, numeric: frozenset[int] = frozenset()
) -> str:
    def cell(tag: str, i: int, value: str) -> str:
        cls = ' class="num"' if i in numeric else ""
        return f"<{tag}{cls}>{value}</{tag}>"

    head = "".join(cell("th", i, h) for i, h in enumerate(headers)) if any(headers) else ""
    body = "".join(
        "<tr>" + "".join(cell("td", i, c) for i, c in enumerate(row)) + "</tr>" for row in rows
    )
    return (
        f'<div class="wrap"><table>{f"<thead><tr>{head}</tr></thead>" if head else ""}'
        f"<tbody>{body}</tbody></table></div>"
    )


def _muted(text: str) -> str:
    return f'<p class="muted small">{text}</p>'


# ---------------------------------------------------------------------------
# Summary
# ---------------------------------------------------------------------------


def _overall(prs: list[Merge], uses_dmx: bool) -> Summary:
    return summarize(
        [m.review_hours for m in prs if m.uses_dmx is uses_dmx and m.review_hours is not None]
    )


def _pr_tiles(report: Report) -> str:
    prs = report.prs
    dmx = [m for m in prs if m.uses_dmx]
    tiles = [
        _tile("PRs merged", str(len(prs)), f"{len(dmx)} used dmx ({report.adoption_rate:.0%})"),
    ]
    if report.has_review_times:
        for label, flag in (("Review time p50, dmx", True), ("Review time p50, others", False)):
            summary = _overall(prs, flag)
            tiles.append(_tile(label, _hours(summary.p50), f"N {summary.n}"))
    tiles.append(_tile("Reverted", str(len(report.reverted)), f"of {len(prs)} PRs"))
    return _tiles("PRs", tiles)


def _build_checks(section: TicketSection) -> tuple[int, int]:
    setup = section.setup_checks()
    checks = [c for c in section.first_pass() if c.name not in setup]
    return sum(c.passed for c in checks), sum(c.total for c in checks)


def _ticket_tiles(section: TicketSection | None) -> str:
    if section is None or not section.tickets:
        return ""
    btr = section.build_to_ready()
    changes = section.changes_after_ready()
    stops = section.unplanned_per_ticket()
    passed, total = _build_checks(section)
    reworked, _rounds = section.rework()
    count = len(section.tickets)
    in_flight = f"{section.in_flight} in flight" if section.in_flight else ""
    tiles = [
        _tile("Tickets ready", str(count), in_flight),
        _tile(
            "Build to ready, p50",
            _hours(btr.p50),
            f"changes after ready p50: {_lines(changes.p50)}" if changes.n else f"N {btr.n}",
        ),
        _tile(
            "Agent working",
            _share(section.agent_share()),
            "of build to ready"
            + (f" · {stops:.1f} unplanned stops a ticket" if stops is not None else ""),
        ),
        _tile(
            "First-pass yield, build checks",
            f"{passed / total:.0%}" if total else "—",
            f"rework: {reworked} of {count} tickets",
        ),
    ]
    return _tiles("dmx tickets", tiles)


# ---------------------------------------------------------------------------
# PRs, dmx and others
# ---------------------------------------------------------------------------


def _chart(report: Report) -> str:
    """Monthly PRs merged, split into dmx and non-dmx."""
    months = report.months
    if not months:
        return ""
    width, height, pad = 720, 110, 28
    peak = max(row.total for row in months) or 1
    step = (width - pad) / len(months)
    bar = max(4.0, min(step * 0.6, 48.0))
    parts = [
        f'<svg viewBox="0 0 {width} {height + 24}" width="100%" role="img" '
        'aria-label="PRs merged per month, split into dmx and non-dmx">'
    ]
    for i, row in enumerate(months):
        x = pad + i * step + (step - bar) / 2
        total_h = row.total / peak * height
        dmx_h = row.dmx / peak * height
        parts.append(
            f'<rect x="{x:.1f}" y="{height - total_h:.1f}" width="{bar:.1f}" '
            f'height="{total_h - dmx_h:.1f}" fill="var(--other)"><title>{_e(row.month)}: '
            f"{row.total - row.dmx} other</title></rect>"
        )
        parts.append(
            f'<rect x="{x:.1f}" y="{height - dmx_h:.1f}" width="{bar:.1f}" '
            f'height="{dmx_h:.1f}" fill="var(--dmx)"><title>{_e(row.month)}: '
            f"{row.dmx} dmx</title></rect>"
        )
        parts.append(
            f'<text x="{x + bar / 2:.1f}" y="{height + 16}" text-anchor="middle">'
            f"{_e(row.month)}</text>"
        )
    parts.append(f'<text x="0" y="12">{peak}</text><text x="0" y="{height}">0</text>')
    parts.append("</svg>")
    legend = (
        '<div class="legend muted small"><span style="background:var(--dmx)"></span>used dmx'
        '<span style="background:var(--other)"></span>other</div>'
    )
    return "".join(parts) + legend


def _by_size(report: Report) -> str:
    if not report.has_review_times:
        return _muted("No review times: the report has no GitHub data.")
    if not report.by_size:
        return _muted("No month in the window had both PRs that used dmx and PRs that didn't.")
    rows = [[_e(row.bucket), _summary(row.dmx), _summary(row.other)] for row in report.by_size]
    months = ", ".join(report.compared_months)
    coarse = (
        " Size bands with fewer than 5 PRs are merged into wider ones."
        if report.coarse_sizes
        else ""
    )
    return _table(["Size", "dmx", "Others"], rows) + _muted(
        f"Months with both kinds of PR: {_e(months)}.{coarse}"
    )


def _by_month(report: Report) -> str:
    review = report.has_review_times
    headers = ["Month", "PRs", "Used dmx"]
    if review:
        headers += ["Review time, dmx", "Review time, others"]
    rows = []
    for row in report.months:
        cells = [_e(row.month), str(row.total), f"{row.dmx} ({row.share:.0%})"]
        if review:
            cells += [_summary(row.review_dmx), _summary(row.review_other)]
        rows.append(cells)
    return _chart(report) + _table(headers, rows, numeric=frozenset({1}))


def _period_row(label: str, period: Period | None, review: bool) -> list[str]:
    if period is None:
        return [label, "—", "—"] + (["—"] if review else []) + ["—"]
    per_month = period.prs / period.months if period.months else 0
    cells = [label, str(period.prs), f"{per_month:.1f}"]
    if review:
        cells.append(_summary(period.review))
    cells.append(str(period.reverted))
    return cells


def _before_after(report: Report) -> str:
    if report.adoption_at is None:
        return _muted("No PR in the window used dmx.")
    review = report.has_review_times
    day = _date(report.adoption_at)
    headers = ["", "PRs", "Per month"] + (["Review time"] if review else []) + ["Reverted"]
    rows = [
        _period_row(f"Before {day}", report.before, review),
        _period_row(f"From {day}", report.after, review),
    ]
    return _table(headers, rows, numeric=frozenset({1, 2}))


def _reverted(report: Report) -> str:
    items = report.reverted
    if not items:
        return ""
    rows = [
        [f"#{m.pr_number}", _date(m.when), _e(m.size), "yes" if m.uses_dmx else "no"] for m in items
    ]
    return "<h3>Reverted PRs</h3>" + _table(["PR", "Merged", "Size", "Used dmx"], rows)


def _prs_section(report: Report) -> str:
    return (
        "<h2>PRs, dmx and others</h2>"
        "<h3>Review time by size</h3>"
        f"{_by_size(report)}"
        "<h3>By month</h3>"
        f"{_by_month(report)}"
        "<h3>Before and from the first PR that used dmx</h3>"
        f"{_before_after(report)}"
        f"{_reverted(report)}"
    )


# ---------------------------------------------------------------------------
# dmx tickets
# ---------------------------------------------------------------------------

_LABELS = {
    "agent working": "Agent working",
    "agent quiet": "Agent quiet",
    "stalled": "Stalled",
    "approval": "approval",
    "failed_check": "failed check",
    "rework_review": "rework review",
    "rework_stopped": "rework stopped",
    "validator_error": "validator error",
    "error": "error",
    "other": "other",
}


def _time_label(key: str) -> str:
    if key == "waiting: between_loops":
        return "Between loops"
    for prefix, title in (("waiting: ", "Waiting: "), ("parked: ", "Parked: ")):
        if key.startswith(prefix):
            reason = key[len(prefix) :]
            return title + _LABELS.get(reason, reason.replace("_", " "))
    return _LABELS.get(key, key)


def _check_label(name: str) -> str:
    return _e(name.replace("_", " ").capitalize())


def _time_section(section: TicketSection) -> str:
    totals = section.totals()
    overall = sum(totals.values()) or 1.0
    rows = [
        [_time_label(name), _hours(hours), f"{hours / overall:.0%}"]
        for name, hours in sorted(totals.items(), key=lambda kv: -kv[1])
        if hours > 0
    ]
    parts = ["<h2>dmx tickets: where the time went</h2>"]
    parts.append(
        _table(["", "Time", "Share"], rows, numeric=frozenset({1, 2}))
        if rows
        else _muted("No ticket in the window has a timeline.")
    )
    approval = section.approval_wait()
    btr = section.build_to_ready()
    if btr.n or approval.n:
        parts.append("<h3>Build to ready and approval wait</h3>")
        sized, coarse = section.build_to_ready_by_size()
        rows = [["Build to ready, all", _summary(btr)]]
        rows += [[f"Build to ready, {_e(b)}", _summary(v)] for b, v in sized]
        rows.append(["Approval wait", _summary(approval)])
        parts.append(_table(["", ""], rows))
        if coarse and sized:
            parts.append(_muted("Size bands with fewer than 5 tickets are merged into wider ones."))
    return "\n".join(parts)


def _quality_section(section: TicketSection) -> str:
    setup = section.setup_checks()
    first_pass = section.first_pass()
    build = [c for c in first_pass if c.name not in setup]
    others = [c for c in first_pass if c.name in setup]
    parts = ["<h2>dmx tickets: quality</h2>", "<h3>First-pass yield, build checks</h3>"]
    parts.append(
        _table(
            ["Check", "Passed first time", ""],
            [[_check_label(c.name), f"{c.passed} of {c.total}", f"{c.rate:.0%}"] for c in build],
            numeric=frozenset({1, 2}),
        )
        if build
        else _muted("No build checks recorded.")
    )
    if others:
        passed = sum(c.passed for c in others)
        total = sum(c.total for c in others)
        parts.append(
            _muted(
                f"Setup checks in the spec, plan and release loops: {passed} of {total} passed "
                "first time."
            )
        )
    reworked, rounds = section.rework()
    conformance = ", ".join(f"{label} {n}" for label, n in sorted(section.conformance().items()))
    rows = [
        [
            "Rework",
            f"{reworked} of {len(section.tickets)} tickets"
            + (f" · rounds {_summary(rounds, fmt=lambda v: f'{v:g}')}" if rounds.n else ""),
        ],
        ["Spec conformance, self-assessed", _e(conformance)],
        ["Changes after ready", _summary(section.changes_after_ready(), fmt=_lines)],
        ["Validation time", _summary(section.validation_time())],
    ]
    parts.append("<h3>Other measures</h3>")
    parts.append(_table(["", ""], rows))
    return "\n".join(parts)


def _tickets_table(section: TicketSection) -> str:
    rows = [
        [
            _e(t.job_id),
            _date(t.ready),
            _hours(t.build_to_ready),
            _hours(t.working) if t.has_timeline else "—",
            _hours(sum(t.waiting.values())) if t.has_timeline else "—",
            str(t.unplanned_stops),
            str(t.rework_rounds),
            _e(t.conformance or "—"),
        ]
        for t in section.tickets
    ]
    table = _table(
        ["Job", "Ready", "Build to ready", "Working", "Waiting", "Stops", "Rework", "Conformance"],
        rows,
    )
    return f"<details><summary>Tickets ({len(rows)})</summary>{table}</details>"


def _tickets_sections(report: Report) -> str:
    section = report.inside
    if section is None or not section.tickets:
        return "<h2>dmx tickets</h2>" + _muted(
            "No dmx ticket reached its ready moment in the window."
        )
    return "\n".join([_time_section(section), _quality_section(section), _tickets_table(section)])


# ---------------------------------------------------------------------------
# Notes and page
# ---------------------------------------------------------------------------


def _notes(report: Report) -> str:
    notes = list(report.notes)
    if report.github is None and report.has_review_times:
        notes.append("Open and merge times come from GitHub.")
    elif report.github:
        notes.append(
            f"No GitHub data ({report.github}): review time, bot detection by account "
            "type and branch-merge detection for squashed PRs are missing."
        )
    for reason, count in sorted(report.excluded.items()):
        notes.append(f"Not counted ({reason}): {count}.")
    notes.append(
        "A PR used dmx when it added or changed a `.dmx/jobs/` folder with a `spec.md`, or "
        "`.dmx/spec.md` (dmx before 0.6). Size counts lines changed outside `.dmx/`, "
        "leaving out lock files and files marked "
        "`linguist-generated` in `.gitattributes`: XS up to 10, S up to 100, M up to 500, "
        "L up to 1,000, XL more."
    )
    old_layout = sum(m.old_layout for m in report.prs)
    if old_layout:
        notes.append(
            f"{old_layout} PR{'' if old_layout == 1 else 's'} used dmx through `.dmx/spec.md`, "
            "from before job folders, so they aren't linked to a ticket."
        )
    notes.append(
        f"Figures are p50 and p85 with N; p85 is shown from N = {MIN_N_P85}. Every value is in "
        "the CSVs."
    )
    notes.append("Reverts are PRs whose merge a later commit reverted with `git revert`.")
    section = report.inside
    if section is not None:
        notes.append(
            "Build to ready runs from a ticket's first build run to its ready moment. A gap of "
            f"more than {section.stall_minutes:g} minutes between dmx calls counts as stalled "
            f"beyond that point, and a wait longer than {section.park_hours:g} hours as parked."
        )
        notes.extend(section.notes())
    if report.components:
        notes.append(
            f"Limited to {', '.join(f'`{c}`' for c in report.components)}. A PR belongs to a "
            "component when it changed a file under that component's `paths`, using the "
            "`component.yaml` files as of the merge. A ticket belongs to it when its spec lists "
            "it, a component loop of it ran for the ticket, or the ticket's PR touched it."
        )
    notes.append("Months are in UTC.")
    return (
        '<h2>Notes</h2><ul class="small">'
        + "".join(f"<li>{_text(n)}</li>" for n in notes)
        + "</ul>"
    )


def render_html(report: Report, generated_at: datetime) -> str:
    """The report as one self-contained HTML page."""
    window = f"{_date(report.since)} to {_date(report.until)}"
    title = f"dmx report: {_e(report.repo or 'repository')}"
    branches = ", ".join(report.branches) or "none"
    source = (
        "PR times from GitHub"
        if report.github is None and report.has_review_times
        else ("no GitHub data" if report.github else "")
    )
    scope = f"components: {_e(', '.join(report.components))}" if report.components else ""
    meta = " · ".join(x for x in (_e(window), f"branches: {_e(branches)}", scope, source) if x)
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="generator" content="dmx report">
<meta name="generated" content="{_stamp(generated_at)}">
<title>{title}</title>
<style>{_STYLE}</style>
</head>
<body>
<main>
<h1>{title}</h1>
<div class="muted">{meta}</div>
{_pr_tiles(report)}
{_ticket_tiles(report.inside)}
{_prs_section(report)}
{_tickets_sections(report)}
{_notes(report)}
</main>
</body>
</html>
"""


def render_csv(report: Report) -> str:
    """One row per merge, counted or not."""
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(_CSV_COLUMNS)
    for m in report.merges:
        review = m.review_hours
        writer.writerow(
            [
                m.base,
                m.sha,
                m.pr_number or "",
                _stamp(m.when),
                _stamp(m.opened_at),
                "" if review is None else round(review, 2),
                m.lines,
                m.files,
                m.size,
                "yes" if m.uses_dmx else "no",
                "yes" if m.reverted else "no",
                m.excluded or "",
                ";".join(m.components),
            ]
        )
    return buffer.getvalue()


# ---------------------------------------------------------------------------
# Tickets CSV (GH-176)
# ---------------------------------------------------------------------------

_REASONS = (
    "approval",
    "failed_check",
    "rework_review",
    "rework_stopped",
    "validator_error",
    "between_loops",
)
_TICKET_COLUMNS = (
    "ticket",
    "job_id",
    "ready_at",
    "ready_from_snapshot",
    "size",
    "build_to_ready_h",
    "define_h",
    "agent_working_h",
    "agent_quiet_h",
    "stalled_h",
    *(f"waiting_{reason}_h" for reason in _REASONS),
    "parked_h",
    "unplanned_stops",
    "approvals",
    "rework_rounds",
    "conformance",
    "changes_after_ready",
    "components",
)


def render_tickets_csv(report: Report) -> str:
    """One row per dmx ticket that reached its ready moment."""
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(_TICKET_COLUMNS)
    section = report.inside
    for t in section.tickets if section else []:
        writer.writerow(
            [
                t.key,
                t.job_id,
                _stamp(t.ready),
                "yes" if t.ready_from_snapshot else "no",
                section.sizes.get(t.key, "") if section else "",
                _round(t.build_to_ready),
                _round(t.define),
                _round(t.working),
                _round(t.quiet),
                _round(t.stalled),
                *(_round(t.waiting.get(reason, 0.0)) for reason in _REASONS),
                _round(sum(t.parked.values())),
                t.unplanned_stops,
                t.approvals,
                t.rework_rounds,
                t.conformance or "",
                section.changes_after.get(t.key, "") if section else "",
                ";".join(t.components),
            ]
        )
    return buffer.getvalue()


def _round(value: float | None) -> str:
    return "" if value is None else f"{value:.2f}"


def write_report(
    report: Report,
    root: Path,
    *,
    out: Path | None = None,
    csv_path: Path | None = None,
    today: datetime | None = None,
) -> tuple[Path, Path, Path]:
    """Write the HTML, the PR CSV and the tickets CSV, by default to ``.dmx/reports/``.

    The tickets CSV sits next to the PR CSV, named ``<name>-tickets.csv``.
    """
    now = today or datetime.now(UTC)
    name = f"dmx-report-{now.astimezone().strftime('%Y-%m-%d')}"
    folder = root / REPORTS_DIR
    if out is None or csv_path is None:
        folder.mkdir(parents=True, exist_ok=True)
        ignore = folder / ".gitignore"
        if not ignore.is_file():
            ignore.write_text("# dmx reports, never committed.\n*\n", encoding="utf-8")
    html_path = out or folder / f"{name}.html"
    csv_file = csv_path or folder / f"{name}.csv"
    html_path.parent.mkdir(parents=True, exist_ok=True)
    csv_file.parent.mkdir(parents=True, exist_ok=True)
    html_path.write_text(render_html(report, now), encoding="utf-8")
    csv_file.write_text(render_csv(report), encoding="utf-8")
    tickets_file = csv_file.with_name(f"{csv_file.stem}-tickets.csv")
    tickets_file.write_text(render_tickets_csv(report), encoding="utf-8")
    return html_path, csv_file, tickets_file
