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

__all__ = ["REPORTS_DIR", "render_csv", "render_html", "write_report"]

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


def write_report(
    report: Report,
    root: Path,
    *,
    out: Path | None = None,
    csv_path: Path | None = None,
    today: datetime | None = None,
) -> tuple[Path, Path]:
    """Write the HTML and CSV, by default to ``.dmx/reports/``. Returns both paths."""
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
    return html_path, csv_file
