"""``dmx report``: PRs that used dmx, compared with those that didn't (GH-174)."""

from __future__ import annotations

import os
import subprocess
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest
from click.testing import CliRunner

from dmx.cli import main
from dmx.report import build_report, write_report
from dmx.report.history import (
    EXCLUDED_BOT,
    EXCLUDED_BRANCH_MERGE,
    EXCLUDED_NO_PR,
    EXCLUDED_NOT_FOUND,
    GitHubPull,
    MergedPull,
)
from dmx.report.render import render_csv, render_html
from dmx.report.stats import (
    MIN_N_P85,
    coarse_bucket,
    percentile,
    size_bucket,
    summarize,
)

if TYPE_CHECKING:
    from pathlib import Path

    from dmx.report.compare import Report

UNTIL = datetime(2026, 6, 30, tzinfo=UTC)
SINCE = datetime(2025, 12, 1, tzinfo=UTC)


def _git(root: Path, *args: str, when: str | None = None, author: str = "Dev") -> str:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": author,
        "GIT_AUTHOR_EMAIL": "dev@example.com",
        "GIT_COMMITTER_NAME": author,
        "GIT_COMMITTER_EMAIL": "dev@example.com",
    }
    if when:
        env["GIT_AUTHOR_DATE"] = env["GIT_COMMITTER_DATE"] = when
    return subprocess.run(
        ["git", "-C", str(root), *args], check=True, capture_output=True, text=True, env=env
    ).stdout.strip()


def _write(root: Path, path: str, lines: int) -> None:
    target = root / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("".join(f"line {i}\n" for i in range(lines)), encoding="utf-8")


def _commit(root: Path, subject: str, when: str, *, author: str = "Dev", body: str = "") -> str:
    _git(root, "add", "-A")
    message = f"{subject}\n\n{body}" if body else subject
    _git(root, "commit", "-q", "--allow-empty", "-m", message, when=when, author=author)
    return _git(root, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path: Path) -> dict[str, str]:
    """A repo with a known history. Returns the merge SHAs by name."""
    root = tmp_path
    _git(root, "init", "-q", "-b", "main")
    _git(root, "remote", "add", "origin", "https://github.com/acme/app.git")
    _write(root, ".dmx/config.md", 0)
    (root / ".dmx/config.md").write_text(
        'branch_base: main\nbranch_base_alternates: ["release/*"]\n', encoding="utf-8"
    )
    _commit(root, "Initial", "2025-11-01T10:00:00Z")
    _git(root, "branch", "release/1.0")
    shas: dict[str, str] = {}

    _write(root, "src/a.py", 5)
    shas["plain"] = _commit(root, "Add a (#1)", "2026-01-10T10:00:00Z")

    _write(root, "src/b.py", 50)
    _write(root, ".dmx/jobs/GH-2/spec.md", 3)
    _write(root, ".dmx/jobs/GH-2/dev-t1.json", 40)
    shas["dmx"] = _commit(root, "Add b (#2)", "2026-02-10T10:00:00Z")

    (root / ".dmx/jobs/GH-2/spec.md").unlink()
    (root / ".dmx/jobs/GH-2/dev-t1.json").unlink()
    _write(root, "src/c.py", 3)
    shas["prune"] = _commit(root, "Release prep (#3)", "2026-03-10T10:00:00Z")

    _write(root, "requirements.txt", 2)
    shas["bot"] = _commit(root, "Bump deps (#4)", "2026-03-11T10:00:00Z", author="dependabot[bot]")

    _write(root, "README.md", 1)
    shas["direct"] = _commit(root, "Fix typo", "2026-03-12T10:00:00Z")

    (root / "src/a.py").unlink()
    shas["revert"] = _commit(
        root,
        'Revert "Add a (#1)" (#5)',
        "2026-03-13T10:00:00Z",
        body=f"This reverts commit {shas['plain']}.",
    )

    _git(root, "checkout", "-q", "-b", "feature")
    _write(root, "src/d.py", 200)
    _commit(root, "Add d", "2026-04-01T10:00:00Z")
    _git(root, "checkout", "-q", "main")
    _git(
        root,
        "merge",
        "-q",
        "--no-ff",
        "feature",
        "-m",
        "Merge pull request #6 from acme/feature",
        when="2026-04-02T10:00:00Z",
    )
    shas["merge"] = _git(root, "rev-parse", "HEAD")

    _git(root, "checkout", "-q", "release/1.0")
    _write(root, "src/hotfix.py", 4)
    _commit(root, "Hotfix on the release line", "2026-04-10T10:00:00Z")
    _git(root, "checkout", "-q", "main")
    _git(
        root,
        "merge",
        "-q",
        "--no-ff",
        "release/1.0",
        "-m",
        "Merge pull request #7 from acme/release/1.0",
        when="2026-04-11T10:00:00Z",
    )
    shas["backmerge"] = _git(root, "rev-parse", "HEAD")
    return shas


