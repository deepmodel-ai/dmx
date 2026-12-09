"""dmx tickets' loop history, read from git (GH-176).

Run files, ``ticket.json`` and ``validation-report.json`` are committed with
each ticket's PR. They are read from every commit on the integration
branches, not the working tree, so a ticket whose folder was pruned later
still counts. For each file the newest committed version wins.

A ticket is keyed by the ``ticket_uuid`` in its ``ticket.json`` (GH-173).
Older tickets have none; they are keyed by job folder and flagged legacy.
"""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from dmx.loop_history import TICKET_FILE, resolve_segment
from dmx.ticket_components import components_in_frontmatter

if TYPE_CHECKING:
    from pathlib import Path

__all__ = ["UNASSIGNED_FOLDERS", "RunRecord", "TicketRecord", "parse_time", "read_loop_history"]

_GIT_TIMEOUT_SECONDS = 120
_REPORT_FILE = "validation-report.json"
_SPEC_FILE = "spec.md"
UNASSIGNED_FOLDERS = frozenset({"none", "unknown"})


def parse_time(value: object) -> datetime | None:
    """An ISO timestamp from a run file, as an aware datetime, or ``None``."""
    if not isinstance(value, str) or not value:
        return None
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


@dataclass
class RunRecord:
    """One loop run, as last committed."""

    folder: str
    data: dict[str, Any]

    @property
    def loop_name(self) -> str:
        return str(self.data.get("loop_name") or "")

    @property
    def task_id(self) -> str:
        return str(self.data.get("task_id") or "")

    @property
    def status(self) -> str:
        return str(self.data.get("status") or "")

    @property
    def segment(self) -> str:
        configured = self.data.get("segment")
        return resolve_segment(self.loop_name, configured if isinstance(configured, str) else None)

    @property
    def timeline(self) -> list[dict[str, Any]]:
        raw = self.data.get("timeline")
        entries = [e for e in raw if isinstance(e, dict)] if isinstance(raw, list) else []
        return sorted(
            entries, key=lambda e: parse_time(e.get("at")) or datetime.min.replace(tzinfo=UTC)
        )

    @property
    def started(self) -> datetime | None:
        timeline = self.timeline
        if timeline:
            return parse_time(timeline[0].get("at"))
        return parse_time(self.data.get("timestamp"))

    @property
    def last_change(self) -> datetime | None:
        timeline = self.timeline
        if timeline:
            return parse_time(timeline[-1].get("at"))
        return parse_time(self.data.get("updated_at"))

    @property
    def derived(self) -> dict[str, Any] | None:
        derived = self.data.get("derived")
        return derived if isinstance(derived, dict) else None

    @property
    def is_rework_child(self) -> bool:
        return isinstance(self.data.get("rework_parent"), dict)


@dataclass
class TicketRecord:
    """Every run of one ticket, with its validation report."""

    key: str
    folder: str
    legacy: bool
    runs: list[RunRecord] = field(default_factory=list)
    validation_report: dict[str, Any] | None = None
    # The ``components`` list in the committed spec's frontmatter (GH-191).
    spec_components: tuple[str, ...] = ()

    @property
    def job_id(self) -> str:
        for run in self.runs:
            job = run.data.get("job_id")
            if isinstance(job, str) and job:
                return job
        return self.folder


def _git(root: Path, *args: str, stdin: str | None = None) -> str:
    proc = subprocess.run(
        ["git", "-C", str(root), *args],
        capture_output=True,
        text=True,
        input=stdin,
        timeout=_GIT_TIMEOUT_SECONDS,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args[:2])}: {proc.stderr.strip()}")
    return proc.stdout


