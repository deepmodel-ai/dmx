"""Live telemetry: loop history sent to OpenTelemetry as it happens (GH-177)."""

from __future__ import annotations

import json
import socket
import subprocess
import sys
import textwrap
import time
from typing import TYPE_CHECKING, Any

import pytest
from fastmcp import Client
from opentelemetry.sdk.logs import LoggerProvider
from opentelemetry.sdk.logs.export import InMemoryLogRecordExporter, SimpleLogRecordProcessor

from dmx import telemetry
from dmx.loop_history import note_activity
from dmx.loop_state import rename_job, write_initial_state, write_state
from dmx.server import create_app
from dmx.setup_check import check_setup
from tests.test_loop_history import workspace  # noqa: F401
from tests.test_rework import _active, _Session, _state

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

LIVE_CONFIG = "branch_base: main\n\n## Telemetry\n\ntelemetry: live\n"


@pytest.fixture
def exported() -> Iterator[InMemoryLogRecordExporter]:
    """Records sent, captured in memory instead of going to an endpoint."""
    exporter = InMemoryLogRecordExporter()
    provider = LoggerProvider(shutdown_on_exit=False)
    provider.add_log_record_processor(SimpleLogRecordProcessor(exporter))
    telemetry._reset_for_tests(provider.get_logger("dmx"))
    yield exporter
    telemetry._reset_for_tests()


def _records(exporter: InMemoryLogRecordExporter, event: str) -> list[dict[str, Any]]:
    out = []
    for data in exporter.get_finished_logs():
        record = data.log_record
        if record.event_name == event:
            out.append({**dict(record.attributes or {}), "_timestamp": record.timestamp})
    return out


def _live(root: Path) -> None:
    (root / ".dmx").mkdir(parents=True, exist_ok=True)
    (root / ".dmx" / "config.md").write_text(LIVE_CONFIG, encoding="utf-8")


def _git_with_origin(root: Path, url: str) -> None:
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run(["git", "-C", str(root), "remote", "add", "origin", url], check=True)
    telemetry.repository_url.cache_clear()


# ---------------------------------------------------------------------------
# Settings and attributes
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("git@github.com:acme/shop.git", "github.com/acme/shop"),
        ("https://github.com/acme/shop.git", "github.com/acme/shop"),
        ("https://x-access-token:secret@github.com/acme/shop", "github.com/acme/shop"),
        (
            "ssh://git@gitlab.example.com:2222/group/sub/repo.git",
            "gitlab.example.com/group/sub/repo",
        ),
        ("https://GitHub.com/acme/shop/", "github.com/acme/shop"),
        ("", None),
        ("/srv/git/shop.git", None),
    ],
)
def test_repository_url_is_normalized(url: str, expected: str | None) -> None:
    assert telemetry.normalize_repository_url(url) == expected


def test_the_setting_is_read_from_config(tmp_path: Path) -> None:
    assert telemetry.configured_mode(tmp_path) is None
    _live(tmp_path)
    assert telemetry.configured_mode(tmp_path) == "live"


def test_endpoint_follows_the_standard_variables(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_LOGS_ENDPOINT", raising=False)
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    assert telemetry.endpoint() == "http://localhost:4318/v1/logs"
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "https://otel.example.com/")
    assert telemetry.endpoint() == "https://otel.example.com/v1/logs"
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_LOGS_ENDPOINT", "https://logs.example.com/in")
    assert telemetry.endpoint() == "https://logs.example.com/in"


# ---------------------------------------------------------------------------
# Transitions
# ---------------------------------------------------------------------------


