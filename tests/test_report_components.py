"""dmx report and telemetry by component, for monorepos (GH-191)."""

from __future__ import annotations

import csv
import io
import json
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import pytest

from dmx.loop_history import loop_component, resolve_segment
from dmx.report import build_report
from dmx.report.export import EVENT_PR, EVENT_TICKET, build_records
from dmx.report.render import render_csv, render_html, render_tickets_csv
from tests.test_report import _commit, _git, _write
from tests.test_report_tickets import _run

if TYPE_CHECKING:
    from pathlib import Path

SINCE = datetime(2026, 1, 1, tzinfo=UTC)
UNTIL = datetime(2026, 6, 30, tzinfo=UTC)


def _component(root: Path, component_id: str, paths: list[str]) -> None:
    folder = root / ".dmx/components" / component_id
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "component.yaml").write_text(
        f"description: {component_id}\npaths: {json.dumps(paths)}\n", encoding="utf-8"
    )


@pytest.fixture
def mono(tmp_path: Path) -> dict[int, str]:
    """A monorepo whose components change over time. Returns merge SHAs by PR number."""
    root = tmp_path
    _git(root, "init", "-q", "-b", "main")
    (root / ".dmx").mkdir()
    (root / ".dmx/config.md").write_text("branch_base: main\n", encoding="utf-8")
    _component(root, "ledger", ["services/ledger/**"])
    _component(root, "payments", ["services/payments/**"])
    _commit(root, "Initial", "2026-02-01T10:00:00Z")
    shas: dict[int, str] = {}

    # 1: a dmx ticket in ledger. Its spec names the component.
    _write(root, "services/ledger/a.go", 10)
    job = root / ".dmx/jobs/GH-7"
    job.mkdir(parents=True)
    (job / "spec.md").write_text(
        "---\nticket: GH-7\ncomponents: [ledger]\n---\n# Spec\n", encoding="utf-8"
    )
    (job / "ticket.json").write_text('{"ticket_uuid": "u-7"}', encoding="utf-8")
    dev = _run("dev", "d1", [(30, "running", None), (90, "complete", None)], segment="build")
    release = _run("release", "r1", [(100, "running", None)], ready=(120, "abc"))
    (job / "dev-d1.json").write_text(json.dumps(dev), encoding="utf-8")
    (job / "release-r1.json").write_text(json.dumps(release), encoding="utf-8")
    shas[1] = _commit(root, "Ledger change (#1)", "2026-03-03T10:00:00Z")

    # 2: spans ledger and payments, without dmx.
    _write(root, "services/ledger/b.go", 4)
    _write(root, "services/payments/p.go", 4)
    shas[2] = _commit(root, "Both (#2)", "2026-03-04T10:00:00Z")

    # 3: adds the billing component and its first file in the same PR.
    _component(root, "billing", ["web/billing/**"])
    _write(root, "web/billing/x.ts", 6)
    shas[3] = _commit(root, "Billing (#3)", "2026-03-05T10:00:00Z")

    # 4: moves ledger's paths, then changes a file under the new path.
    _component(root, "ledger", ["ledger/**"])
    _write(root, "ledger/c.go", 3)
    shas[4] = _commit(root, "Move ledger (#4)", "2026-03-06T10:00:00Z")

    # 5: no component's files.
    _write(root, "docs/readme.md", 2)
    shas[5] = _commit(root, "Docs (#5)", "2026-03-07T10:00:00Z")
    return shas


def _report(root: Path, components: list[str] | None = None) -> Any:
    return build_report(
        root,
        since=SINCE,
        until=UNTIL,
        fetch_pulls=None,
        fetch_changes=None,
        components=components,
    )


class TestComponentsPerPR:
    def test_each_pr_gets_the_components_it_changed_as_of_its_merge(
        self, tmp_path: Path, mono: dict[int, str]
    ) -> None:
        prs = {m.pr_number: m.components for m in _report(tmp_path).prs}
        assert prs == {
            1: ["ledger"],
            2: ["ledger", "payments"],
            3: ["billing"],  # the component arrived in the same merge
            4: ["ledger"],  # matched with ledger's new paths
            5: [],
        }

    def test_the_whole_repo_report_counts_each_pr_once(
        self, tmp_path: Path, mono: dict[int, str]
    ) -> None:
        assert sorted(m.pr_number for m in _report(tmp_path).prs) == [1, 2, 3, 4, 5]

    def test_dmx_files_never_add_a_component(self, tmp_path: Path, mono: dict[int, str]) -> None:
        # PR #1 also changed .dmx/jobs/ and the component files in #3 and #4.
        prs = {m.pr_number: m for m in _report(tmp_path).prs}
        assert prs[1].components == ["ledger"]
        assert prs[1].uses_dmx


