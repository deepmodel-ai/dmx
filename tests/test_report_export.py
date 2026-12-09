"""``dmx report --export otlp``: the committed record sent to OpenTelemetry (GH-178)."""

from __future__ import annotations

import json
from collections import Counter
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import pytest
from click.testing import CliRunner
from opentelemetry.sdk.logs import LoggerProvider
from opentelemetry.sdk.logs.export import (
    InMemoryLogRecordExporter,
    LogRecordExportResult,
    SimpleLogRecordProcessor,
)

from dmx import telemetry
from dmx.cli import main
from dmx.loop_state import write_initial_state, write_state
from dmx.report import build_report
from dmx.report.export import EVENT_PR, EVENT_TICKET, build_records, export_otlp
from tests.test_report_tickets import UNTIL, _git, repo  # noqa: F401

if TYPE_CHECKING:
    from pathlib import Path

SINCE = datetime(2026, 1, 1, tzinfo=UTC)


def _report(root: Path, since: datetime = SINCE) -> Any:
    return build_report(root, since=since, until=UNTIL, fetch_pulls=None, fetch_changes=None)


def _by_kind(records: list[tuple[str, int | None, dict[str, Any]]]) -> dict[str, list[Any]]:
    out: dict[str, list[Any]] = {}
    for name, _ts, attributes in records:
        out.setdefault(name, []).append(attributes)
    return out


def _key(name: str, attributes: dict[str, Any]) -> str:
    """The key a store removes duplicates by."""
    if name == telemetry.EVENT_TRANSITION:
        return attributes["dmx.id"]
    if name == telemetry.EVENT_RUN:
        return attributes["dmx.task_id"]
    if name == EVENT_TICKET:
        return attributes["dmx.ticket_key"]
    return f"{attributes['vcs.repository.url']}#{attributes['dmx.pr_number']}"


# ---------------------------------------------------------------------------
# What's sent
# ---------------------------------------------------------------------------


def test_every_committed_entry_run_ticket_and_pr(repo: Path) -> None:  # noqa: F811
    report = _report(repo)
    kinds = _by_kind(build_records(report, "github.com/acme/app"))

    committed = [e["id"] for t in report.loop_history for r in t.runs for e in r.timeline]
    assert sorted(a["dmx.id"] for a in kinds[telemetry.EVENT_TRANSITION]) == sorted(committed)
    assert {a["dmx.ticket_uuid"] for a in kinds[telemetry.EVENT_TRANSITION]} == {"u-7"}

    runs = {a["dmx.task_id"]: a for a in kinds[telemetry.EVENT_RUN]}
    assert set(runs) == {"s1", "d1", "v1", "r1"}
    assert runs["d1"]["dmx.gaps_min"] == [40.0]
    assert runs["r1"]["dmx.status"] == "complete"

    [ticket] = kinds[EVENT_TICKET]
    assert ticket["dmx.ticket_key"] == "u-7"
    assert ticket["dmx.pr_number"] == 7
    assert ticket["dmx.size"] == "S"
    assert ticket["dmx.ready_sha"] == "abc123"
    assert ticket["dmx.build_start_at"] < ticket["dmx.ready_at"]
    assert (ticket["dmx.first_pass_checks"], ticket["dmx.first_pass_passed"]) == (2, 1)
    assert ticket["dmx.conformance"] == "partial"

    prs = kinds[EVENT_PR]
    assert sorted(a["dmx.pr_number"] for a in prs) == sorted(
        m.pr_number for m in report.prs if m.pr_number
    )
    seven = next(a for a in prs if a["dmx.pr_number"] == 7)
    assert seven["dmx.uses_dmx"] is True
    assert seven["vcs.repository.url"] == "github.com/acme/app"


def test_no_titles_or_authors(repo: Path) -> None:  # noqa: F811
    records = build_records(_report(repo), "github.com/acme/app")
    flat = json.dumps([attributes for _n, _t, attributes in records])
    for private in ("Add x", "Release", "Dev", "dev@example.com", str(repo)):
        assert private not in flat


def test_only_entries_in_the_window(repo: Path) -> None:  # noqa: F811
    report = _report(repo, since=datetime(2026, 3, 2, 12, tzinfo=UTC))
    kinds = _by_kind(build_records(report, None))
    # The story runs from 09:00 to 15:00 on 2 March: only what's after noon.
    assert {a["dmx.task_id"] for a in kinds[telemetry.EVENT_RUN]} == {"d1", "v1", "r1"}
    assert all(a["dmx.task_id"] != "s1" for a in kinds.get(telemetry.EVENT_TRANSITION, []))


# ---------------------------------------------------------------------------
# Same records as live telemetry
# ---------------------------------------------------------------------------


