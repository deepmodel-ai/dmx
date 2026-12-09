"""``dmx report --export otlp``: the committed record, sent to OpenTelemetry (GH-178).

Live telemetry (:mod:`dmx.telemetry`) covers developers who turn it on,
while their machine is online. The run files committed with each ticket
and the repository's history are the complete record. This sends them to
the same backend, as OTLP log records:

- **``dmx.transition``** for each committed timeline entry, and
  **``dmx.run``** for each run's status and ``derived`` figures: the same
  records, with the same keys, as live telemetry sends;
- **``dmx.ticket``**, one per ticket, keyed by its ``ticket_uuid`` (or
  ``job:<folder>`` for a legacy ticket): its raw times, checks and the PR
  that delivered it;
- **``dmx.pr``**, one per PR the repository comparison counts, keyed by
  repository and PR number.

Every record has a stable key, so exporting the same history twice adds
nothing to a store that removes duplicates by key. Durations go out raw,
with gap lengths, so stall and park thresholds stay the dashboard's choice.
Nothing else is sent: no code, diffs, titles, findings, file paths or
author identities.
"""

from __future__ import annotations

import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from dmx import telemetry
from dmx.report.loops import parse_time

if TYPE_CHECKING:
    from pathlib import Path

    from dmx.report.compare import Report
    from dmx.report.history import Merge
    from dmx.report.loops import TicketRecord
    from dmx.report.tickets import TicketTimes

__all__ = ["EVENT_PR", "EVENT_TICKET", "ExportResult", "build_records", "export_otlp"]

EVENT_TICKET = "dmx.ticket"
EVENT_PR = "dmx.pr"
_FLUSH_TIMEOUT_MILLIS = 120_000


@dataclass
class ExportResult:
    counts: Counter[str] = field(default_factory=Counter)
    delivered: int = 0
    failed: int = 0

    @property
    def total(self) -> int:
        return sum(self.counts.values())


Record = tuple[str, int | None, dict[str, Any]]


def _iso(moment: datetime | None) -> str | None:
    return moment.astimezone(UTC).isoformat() if moment else None


def _ns(moment: datetime | None) -> int | None:
    return int(moment.timestamp() * 1_000_000_000) if moment else None


def _put(attributes: dict[str, Any], key: str, value: object) -> None:
    if isinstance(value, bool | int | float | str) and value != "":
        attributes[key] = value


def _in_window(moment: datetime | None, since: datetime, until: datetime) -> bool:
    return moment is not None and since <= moment <= until


def _run_records(
    ticket: TicketRecord, repo: str | None, since: datetime, until: datetime
) -> list[Record]:
    uuid = None if ticket.legacy else ticket.key
    records: list[Record] = []
    for run in ticket.runs:
        identity = telemetry.identity_attributes(repo, uuid, run.data, ticket.spec_components)
        sent = False
        for entry in run.timeline:
            at = parse_time(entry.get("at"))
            if not _in_window(at, since, until) or not entry.get("id"):
                continue
            attributes = telemetry.transition_attributes(identity, entry)
            records.append((telemetry.EVENT_TRANSITION, _ns(at), attributes))
            sent = True
        if sent:
            version = (run.timeline[-1].get("dmx_version") if run.timeline else None) or None
            figures = telemetry.run_attributes(identity, run.data, version)
            records.append((telemetry.EVENT_RUN, _ns(run.last_change), figures))
    return records


def _ticket_attributes(
    t: TicketTimes, repo: str | None, delivery: Merge | None, changes_after: int | None
) -> dict[str, Any]:
    attributes: dict[str, Any] = {}
    _put(attributes, "vcs.repository.url", repo)
    _put(attributes, "dmx.ticket_key", t.key)
    _put(attributes, "dmx.ticket_uuid", None if t.legacy else t.key)
    _put(attributes, "dmx.job_id", t.job_id)
    _put(attributes, "dmx.legacy", t.legacy)
    _put(attributes, "dmx.in_flight", t.in_flight)
    _put(attributes, "dmx.has_timeline", t.has_timeline)
    _put(attributes, "dmx.started_at", _iso(t.started))
    _put(attributes, "dmx.build_start_at", _iso(t.build_start))
    _put(attributes, "dmx.ready_at", _iso(t.ready))
    _put(attributes, "dmx.ready_from_snapshot", t.ready_from_snapshot)
    _put(attributes, "dmx.ready_sha", t.ready_sha)
    _put(attributes, "dmx.approvals", t.approvals)
    _put(attributes, "dmx.unplanned_stops", t.unplanned_stops)
    _put(attributes, "dmx.rework_rounds", t.rework_rounds)
    _put(attributes, "dmx.first_pass_checks", len(t.first_pass))
    _put(attributes, "dmx.first_pass_passed", sum(ok for _name, ok in t.first_pass))
    _put(attributes, "dmx.conformance", t.conformance)
    _put(attributes, "dmx.scope_creep", t.scope_creep)
    _put(attributes, "dmx.regressions", t.regressions)
    if delivery is not None:
        _put(attributes, "dmx.pr_number", delivery.pr_number)
        _put(attributes, "dmx.merged_at", _iso(delivery.when))
        _put(attributes, "dmx.size", delivery.size)
        _put(attributes, "dmx.lines", delivery.lines)
        _put(attributes, "dmx.files", delivery.files)
    _put(attributes, "dmx.changes_after_ready", changes_after)
    if t.components:
        attributes["dmx.components"] = list(t.components)
    return attributes