class TestFilter:
    @pytest.mark.parametrize(
        ("component", "expected"),
        [("ledger", [1, 2, 4]), ("payments", [2]), ("billing", [3])],
    )
    def test_prs_are_limited_to_the_component(
        self, tmp_path: Path, mono: dict[int, str], component: str, expected: list[int]
    ) -> None:
        report = _report(tmp_path, [component])
        assert sorted(m.pr_number for m in report.prs) == expected
        assert report.components == [component]

    def test_more_than_one_component(self, tmp_path: Path, mono: dict[int, str]) -> None:
        report = _report(tmp_path, ["payments", "billing"])
        assert sorted(m.pr_number for m in report.prs) == [2, 3]

    def test_tickets_follow_their_components(self, tmp_path: Path, mono: dict[int, str]) -> None:
        ledger = _report(tmp_path, ["ledger"]).inside
        assert ledger is not None
        assert [t.key for t in ledger.tickets] == ["u-7"]
        assert ledger.tickets[0].components == ["ledger"]
        payments = _report(tmp_path, ["payments"]).inside
        assert payments is not None
        assert payments.tickets == []

    def test_adoption_is_per_component(self, tmp_path: Path, mono: dict[int, str]) -> None:
        assert _report(tmp_path, ["ledger"]).adoption_rate == pytest.approx(1 / 3)
        assert _report(tmp_path, ["payments"]).adoption_rate == 0.0

    def test_an_unknown_component_is_refused(self, tmp_path: Path, mono: dict[int, str]) -> None:
        with pytest.raises(RuntimeError, match="Unknown component: ledgr"):
            _report(tmp_path, ["ledgr"])

    def test_a_repo_without_components_is_refused(self, tmp_path: Path) -> None:
        _git(tmp_path, "init", "-q", "-b", "main")
        (tmp_path / ".dmx").mkdir()
        (tmp_path / ".dmx/config.md").write_text("branch_base: main\n", encoding="utf-8")
        _commit(tmp_path, "Initial", "2026-02-01T10:00:00Z")
        with pytest.raises(RuntimeError, match="no components"):
            _report(tmp_path, ["ledger"])


class TestOutput:
    def test_the_page_names_the_components(self, tmp_path: Path, mono: dict[int, str]) -> None:
        page = render_html(_report(tmp_path, ["ledger"]), UNTIL)
        assert "components: ledger" in page
        assert "Limited to <code>ledger</code>" in page

    def test_csvs_have_a_components_column(self, tmp_path: Path, mono: dict[int, str]) -> None:
        report = _report(tmp_path)
        rows = {r["pr_number"]: r for r in csv.DictReader(io.StringIO(render_csv(report)))}
        assert rows["2"]["components"] == "ledger;payments"
        assert rows["5"]["components"] == ""
        tickets = list(csv.DictReader(io.StringIO(render_tickets_csv(report))))
        assert tickets[0]["components"] == "ledger"

    def test_exported_records_carry_components(self, tmp_path: Path, mono: dict[int, str]) -> None:
        records = build_records(_report(tmp_path), "github.com/acme/app")
        prs = {a["dmx.pr_number"]: a for name, _t, a in records if name == EVENT_PR}
        assert prs[2]["dmx.components"] == ["ledger", "payments"]
        assert "dmx.components" not in prs[5]
        [ticket] = [a for name, _t, a in records if name == EVENT_TICKET]
        assert ticket["dmx.components"] == ["ledger"]
        transitions = [a for name, _t, a in records if name == "dmx.transition"]
        assert transitions and all(a["dmx.components"] == ["ledger"] for a in transitions)


class TestComponentLoops:
    def test_a_component_loop_takes_its_bundled_namesake_segment(self) -> None:
        assert resolve_segment("ledger/spec", None) == "define"
        assert resolve_segment("ledger/backfill", None) == "build"
        assert resolve_segment("ledger/spec", "ready") == "ready"

    def test_its_component(self) -> None:
        assert loop_component("ledger/backfill") == "ledger"
        assert loop_component("dev") is None