@pytest.fixture
def live_exported() -> Any:
    exporter = InMemoryLogRecordExporter()
    provider = LoggerProvider(shutdown_on_exit=False)
    provider.add_log_record_processor(SimpleLogRecordProcessor(exporter))
    telemetry._reset_for_tests(provider.get_logger("dmx"))
    yield exporter
    telemetry._reset_for_tests()


def test_records_match_live_telemetry(tmp_path: Path, live_exported: Any) -> None:
    root = tmp_path
    _git(root, "init", "-q", "-b", "main")
    _git(root, "remote", "add", "origin", "git@github.com:acme/app.git")
    telemetry.repository_url.cache_clear()
    (root / ".dmx").mkdir()
    (root / ".dmx/config.md").write_text("branch_base: main\ntelemetry: live\n", encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "Initial", when="2026-03-01T10:00:00Z")

    job = root / ".dmx/jobs/GH-3"
    job.mkdir(parents=True)
    (job / "ticket.json").write_text('{"ticket_uuid": "u-3"}', encoding="utf-8")
    (job / "spec.md").write_text(
        "---\nticket: GH-3\ncomponents: [ledger]\n---\n# Spec\n", encoding="utf-8"
    )
    state = {"status": "running", "segment": "build", "client": "cursor"}
    write_initial_state(root, "dev", "GH-3", "t-3", ["implement"], state)
    write_state(root, "GH-3", "dev", "t-3", {"status": "paused"}, reason="approval")
    write_state(root, "GH-3", "dev", "t-3", {"status": "complete", "outcome": "success"})
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "Ticket 3 (#3)", when="2026-12-01T10:00:00Z")

    live: dict[tuple[str, str], dict[str, Any]] = {}
    for data in live_exported.get_finished_logs():
        record = data.log_record
        # The SDK keeps sequences as tuples; the export builds lists.
        attributes = {
            k: list(v) if isinstance(v, tuple) else v for k, v in (record.attributes or {}).items()
        }
        live[(record.event_name, _key(record.event_name, attributes))] = attributes

    report = build_report(
        root,
        since=datetime(2026, 11, 1, tzinfo=UTC),
        until=datetime.now(UTC),
        fetch_pulls=None,
        fetch_changes=None,
    )
    exported = {
        (name, _key(name, attributes)): attributes
        for name, _ts, attributes in build_records(report, telemetry.repository_url(root))
        if name in {telemetry.EVENT_TRANSITION, telemetry.EVENT_RUN}
    }
    assert len(exported) == 4  # three transitions and the run
    assert all(a["dmx.components"] == ["ledger"] for a in exported.values())
    for key, attributes in exported.items():
        assert attributes == live[key], key


# ---------------------------------------------------------------------------
# Sending
# ---------------------------------------------------------------------------


def test_exporting_twice_sends_the_same_keys(repo: Path) -> None:  # noqa: F811
    report = _report(repo)

    def keys() -> Counter[tuple[str, str]]:
        exporter = InMemoryLogRecordExporter()
        result = export_otlp(report, repo, exporter=exporter)
        assert (result.delivered, result.failed) == (result.total, 0)
        sent = [d.log_record for d in exporter.get_finished_logs()]
        assert len(sent) == result.total
        return Counter((r.event_name, _key(r.event_name, dict(r.attributes or {}))) for r in sent)

    first = keys()
    assert max(first.values()) == 1  # every record has its own key
    assert keys() == first


class _Failing(InMemoryLogRecordExporter):
    def export(self, batch: Any) -> LogRecordExportResult:
        return LogRecordExportResult.FAILURE


def test_undelivered_records_are_counted(repo: Path) -> None:  # noqa: F811
    result = export_otlp(_report(repo), repo, exporter=_Failing())
    assert result.total > 0
    assert (result.delivered, result.failed) == (0, result.total)


def _invoke_export(root: Path) -> Any:
    return CliRunner().invoke(
        main,
        [
            "report",
            "--export",
            "otlp",
            "--since",
            "2026-01-01",
            "--until",
            "2026-06-30",
            "--workspace-root",
            str(root),
        ],
    )


def test_the_command_fails_when_records_are_lost(
    repo: Path,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import dmx.report.export as export  # noqa: PLC0415

    real = export.export_otlp
    monkeypatch.setattr(
        export, "export_otlp", lambda report, root: real(report, root, exporter=_Failing())
    )
    monkeypatch.setattr("dmx.report.history.shutil.which", lambda _name: None)  # no gh
    result = _invoke_export(repo)
    assert result.exit_code != 0
    assert "weren't delivered" in result.output


def test_the_command_needs_the_extra(
    repo: Path,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(telemetry, "sdk_available", lambda: False)
    monkeypatch.setattr("dmx.report.history.shutil.which", lambda _name: None)  # no gh
    result = _invoke_export(repo)
    assert result.exit_code != 0
    assert "otel extra" in result.output
