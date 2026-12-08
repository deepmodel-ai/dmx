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

from dmx.report.stats import MIN_N_P85, SIZE_BUCKETS, Summary, summarize

if TYPE_CHECKING:
    from pathlib import Path

    from dmx.report.compare import Period, Report
    from dmx.report.history import Merge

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
)


def _e(value: object) -> str:
    return html.escape(str(value), quote=True)


def _date(moment: datetime | None) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%d") if moment else ""


def _stamp(moment: datetime | None) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ") if moment else ""


def _hours(value: float | None) -> str:
    """A duration in hours, as minutes under an hour and days over two days."""
    if value is None:
        return "—"
    if value < 1:
        return f"{round(value * 60)} min"
    if value >= 48:
        return f"{value / 24:.1f} d"
    return f"{value:.1f} h"


_CODE_RE = re.compile(r"`([^`]+)`")


def _text(value: str) -> str:
    """Escape *value*, then show `backticks` as code."""
    return _CODE_RE.sub(r"<code>\1</code>", _e(value))


def _summary(summary: Summary) -> str:
    if summary.n == 0:
        return '<span class="muted">none</span>'
    parts = [f"p50 {_hours(summary.p50)}"]
    if summary.p85 is not None:
        parts.append(f"p85 {_hours(summary.p85)}")
    parts.append(f"N {summary.n}")
    text = " · ".join(parts)
    if summary.points:
        values = ", ".join(_hours(v) for v in summary.points)
        text += f'<div class="points">values: {_e(values)}</div>'
    return text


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
h2 { font-size: 18px; margin: 36px 0 8px; }
h3 { font-size: 15px; margin: 22px 0 6px; }
p, li { max-width: 72ch; }
.muted, .points { color: var(--muted); }
.points { font-size: 12px; }
.tiles { display:grid; grid-template-columns: repeat(auto-fit, minmax(190px, 1fr));
  gap:12px; margin: 20px 0; }
.tile { background:var(--card); border-radius:10px; padding:14px 16px; }
.tile .label { color:var(--muted); font-size:13px; }
.tile .value { font-size:22px; font-weight:600; }
.tile .sub { font-size:13px; }
table { width:100%; border-collapse: collapse; font-size:14px; }
th, td { text-align:left; padding:7px 8px; border-bottom:1px solid var(--line);
  vertical-align: top; }
th { color:var(--muted); font-weight:500; }
.wrap { overflow-x:auto; }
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


def _chart(report: Report) -> str:
    """Monthly PRs merged, split into dmx and non-dmx."""
    months = report.months
    if not months:
        return ""
    width, height, pad = 720, 180, 28
    peak = max(row.total for row in months) or 1
    step = (width - pad) / len(months)
    bar = max(4.0, step * 0.6)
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
            f"{row.total - row.dmx} non-dmx</title></rect>"
        )
        parts.append(
            f'<rect x="{x:.1f}" y="{height - dmx_h:.1f}" width="{bar:.1f}" '
            f'height="{dmx_h:.1f}" fill="var(--dmx)"><title>{_e(row.month)}: '
            f"{row.dmx} dmx</title></rect>"
        )
        parts.append(
            f'<text x="{x + bar / 2:.1f}" y="{height + 16}" text-anchor="middle">'
            f"{_e(row.month[2:])}</text>"
        )
    parts.append(f'<text x="0" y="12">{peak}</text><text x="0" y="{height}">0</text>')
    parts.append("</svg>")
    legend = (
        '<div class="legend muted"><span style="background:var(--dmx)"></span>used dmx'
        '<span style="background:var(--other)"></span>didn\'t</div>'
    )
    return "".join(parts) + legend


def _months_table(report: Report) -> str:
    rows = []
    for row in report.months:
        review = ""
        if report.has_review_times:
            review = f"<td>{_summary(row.review_dmx)}</td><td>{_summary(row.review_other)}</td>"
        rows.append(
            f"<tr><td>{_e(row.month)}</td><td>{row.total}</td>"
            f"<td>{row.dmx} ({row.share:.0%})</td>{review}</tr>"
        )
    review_head = (
        "<th>Review time, dmx</th><th>Review time, others</th>" if report.has_review_times else ""
    )
    return (
        '<div class="wrap"><table><thead><tr><th>Month</th><th>PRs</th><th>Used dmx</th>'
        f"{review_head}</tr></thead><tbody>{''.join(rows)}</tbody></table></div>"
    )