_MERGED_AT = {
    1: datetime(2026, 1, 10, 10, tzinfo=UTC),
    2: datetime(2026, 2, 10, 10, tzinfo=UTC),
    3: datetime(2026, 3, 10, 10, tzinfo=UTC),
    4: datetime(2026, 3, 11, 10, tzinfo=UTC),
    5: datetime(2026, 3, 13, 10, tzinfo=UTC),
    6: datetime(2026, 4, 2, 10, tzinfo=UTC),
    7: datetime(2026, 4, 11, 10, tzinfo=UTC),
}


def _fetcher(hours: dict[int, float], missing: tuple[int, ...] = ()):  # type: ignore[no-untyped-def]
    """GitHub stand-in: each PR merged when its commit did, opened *hours* before."""

    def fetch(
        owner: str, name: str, numbers: list[int]
    ) -> tuple[dict[int, GitHubPull], str | None]:
        assert (owner, name) == ("acme", "app")
        pulls = {}
        for number in numbers:
            if number in missing:
                continue
            merged = _MERGED_AT[number]
            pulls[number] = GitHubPull(
                number=number,
                created_at=merged - timedelta(hours=hours.get(number, 1.0)),
                merged_at=merged,
                head_ref="release/1.0" if number == 7 else "feature",
                author_is_bot=False,
            )
        return pulls, None

    return fetch


def _no_listed(owner: str, name: str, base: str, since: datetime):  # type: ignore[no-untyped-def]
    return [], None


def _build(root: Path, fetch=None, listed=_no_listed) -> Report:  # type: ignore[no-untyped-def]
    return build_report(root, since=SINCE, until=UNTIL, fetch_pulls=fetch, list_pulls=listed)


class TestOldLayout:
    """Before dmx 0.6 a ticket's spec lived at `.dmx/spec.md`, not in a job folder."""

    @pytest.fixture
    def old_repo(self, tmp_path: Path) -> dict[int, str]:
        root = tmp_path
        _git(root, "init", "-q", "-b", "main")
        (root / ".dmx").mkdir()
        (root / ".dmx/config.md").write_text("branch_base: main\n", encoding="utf-8")
        _commit(root, "Initial", "2026-01-01T10:00:00Z")
        shas: dict[int, str] = {}
        steps = (
            (1, "added", "a"),  # adds .dmx/spec.md
            (2, "changed", "b"),  # changes it
            (3, "deleted", "c"),  # removes it: cleanup, not dmx use
            (4, "untouched", "d"),  # no .dmx change
        )
        for number, action, name in steps:
            spec = root / ".dmx/spec.md"
            if action == "added":
                _write(root, ".dmx/spec.md", 3)
            elif action == "changed":
                _write(root, ".dmx/spec.md", 5)
            elif action == "deleted":
                spec.unlink()
            _write(root, f"src/{name}.py", 4)
            shas[number] = _commit(root, f"Add {name} (#{number})", f"2026-01-1{number}T10:00:00Z")
        return shas

    def test_a_pr_that_added_or_changed_the_old_spec_used_dmx(
        self, tmp_path: Path, old_repo: dict[int, str]
    ) -> None:
        report = _build(tmp_path)
        prs = {m.pr_number: m for m in report.prs}
        assert [n for n in sorted(prs) if prs[n].uses_dmx] == [1, 2]
        assert all(prs[n].old_layout and prs[n].dmx_folders == [] for n in (1, 2))
        assert not prs[3].old_layout and not prs[4].old_layout

    def test_the_page_says_how_many(self, tmp_path: Path, old_repo: dict[int, str]) -> None:
        page = render_html(_build(tmp_path), UNTIL)
        assert "2 PRs used dmx through <code>.dmx/spec.md</code>" in page