def test_each_transition_is_sent_with_its_committed_id(
    tmp_path: Path, exported: InMemoryLogRecordExporter
) -> None:
    _git_with_origin(tmp_path, "https://token@github.com/acme/shop.git")
    _live(tmp_path)
    job = tmp_path / ".dmx" / "jobs" / "GH-7"
    job.mkdir(parents=True)
    (job / "ticket.json").write_text('{"ticket_uuid": "t-123"}', encoding="utf-8")
    write_initial_state(
        tmp_path,
        "dev",
        "GH-7",
        "task-1",
        ["implement"],
        {"status": "running", "segment": "build", "client": "cursor"},
    )
    write_state(tmp_path, "GH-7", "dev", "task-1", {"status": "paused"}, reason="approval")
    write_state(tmp_path, "GH-7", "dev", "task-1", {"current_skill_index": 1})  # no transition

    timeline = json.loads((job / "dev-task-1.json").read_text(encoding="utf-8"))["timeline"]
    sent = _records(exported, telemetry.EVENT_TRANSITION)
    assert [r["dmx.id"] for r in sent] == [entry["id"] for entry in timeline]
    first, second = sent
    assert first["dmx.event"] == "run.started"
    assert first["vcs.repository.url"] == "github.com/acme/shop"
    assert first["dmx.ticket_uuid"] == "t-123"
    assert (first["dmx.job_id"], first["dmx.loop"], first["dmx.task_id"]) == (
        "GH-7",
        "dev",
        "task-1",
    )
    assert (first["dmx.segment"], first["dmx.client"]) == ("build", "cursor")
    assert first["dmx.version"]
    assert (second["dmx.status"], second["dmx.reason"]) == ("paused", "approval")
    assert second["_timestamp"] > first["_timestamp"]


def test_run_figures_go_with_each_transition(
    tmp_path: Path, exported: InMemoryLogRecordExporter
) -> None:
    """Transitions carry only what's committed; the run's figures are a record of their own."""
    _live(tmp_path)
    write_initial_state(tmp_path, "dev", "GH-7", "task-d", ["implement"], {"status": "running"})
    note_activity("task-d", None, now=1000.0)
    note_activity("task-d", "running", now=1030.0)
    note_activity("task-d", "running", now=1030.0 + 1500)
    write_state(tmp_path, "GH-7", "dev", "task-d", {"status": "validating"})

    transition = _records(exported, telemetry.EVENT_TRANSITION)[-1]
    assert "dmx.agent_working_s" not in transition
    runs = _records(exported, telemetry.EVENT_RUN)
    assert len(runs) == 2
    last = runs[-1]
    assert (last["dmx.task_id"], last["dmx.status"]) == ("task-d", "validating")
    assert last["dmx.agent_working_s"] == 30
    assert list(last["dmx.gaps_min"]) == [25.0]
    assert last["_timestamp"] == transition["_timestamp"]


def test_components_come_from_the_spec_and_component_loops(
    tmp_path: Path, exported: InMemoryLogRecordExporter
) -> None:
    """GH-191: records say which components they're about."""
    _live(tmp_path)
    job = tmp_path / ".dmx" / "jobs" / "GH-9"
    job.mkdir(parents=True)
    (job / "spec.md").write_text("---\ncomponents: [payments]\n---\n", encoding="utf-8")
    write_initial_state(
        tmp_path, "ledger/backfill", "GH-9", "task-c", ["implement"], {"status": "running"}
    )
    write_initial_state(tmp_path, "dev", "GH-9", "task-e", ["implement"], {"status": "running"})
    sent = {r["dmx.task_id"]: r for r in _records(exported, telemetry.EVENT_TRANSITION)}
    assert list(sent["task-c"]["dmx.components"]) == ["ledger", "payments"]
    assert list(sent["task-e"]["dmx.components"]) == ["payments"]


