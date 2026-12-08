"""``dmx report``: how work moves, with and without dmx (GH-174).

The report compares PRs that used dmx with those that didn't, using the
same method for both, before and after a repo adopted dmx. It reads git
history and, when ``gh`` can reach GitHub, each PR's open and merge times.

- :mod:`dmx.report.history` reads merges, sizes and reverts from git, and
  PR details from GitHub.
- :mod:`dmx.report.stats` holds the percentile and sample-size rules.
- :mod:`dmx.report.compare` builds the comparisons.
- :mod:`dmx.report.render` writes the HTML and CSV.
"""

from __future__ import annotations

from dmx.report.compare import Report, build_report
from dmx.report.render import write_report

__all__ = ["Report", "build_report", "write_report"]