class TestFastForwardedIntegrationBranch:
    """`staging` fast-forwarded to `main` after each release hides its PRs' merges."""

    @pytest.fixture
    def ff_repo(self, tmp_path: Path) -> dict[str, str]:
        root = tmp_path
        _git(root, "init", "-q", "-b", "main")
        _git(root, "remote", "add", "origin", "https://github.com/acme/app.git")
        (root / ".dmx").mkdir()
        (root / ".dmx/config.md").write_text(
            "branch_base: staging\nproduction_branch: main\n", encoding="utf-8"
        )
        _commit(root, "Initial", "2026-01-01T10:00:00Z")
        _git(root, "checkout", "-q", "-b", "staging")
        shas: dict[str, str] = {}
        for number, name, lines, dmx in ((1, "f1", 40, True), (2, "f2", 5, False)):
            _git(root, "checkout", "-q", "-b", name, "staging")
            _write(root, f"src/{name}.py", lines)
            if dmx:
                _write(root, ".dmx/jobs/GH-1/spec.md", 3)
            _commit(root, f"Work on {name}", f"2026-02-0{number}T10:00:00Z")
            _git(root, "checkout", "-q", "staging")
            _git(
                root,
                "merge",
                "-q",
                "--no-ff",
                name,
                "-m",
                f"Merge pull request #{number} from acme/{name}",
                when=f"2026-02-0{number}T12:00:00Z",
            )
            shas[name] = _git(root, "rev-parse", "HEAD")
        _git(root, "checkout", "-q", "main")
        _git(
            root,
            "merge",
            "-q",
            "--no-ff",
            "staging",
            "-m",
            "Merge pull request #3 from acme/staging",
            when="2026-02-10T12:00:00Z",
        )
        shas["release"] = _git(root, "rev-parse", "HEAD")
        _git(root, "checkout", "-q", "staging")
        _git(root, "merge", "-q", "--ff-only", "main")
        return shas

    @staticmethod
    def _fetch(owner: str, name: str, numbers: list[int]):  # type: ignore[no-untyped-def]
        heads = {1: "f1", 2: "f2", 3: "staging"}
        return {
            n: GitHubPull(
                number=n,
                created_at=datetime(2026, 2, n, 8, tzinfo=UTC),
                merged_at=datetime(2026, 2, n if n < 3 else 10, 12, tzinfo=UTC),
                head_ref=heads[n],
                author_is_bot=False,
            )
            for n in numbers
        }, None

    def test_first_parent_alone_finds_only_the_release(
        self, tmp_path: Path, ff_repo: dict[str, str]
    ) -> None:
        report = _build(tmp_path, self._fetch)
        assert [m.sha for m in report.merges] == [ff_repo["release"]]
        assert report.prs == []

    def test_listed_pulls_add_the_hidden_merges(
        self, tmp_path: Path, ff_repo: dict[str, str]
    ) -> None:
        def listed(owner: str, name: str, base: str, since: datetime):  # type: ignore[no-untyped-def]
            assert (owner, name, base) == ("acme", "app", "staging")
            pulls, _ = self._fetch(owner, name, [1, 2])
            return [MergedPull(pulls[1], ff_repo["f1"]), MergedPull(pulls[2], ff_repo["f2"])], None

        report = _build(tmp_path, self._fetch, listed)
        prs = {m.pr_number: m for m in report.prs}
        assert sorted(prs) == [1, 2]
        assert prs[1].uses_dmx and prs[1].lines == 40
        assert not prs[2].uses_dmx and prs[2].lines == 5
        assert prs[1].review_hours == pytest.approx(4.0)
        release = next(m for m in report.merges if m.sha == ff_repo["release"])
        assert release.excluded == EXCLUDED_BRANCH_MERGE

    def test_a_merge_commit_missing_locally_is_noted(
        self, tmp_path: Path, ff_repo: dict[str, str]
    ) -> None:
        def listed(owner: str, name: str, base: str, since: datetime):  # type: ignore[no-untyped-def]
            pulls, _ = self._fetch(owner, name, [1])
            return [MergedPull(pulls[1], "0" * 40)], None

        report = _build(tmp_path, self._fetch, listed)
        assert report.prs == []
        assert any("aren't in local history" in n for n in report.notes)


def _by_sha(report: Report) -> dict[str, object]:
    return {m.sha: m for m in report.merges}


# ---------------------------------------------------------------------------
# Reading history
# ---------------------------------------------------------------------------