def _size_table(report: Report) -> str:
    if not report.has_review_times:
        return (
            '<p class="muted">Review time needs GitHub data, which this report doesn\'t have.</p>'
        )
    if not report.by_size:
        return (
            '<p class="muted">No month had both PRs that used dmx and PRs that didn\'t, '
            "so there's nothing to compare like for like.</p>"
        )
    rows = "".join(
        f"<tr><td>{_e(row.bucket)}</td><td>{_summary(row.dmx)}</td>"
        f"<td>{_summary(row.other)}</td></tr>"
        for row in report.by_size
    )
    coarse = (
        '<p class="muted">Some size buckets had fewer than 5 PRs, so they\'re merged into '
        "wider ones.</p>"
        if report.coarse_sizes
        else ""
    )
    months = ", ".join(report.compared_months)
    return (
        f'<p class="muted">PRs merged in months that had both kinds: {_e(months)}. '
        "Sizes count lines changed outside <code>.dmx/</code>: XS up to 10, S up to 100, "
        "M up to 500, L up to 1,000, XL more.</p>"
        f"{coarse}"
        '<div class="wrap"><table><thead><tr><th>Size</th><th>Review time, dmx</th>'
        f"<th>Review time, others</th></tr></thead><tbody>{rows}</tbody></table></div>"
    )


def _period_cells(period: Period | None, has_review: bool) -> list[str]:
    if period is None:
        return ["—"] * (4 if has_review else 3)
    per_month = period.prs / period.months if period.months else 0
    sizes = ", ".join(f"{b} {period.sizes[b]}" for b in SIZE_BUCKETS if period.sizes.get(b))
    cells = [f"{period.prs} ({per_month:.1f} a month)", _e(sizes), str(period.reverted)]
    if has_review:
        cells.insert(1, _summary(period.review))
    return cells


def _before_after(report: Report) -> str:
    if report.adoption_at is None:
        return '<p class="muted">No PR in this window used dmx.</p>'
    has_review = report.has_review_times
    head = ["", "PRs merged"]
    if has_review:
        head.append("Review time")
    head += ["Sizes", "Reverted"]
    before = _period_cells(report.before, has_review)
    after = _period_cells(report.after, has_review)
    head_html = "".join(f"<th>{h}</th>" for h in head)
    return (
        f'<p class="muted">Adoption starts with the first PR that used dmx, on '
        f"{_date(report.adoption_at)}. After that date, PRs of both kinds are counted.</p>"
        f'<div class="wrap"><table><thead><tr>{head_html}</tr></thead><tbody>'
        f"<tr><td>Before</td>{''.join(f'<td>{c}</td>' for c in before)}</tr>"
        f"<tr><td>After</td>{''.join(f'<td>{c}</td>' for c in after)}</tr>"
        "</tbody></table></div>"
    )


def _reverted(report: Report) -> str:
    items = report.reverted
    if not items:
        return '<p class="muted">None found.</p>'
    rows = "".join(
        f"<tr><td>#{m.pr_number}</td><td>{_date(m.when)}</td><td>{_e(m.size)}</td>"
        f"<td>{'yes' if m.uses_dmx else 'no'}</td></tr>"
        for m in items
    )
    return (
        '<div class="wrap"><table><thead><tr><th>PR</th><th>Merged</th><th>Size</th>'
        f"<th>Used dmx</th></tr></thead><tbody>{rows}</tbody></table></div>"
    )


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
    notes.append("Months are in UTC.")
    return "<ul>" + "".join(f"<li>{_text(n)}</li>" for n in notes) + "</ul>"


_WHAT_THIS_SHOWS = (
    "<h2>What this shows</h2>\n<ul>\n"
    "<li>Every PR merged into an integration branch, measured the same way whether or not "
    "it used dmx. A PR used dmx when it added or changed a <code>.dmx/jobs/</code> folder "
    "with a <code>spec.md</code>.</li>\n"
    "<li>It compares groups of PRs, so a difference is consistent with dmx making one, not "
    "proof that it did. It doesn't measure hours saved per developer.</li>\n"
    f"<li>Figures are p50 and p85 with N. Below N = {MIN_N_P85} the p85 is left out and the "
    "values are listed instead.</li>\n</ul>"
)