def _newest_blobs(
    root: Path, refs: list[str], jobs_path: str, until: datetime
) -> dict[str, tuple[int, str]]:
    """``{path: (commit time, blob)}``: the newest committed version of each file."""
    newest: dict[str, tuple[int, str]] = {}
    stamp = until.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    for ref in refs:
        out = _git(
            root,
            "log",
            ref,
            "--format=%x1e%ct",
            "--raw",
            "--no-abbrev",
            "--no-renames",
            f"--until={stamp}",
            "--",
            f":(top){jobs_path}",
        )
        for chunk in out.split("\x1e"):
            lines = chunk.strip("\n").splitlines()
            if not lines or not lines[0].isdigit():
                continue
            ctime = int(lines[0])
            for line in lines[1:]:
                if not line.startswith(":") or "\t" not in line:
                    continue
                meta, path = line.split("\t", 1)
                parts = meta.split()
                if len(parts) < 5 or parts[4][:1] not in {"A", "M"}:
                    continue
                blob = parts[3]
                if path not in newest or newest[path][0] < ctime:
                    newest[path] = (ctime, blob)
    return newest


def _read_blobs(root: Path, blobs: list[str]) -> dict[str, str]:
    """Blob contents by SHA, read in one ``git cat-file --batch``."""
    if not blobs:
        return {}
    proc = subprocess.run(
        ["git", "-C", str(root), "cat-file", "--batch"],
        input=("\n".join(blobs) + "\n").encode(),
        capture_output=True,
        timeout=_GIT_TIMEOUT_SECONDS,
        check=False,
    )
    data = proc.stdout
    out: dict[str, str] = {}
    pos = 0
    while pos < len(data):
        end = data.index(b"\n", pos)
        header = data[pos:end].decode()
        pos = end + 1
        parts = header.split()
        if len(parts) != 3:
            continue
        sha, _kind, size = parts
        content = data[pos : pos + int(size)]
        pos += int(size) + 1
        out[sha] = content.decode("utf-8", errors="replace")
    return out


def _json(text: str) -> dict[str, Any] | None:
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def read_loop_history(
    root: Path, refs: list[str], jobs_path: str, until: datetime
) -> list[TicketRecord]:
    """Every ticket with committed loop history on *refs*, up to *until*.

    *jobs_path* is ``.dmx/jobs`` relative to the top of the repo.
    """
    newest = _newest_blobs(root, refs, jobs_path, until)
    contents = _read_blobs(root, sorted({blob for _ctime, blob in newest.values()}))
    prefix = f"{jobs_path}/"
    folders: dict[str, dict[str, Any]] = {}
    for path, (_ctime, blob) in newest.items():
        if not path.startswith(prefix):
            continue
        folder, _, name = path[len(prefix) :].rpartition("/")
        if not folder:
            continue
        entry = folders.setdefault(
            folder, {"runs": [], "ticket": None, "report": None, "components": ()}
        )
        if name == _SPEC_FILE:
            entry["components"] = components_in_frontmatter(contents.get(blob, "")) or ()
            continue
        data = _json(contents.get(blob, ""))
        if data is None:
            continue
        if name == TICKET_FILE:
            entry["ticket"] = data.get("ticket_uuid")
        elif name == _REPORT_FILE:
            entry["report"] = data
        elif {"loop_name", "task_id", "status"} <= data.keys():
            entry["runs"].append(RunRecord(folder, data))

    tickets: dict[str, TicketRecord] = {}
    for folder in sorted(folders):
        entry = folders[folder]
        # dmx 0.4.2 put runs of several tickets in these folders.
        if not entry["runs"] or folder in UNASSIGNED_FOLDERS:
            continue
        uuid = entry["ticket"]
        key = uuid if isinstance(uuid, str) and uuid else f"job:{folder}"
        ticket = tickets.get(key)
        if ticket is None:
            ticket = TicketRecord(key=key, folder=folder, legacy=not isinstance(uuid, str))
            tickets[key] = ticket
        ticket.runs.extend(entry["runs"])
        if entry["report"] is not None:
            ticket.validation_report = entry["report"]
        if entry["components"]:
            ticket.spec_components = tuple(entry["components"])
    for ticket in tickets.values():
        ticket.runs.sort(key=lambda r: r.started or datetime.min.replace(tzinfo=UTC))
    return list(tickets.values())