def _pr_attributes(merge: Merge, repo: str | None) -> dict[str, Any]:
    attributes: dict[str, Any] = {}
    _put(attributes, "vcs.repository.url", repo)
    _put(attributes, "dmx.pr_number", merge.pr_number)
    _put(attributes, "dmx.base", merge.base)
    _put(attributes, "dmx.sha", merge.sha)
    _put(attributes, "dmx.opened_at", _iso(merge.opened_at))
    _put(attributes, "dmx.merged_at", _iso(merge.when))
    if merge.opened_at is not None:
        _put(attributes, "dmx.review_s", round((merge.when - merge.opened_at).total_seconds()))
    _put(attributes, "dmx.lines", merge.lines)
    _put(attributes, "dmx.files", merge.files)
    _put(attributes, "dmx.size", merge.size)
    _put(attributes, "dmx.uses_dmx", merge.uses_dmx)
    _put(attributes, "dmx.reverted", merge.reverted)
    if merge.components:
        attributes["dmx.components"] = list(merge.components)
    return attributes


def build_records(report: Report, repo: str | None) -> list[Record]:
    """Every record to send for *report*, as ``(event name, timestamp, attributes)``."""
    since, until = report.since, report.until
    records: list[Record] = []
    for ticket in report.loop_history:
        records += _run_records(ticket, repo, since, until)

    exported_at = time.time_ns()
    section = report.inside
    if section is not None:
        for t in [*section.tickets, *section.open_tickets]:
            attributes = _ticket_attributes(
                t, repo, section.delivered_by.get(t.key), section.changes_after.get(t.key)
            )
            records.append((EVENT_TICKET, exported_at, attributes))
    for merge in report.prs:
        if merge.pr_number is not None:
            records.append((EVENT_PR, exported_at, _pr_attributes(merge, repo)))
    return records


class _Tracking:
    """Wraps an exporter to count what was delivered and what wasn't."""

    def __init__(self, inner: Any) -> None:
        self.inner = inner
        self.delivered = 0
        self.failed = 0

    def export(self, batch: Any) -> Any:
        from opentelemetry.sdk.logs.export import LogRecordExportResult  # noqa: PLC0415

        result = self.inner.export(batch)
        if result == LogRecordExportResult.SUCCESS:
            self.delivered += len(batch)
        else:
            self.failed += len(batch)
        return result

    def force_flush(self, timeout_millis: int = 30_000) -> bool:
        return bool(self.inner.force_flush(timeout_millis))

    def shutdown(self) -> None:
        self.inner.shutdown()


def export_otlp(report: Report, root: Path, *, exporter: Any = None) -> ExportResult:
    """Send *report*'s records over OTLP and wait until they're delivered or failed.

    Raises ``ImportError`` when the ``otel`` extra is missing.
    """
    repo = telemetry.repository_url(root.resolve())
    records = build_records(report, repo)
    tracking = _Tracking(exporter if exporter is not None else _otlp_exporter())
    provider, logger = telemetry.make_logger(tracking, max_queue_size=max(len(records) + 1, 2048))
    result = ExportResult()
    for event_name, timestamp, attributes in records:
        telemetry.emit(logger, event_name, timestamp, attributes)
        result.counts[event_name] += 1
    provider.force_flush(_FLUSH_TIMEOUT_MILLIS)
    provider.shutdown()
    result.delivered, result.failed = tracking.delivered, tracking.failed
    return result


def _otlp_exporter() -> Any:
    from opentelemetry.exporter.otlp.proto.http.log_exporter import (  # noqa: PLC0415
        OTLPLogExporter,
    )

    return OTLPLogExporter()