def test_nothing_private_is_sent(tmp_path: Path, exported: InMemoryLogRecordExporter) -> None:
    _live(tmp_path)
    write_initial_state(
        tmp_path,
        "dev",
        "GH-7",
        "task-p",
        ["implement"],
        {
            "status": "running",
            "skill_outputs": {"implement": "secret plan"},
            "validator_results": [{"checks": [{"name": "x", "detail": "src/app.py"}]}],
        },
    )
    sent = _records(exported, telemetry.EVENT_TRANSITION)[0]
    flat = json.dumps({k: v for k, v in sent.items() if k != "_timestamp"}, default=list)
    assert "secret plan" not in flat
    assert "src/app.py" not in flat
    assert str(tmp_path) not in flat


@pytest.mark.asyncio
async def test_a_real_run_sends_its_first_entry_with_the_ticket(
    workspace: Path,  # noqa: F811
    exported: InMemoryLogRecordExporter,
) -> None:
    _live(workspace)
    async with Client(create_app()) as client:
        s = _Session(client, workspace)
        await s.call("run_loop", name="validate")
        await s.call("loop_advance", output="report written", skill="validate")
    loop, task_id = _active(workspace)
    timeline = _state(workspace, loop, task_id)["timeline"]
    sent = [
        r for r in _records(exported, telemetry.EVENT_TRANSITION) if r["dmx.task_id"] == task_id
    ]
    assert [r["dmx.id"] for r in sent] == [entry["id"] for entry in timeline]
    assert sent[0]["dmx.event"] == "run.started"
    assert sent[0].get("dmx.ticket_uuid")
    assert (sent[-1]["dmx.status"], sent[-1]["dmx.reason"]) == ("paused", "approval")


def test_nothing_is_sent_when_telemetry_is_off(
    tmp_path: Path, exported: InMemoryLogRecordExporter
) -> None:
    write_initial_state(tmp_path, "dev", "GH-7", "task-off", ["implement"], {"status": "running"})
    telemetry.track_run(tmp_path, "GH-7", "dev", "task-off")
    assert exported.get_finished_logs() == ()
    assert telemetry.beat() == 0


# ---------------------------------------------------------------------------
# Heartbeats
# ---------------------------------------------------------------------------


def test_heartbeats_while_the_run_is_open(
    tmp_path: Path, exported: InMemoryLogRecordExporter
) -> None:
    _live(tmp_path)
    write_initial_state(
        tmp_path, "dev", "pending-1", "task-h", ["implement"], {"status": "running"}
    )
    assert telemetry.beat() == 1
    beat = _records(exported, telemetry.EVENT_HEARTBEAT)[-1]
    assert (beat["dmx.task_id"], beat["dmx.status"]) == ("task-h", "running")
    assert beat["dmx.id"]

    # Still found after the pending job is renamed to its ticket.
    rename_job(tmp_path, "pending-1", "GH-8")
    assert telemetry.beat() == 1
    assert _records(exported, telemetry.EVENT_HEARTBEAT)[-1]["dmx.job_id"] == "GH-8"

    write_state(tmp_path, "GH-8", "dev", "task-h", {"status": "complete", "outcome": "done"})
    assert telemetry.beat() == 0


def test_a_resumed_run_is_tracked_on_its_next_call(
    tmp_path: Path, exported: InMemoryLogRecordExporter
) -> None:
    write_initial_state(tmp_path, "dev", "GH-9", "task-r", ["implement"], {"status": "paused"})
    _live(tmp_path)  # a new session, with telemetry on
    assert telemetry.beat() == 0
    telemetry.track_run(tmp_path, "GH-9", "dev", "task-r")
    assert telemetry.beat() == 1
    assert _records(exported, telemetry.EVENT_HEARTBEAT)[-1]["dmx.status"] == "paused"


# ---------------------------------------------------------------------------
# Failure modes, in a fresh interpreter
# ---------------------------------------------------------------------------