class TestHistory:
    def test_classifies_each_merge(self, tmp_path: Path, repo: dict[str, str]) -> None:
        report = _build(tmp_path)
        merges = _by_sha(report)
        dmx = merges[repo["dmx"]]
        assert dmx.uses_dmx and dmx.excluded is None  # type: ignore[attr-defined]
        assert dmx.lines == 50 and dmx.size == "S"  # type: ignore[attr-defined]
        assert not merges[repo["plain"]].uses_dmx  # type: ignore[attr-defined]
        assert merges[repo["bot"]].excluded == EXCLUDED_BOT  # type: ignore[attr-defined]
        assert merges[repo["direct"]].excluded == EXCLUDED_NO_PR  # type: ignore[attr-defined]
        assert merges[repo["merge"]].excluded is None  # type: ignore[attr-defined]
        assert merges[repo["merge"]].lines == 200  # type: ignore[attr-defined]
        backmerge = merges[repo["backmerge"]]
        assert backmerge.excluded == EXCLUDED_BRANCH_MERGE  # type: ignore[attr-defined]

    def test_lock_and_generated_files_are_left_out_of_size(self, tmp_path: Path) -> None:
        """Regenerating a lock file or generated code doesn't make a small PR big (GH-184)."""
        root = tmp_path
        _git(root, "init", "-q", "-b", "main")
        (root / ".dmx").mkdir()
        (root / ".dmx/config.md").write_text("branch_base: main\n", encoding="utf-8")
        _commit(root, "Initial", "2026-01-01T10:00:00Z")
        (root / ".gitattributes").write_text("gen/** linguist-generated\n", encoding="utf-8")
        _write(root, "src/x.py", 5)
        _write(root, "uv.lock", 500)
        _write(root, "web/package-lock.json", 300)
        _write(root, "gen/api_pb2.py", 400)
        sha = _commit(root, "Add x (#1)", "2026-01-10T10:00:00Z")
        merge = _by_sha(_build(root))[sha]
        # src/x.py and .gitattributes; the generated file is marked in the same PR.
        assert (merge.lines, merge.files) == (6, 2)  # type: ignore[attr-defined]
        assert merge.size == "XS"  # type: ignore[attr-defined]

    def test_pruning_alone_is_not_using_dmx(self, tmp_path: Path, repo: dict[str, str]) -> None:
        prune = _by_sha(_build(tmp_path))[repo["prune"]]
        assert not prune.uses_dmx  # type: ignore[attr-defined]
        assert prune.lines == 3  # type: ignore[attr-defined]

    def test_a_revert_marks_the_reverted_pr(self, tmp_path: Path, repo: dict[str, str]) -> None:
        merges = _by_sha(_build(tmp_path))
        assert merges[repo["plain"]].reverted  # type: ignore[attr-defined]
        assert not merges[repo["dmx"]].reverted  # type: ignore[attr-defined]

    def test_release_branch_is_an_integration_branch(
        self, tmp_path: Path, repo: dict[str, str]
    ) -> None:
        assert _build(tmp_path).branches == ["main", "release/1.0"]

    def test_github_adds_review_time(self, tmp_path: Path, repo: dict[str, str]) -> None:
        report = _build(tmp_path, _fetcher({2: 3.0, 1: 10.0}))
        merges = _by_sha(report)
        assert merges[repo["dmx"]].review_hours == pytest.approx(3.0)  # type: ignore[attr-defined]
        assert report.has_review_times
        assert report.github is None

    def test_a_number_github_doesnt_know_is_excluded(
        self, tmp_path: Path, repo: dict[str, str]
    ) -> None:
        merges = _by_sha(_build(tmp_path, _fetcher({}, missing=(1,))))
        assert merges[repo["plain"]].excluded == EXCLUDED_NOT_FOUND  # type: ignore[attr-defined]

    def test_without_github(self, tmp_path: Path, repo: dict[str, str]) -> None:
        report = _build(tmp_path)
        assert report.github == "skipped"
        assert not report.has_review_times
        assert "No review times: the report has no GitHub data." in render_html(report, UNTIL)


# ---------------------------------------------------------------------------
# Comparisons
# ---------------------------------------------------------------------------