def render_html(report: Report, generated_at: datetime) -> str:
    """The report as one self-contained HTML page."""
    prs = report.prs
    dmx = [m for m in prs if m.uses_dmx]
    window = f"{_date(report.since)} to {_date(report.until)}"
    tiles = [
        _tile("PRs merged", str(len(prs)), _e(window)),
        _tile("Used dmx", f"{report.adoption_rate:.0%}", f"{len(dmx)} of {len(prs)}"),
        _tile("Reverted", str(len(report.reverted)), "manual reverts aren't detected"),
    ]
    if report.has_review_times:
        both = report.by_size
        sub = "like for like, by size" if both else "no month had both kinds"
        tiles.insert(
            2,
            _tile(
                "Review time, p50",
                _hours(_overall(prs, True)) + " / " + _hours(_overall(prs, False)),
                f"dmx / others · {sub}",
            ),
        )
    title = f"dmx report — {_e(report.repo or 'repository')}"
    branches = ", ".join(report.branches) or "none"
    branches_line = f"Integration branches: {_e(branches)} · {_e(window)}"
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
<div class="muted">{branches_line}</div>
<div class="tiles">{"".join(tiles)}</div>
{_WHAT_THIS_SHOWS}
<h2>PRs merged each month</h2>
{_chart(report)}
{_months_table(report)}
<h2>dmx and other PRs, like for like</h2>
{_size_table(report)}
<h2>Before and after adoption</h2>
{_before_after(report)}
<h2>Reverted PRs</h2>
{_reverted(report)}
{_inside(report)}
<h2>Notes</h2>
{_notes(report)}
</main>
</body>
</html>
"""


def _overall(prs: list[Merge], uses_dmx: bool) -> float | None:
    return summarize(
        [m.review_hours for m in prs if m.uses_dmx is uses_dmx and m.review_hours is not None]
    ).p50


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
            ]
        )
    return buffer.getvalue()


# ---------------------------------------------------------------------------
# Inside dmx tickets (GH-176)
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
)


def _share(value: float | None) -> str:
    return "—" if value is None else f"{value:.0%}"


def _table(headers: list[str], rows: list[list[str]]) -> str:
    head = "".join(f"<th>{h}</th>" for h in headers)
    body = "".join("<tr>" + "".join(f"<td>{c}</td>" for c in row) + "</tr>" for row in rows)
    return (
        f'<div class="wrap"><table><thead><tr>{head}</tr></thead>'
        f"<tbody>{body}</tbody></table></div>"
    )


def _muted(text: str) -> str:
    return f'<p class="muted">{text}</p>'


def _inside(report: Report) -> str:
    section = report.inside
    parts = ["<h2>Inside dmx tickets</h2>"]
    if section is None or not section.tickets:
        parts.append(_muted("No dmx ticket reached its ready moment in this window."))
        notes = section.notes() if section else []
        if notes:
            parts.append("<ul>" + "".join(f"<li>{_text(n)}</li>" for n in notes) + "</ul>")
        return "\n".join(parts)
    tickets = section.tickets
    first_pass = section.first_pass()
    passed = sum(c.passed for c in first_pass)
    total = sum(c.total for c in first_pass)
    changes = section.changes_after_ready()
    btr = section.build_to_ready()
    approval = section.approval_wait()
    stops = section.unplanned_per_ticket()
    count = len(tickets)
    parts.append(
        _muted(
            f"{count} ticket{'' if count == 1 else 's'} reached their ready moment in this "
            "window. Times run from each ticket's first build run to its ready moment."
        )
    )
    tiles = [
        _tile(
            "Build to ready, p50",
            _hours(btr.p50),
            f"guardrail: changes after ready, p50 {changes.p50:g} lines"
            if changes.n and changes.p50 is not None
            else "guardrail: reverts, above",
        ),
        _tile(
            "Agent working share",
            _share(section.agent_share()),
            f"guardrail: {stops:.1f} unplanned stops a ticket" if stops is not None else "",
        ),
        _tile(
            "Unplanned stops a ticket",
            "—" if stops is None else f"{stops:.1f}",
            f"guardrail: first-pass yield {passed / total:.0%}" if total else "",
        ),
        _tile(
            "Approval wait, p50",
            _hours(approval.p50),
            f"{approval.n} approvals · guardrail: changes after ready",
        ),
    ]
    parts.append(f'<div class="tiles">{"".join(tiles)}</div>')
    parts.append(
        "<ul>"
        "<li>Waiting on a person isn't idle time: it often covers reviewing or fixing code.</li>"
        "<li>Agent working time can include short questions to the developer in chat.</li>"
        f"<li>A gap of more than {section.stall_minutes:g} minutes between dmx calls counts "
        f"as stalled beyond that point, and a wait longer than {section.park_hours:g} hours "
        "as parked.</li></ul>"
    )

    totals = section.totals()
    overall = sum(totals.values()) or 1.0
    parts.append("<h3>Where the time went</h3>")
    time_rows = [
        [_e(name), _hours(hours), f"{hours / overall:.0%}"]
        for name, hours in sorted(totals.items(), key=lambda kv: -kv[1])
        if hours > 0
    ]
    parts.append(
        _table(["Category", "Time", "Share"], time_rows)
        if time_rows
        else _muted("No ticket in this window was recorded with a timeline.")
    )

    sized, coarse = section.build_to_ready_by_size()
    parts.append("<h3>Build to ready, by size</h3>")
    if coarse:
        parts.append(_muted("Sparse size buckets are merged into wider ones."))
    parts.append(
        _table(["Size", "Build to ready"], [[_e(b), _summary(v)] for b, v in sized])
        if sized
        else _muted("No ticket could be matched to its PR.")
    )

    parts.append("<h3>First-pass yield by check</h3>")
    parts.append(
        _table(
            ["Check", "Passed first time"],
            [[_e(c.name), f"{c.passed} of {c.total} ({c.rate:.0%})"] for c in first_pass],
        )
        if first_pass
        else _muted("No first evaluations recorded.")
    )

    reworked, rounds = section.rework()
    parts.append("<h3>Rework</h3>")
    parts.append(f"<p>{reworked} of {count} tickets needed rework. Rounds: {_counts(rounds)}.</p>")

    parts.append("<h3>Spec conformance, self-assessed</h3>")
    parts.append(
        _muted("From each ticket's final validation report, written by the agent that did it.")
    )
    parts.append(
        _table(
            ["Verdict", "Tickets"],
            [[_e(label), str(n)] for label, n in sorted(section.conformance().items())],
        )
    )

    parts.append("<h3>Changes after ready</h3>")
    parts.append(f"<p>{_counts(changes, unit='lines')}</p>")
    parts.append("<h3>Validation time</h3>")
    parts.append(f"<p>{_summary(section.validation_time())}</p>")

    parts.append("<h3>Tickets</h3>")
    parts.append(
        _table(
            ["Job", "Ready", "Build to ready", "Working", "Waiting", "Stops", "Rework"]
            + ["Conformance"],
            [
                [
                    _e(t.job_id),
                    _date(t.ready),
                    _hours(t.build_to_ready),
                    _hours(t.working),
                    _hours(sum(t.waiting.values())),
                    str(t.unplanned_stops),
                    str(t.rework_rounds),
                    _e(t.conformance or "—"),
                ]
                for t in tickets
            ],
        )
    )
    notes = section.notes()
    if notes:
        parts.append("<ul>" + "".join(f"<li>{_text(n)}</li>" for n in notes) + "</ul>")
    return "\n".join(parts)


def _counts(summary: Summary, *, unit: str = "") -> str:
    """A summary of counts rather than hours."""
    if summary.n == 0:
        return "none recorded"
    suffix = f" {unit}" if unit else ""
    parts = [f"p50 {summary.p50:g}{suffix}"]
    if summary.p85 is not None:
        parts.append(f"p85 {summary.p85:g}{suffix}")
    parts.append(f"N {summary.n}")
    return " · ".join(parts)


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