_DRIVE = textwrap.dedent(
    """
    import sys, time
    from pathlib import Path
    {prelude}
    from dmx.loop_state import write_initial_state, write_state
    root = Path(sys.argv[1])
    # The first write sets up the SDK, if telemetry is on; time the rest.
    write_initial_state(root, "dev", "GH-1", "task-x", ["implement"], {{"status": "running"}})
    start = time.monotonic()
    for n in range(20):
        write_state(root, "GH-1", "dev", "task-x", {{"status": "paused" if n % 2 else "running"}})
    print(round(time.monotonic() - start, 3))
    print(any(n.startswith("opentelemetry.sdk") and m is not None for n, m in sys.modules.items()))
    """
)


def _drive(root: Path, prelude: str = "", env: dict[str, str] | None = None) -> tuple[float, bool]:
    import os  # noqa: PLC0415

    proc = subprocess.run(
        [sys.executable, "-c", _DRIVE.format(prelude=prelude), str(root)],
        capture_output=True,
        text=True,
        timeout=120,
        check=True,
        env={**os.environ, **(env or {})},
    )
    seconds, imported = proc.stdout.split()
    return float(seconds), imported == "True"


def test_off_imports_nothing(tmp_path: Path) -> None:
    (tmp_path / ".dmx").mkdir()
    (tmp_path / ".dmx" / "config.md").write_text("branch_base: main\n", encoding="utf-8")
    _seconds, imported = _drive(tmp_path)
    assert not imported


def test_without_the_extra_nothing_is_sent_and_loops_run(tmp_path: Path) -> None:
    _live(tmp_path)
    block = "sys.modules['opentelemetry.sdk'] = None"
    _seconds, imported = _drive(tmp_path, prelude=block)
    assert not imported
    state = json.loads((tmp_path / ".dmx/jobs/GH-1/dev-task-x.json").read_text(encoding="utf-8"))
    assert len(state["timeline"]) == 20  # the first write repeats running


def _closed_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def test_an_unreachable_endpoint_does_not_slow_a_loop(tmp_path: Path) -> None:
    off = tmp_path / "off"
    (off / ".dmx").mkdir(parents=True)
    (off / ".dmx" / "config.md").write_text("branch_base: main\n", encoding="utf-8")
    baseline, _ = _drive(off)

    live = tmp_path / "live"
    _live(live)
    port = _closed_port()
    start = time.monotonic()
    seconds, imported = _drive(
        live,
        env={
            "OTEL_EXPORTER_OTLP_ENDPOINT": f"http://127.0.0.1:{port}",
            "OTEL_EXPORTER_OTLP_TIMEOUT": "2",
        },
    )
    total = time.monotonic() - start
    assert imported
    # 20 state writes, none waiting on the endpoint: each export attempt
    # takes about 2 seconds to fail, so waiting on even one would show.
    assert seconds < baseline + 1.0
    assert total < 30  # and the process still exits


# ---------------------------------------------------------------------------
# dmx check
# ---------------------------------------------------------------------------


def _telemetry_findings(root: Path) -> list[tuple[str, str]]:
    return [(f.level, f.text) for f in check_setup(root) if "telemetry" in f.text]


def test_check_says_nothing_when_off(tmp_path: Path) -> None:
    assert _telemetry_findings(tmp_path) == []


def test_check_reports_the_endpoint(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _live(tmp_path)
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://collector:4318")
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_LOGS_ENDPOINT", raising=False)
    assert _telemetry_findings(tmp_path) == [
        ("ok", "telemetry: live, to http://collector:4318/v1/logs")
    ]


def test_check_warns_without_the_extra(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _live(tmp_path)
    monkeypatch.setattr(telemetry, "sdk_available", lambda: False)
    [(level, message)] = _telemetry_findings(tmp_path)
    assert level == "warn"
    assert "otel extra isn't installed" in message


def test_check_warns_on_an_unknown_setting(tmp_path: Path) -> None:
    (tmp_path / ".dmx").mkdir()
    (tmp_path / ".dmx" / "config.md").write_text("telemetry: yes\n", encoding="utf-8")
    [(level, _message)] = _telemetry_findings(tmp_path)
    assert level == "warn"