class TestCompare:
    def test_adoption(self, tmp_path: Path, repo: dict[str, str]) -> None:
        report = _build(tmp_path)
        counted = {m.pr_number for m in report.prs}
        assert counted == {1, 2, 3, 5, 6}
        assert report.adoption_rate == pytest.approx(1 / 5)
        assert report.adoption_at == datetime(2026, 2, 10, 10, tzinfo=UTC)
        assert report.before is not None and report.before.prs == 1
        assert report.after is not None and report.after.prs == 4

    def test_months(self, tmp_path: Path, repo: dict[str, str]) -> None:
        months = {row.month: (row.total, row.dmx) for row in _build(tmp_path).months}
        assert months == {
            "2026-01": (1, 0),
            "2026-02": (1, 1),
            "2026-03": (2, 0),
            "2026-04": (1, 0),
        }

    def test_like_for_like_needs_months_with_both(
        self, tmp_path: Path, repo: dict[str, str]
    ) -> None:
        report = _build(tmp_path, _fetcher({}))
        assert report.by_size == []
        assert "No month in the window had both" in render_html(report, UNTIL)


# ---------------------------------------------------------------------------
# Statistics
# ---------------------------------------------------------------------------


class TestStats:
    def test_percentile(self) -> None:
        assert percentile([1, 2, 3, 4], 50) == pytest.approx(2.5)
        assert percentile([5], 85) == 5

    def test_no_p85_below_the_minimum(self) -> None:
        small = summarize([1.0, 2.0, 3.0])
        assert small.p85 is None and small.points == [1.0, 2.0, 3.0]
        big = summarize([float(i) for i in range(MIN_N_P85)])
        assert big.p85 is not None and big.points == []

    def test_size_buckets(self) -> None:
        assert [size_bucket(n) for n in (0, 10, 11, 100, 101, 1000, 1001)] == [
            "XS",
            "XS",
            "S",
            "S",
            "M",
            "L",
            "XL",
        ]
        assert coarse_bucket("S") == "XS–S"


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------


class TestOutput:
    def test_files_go_to_an_ignored_folder(self, tmp_path: Path, repo: dict[str, str]) -> None:
        html_path, csv_path, _tickets = write_report(
            _build(tmp_path), tmp_path, today=datetime(2026, 6, 30, 12, tzinfo=UTC)
        )
        assert html_path == tmp_path / ".dmx/reports/dmx-report-2026-06-30.html"
        assert csv_path.is_file()
        _git(tmp_path, "add", ".dmx/")
        staged = _git(tmp_path, "diff", "--cached", "--name-only")
        assert "reports" not in staged

    def test_output_is_reproducible(self, tmp_path: Path, repo: dict[str, str]) -> None:
        first = _build(tmp_path, _fetcher({2: 3.0}))
        second = _build(tmp_path, _fetcher({2: 3.0}))
        assert render_csv(first) == render_csv(second)
        assert render_html(first, UNTIL) == render_html(second, UNTIL)

    def test_csv_has_a_row_per_merge(self, tmp_path: Path, repo: dict[str, str]) -> None:
        report = _build(tmp_path)
        rows = render_csv(report).splitlines()
        assert rows[0].startswith("base,merge_sha,pr_number")
        assert len(rows) == len(report.merges) + 1

    def test_html_is_self_contained(self, tmp_path: Path, repo: dict[str, str]) -> None:
        page = render_html(_build(tmp_path, _fetcher({})), UNTIL)
        assert "<script" not in page
        assert "http" not in page.split("<main>", 1)[0]

    def test_html_shows_data_without_interpreting_it(
        self, tmp_path: Path, repo: dict[str, str]
    ) -> None:
        page = render_html(_build(tmp_path, _fetcher({})), UNTIL)
        assert "PRs, dmx and others" in page
        for narration in ("What this shows", "consistent with", "proof", "isn't idle time"):
            assert narration not in page
        assert "values:" not in page  # every value is in the CSVs instead

    def test_durations_scale(self) -> None:
        from dmx.report.render import _hours  # noqa: PLC0415

        assert [_hours(v) for v in (30 / 3600, 0.5, 5, 72)] == ["30 s", "30 min", "5.0 h", "3.0 d"]


def test_cli(tmp_path: Path, repo: dict[str, str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("dmx.report.history.shutil.which", lambda _name: None)
    out = tmp_path / "out" / "r.html"
    result = CliRunner().invoke(
        main,
        [
            "report",
            "--workspace-root",
            str(tmp_path),
            "--since",
            "2025-12-01",
            "--until",
            "2026-06-30",
            "--out",
            str(out),
            "--csv",
            str(tmp_path / "out" / "r.csv"),
        ],
    )
    assert result.exit_code == 0, result.output
    assert "5 PRs counted, 20% used dmx." in result.output
    assert "`gh` isn't installed" in result.output
    assert out.is_file()
