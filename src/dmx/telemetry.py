"""Live telemetry: loop history sent to OpenTelemetry as it happens (GH-177).

Off unless ``.dmx/config.md`` has ``telemetry: live`` and the ``otel`` extra
is installed. Otherwise nothing here imports the OpenTelemetry SDK.

Sent as OTLP log records:

- **a transition** (``dmx.transition``) for each timeline entry, with the
  entry's ``id`` and fields: exactly what is committed, so the CI export
  (``dmx report --export otlp``) sends the same record;
- **the run's figures** (``dmx.run``, keyed by ``task_id``) with each
  transition: its status and ``derived`` figures. The newest one counts;
- **a heartbeat** (``dmx.heartbeat``) every :data:`HEARTBEAT_SECONDS` for
  each run this process has touched that is not finished, with its status
  and ``derived`` figures. It stops when the process ends.

Every record carries the repository (``host/owner/name``), the ticket, job,
loop and run, the dmx version and the client. Nothing else: no code,
diffs, spec or task text, findings, file paths or author identities.

The endpoint and headers come from the standard ``OTEL_EXPORTER_OTLP_*``
variables. The SDK batches and retries on its own thread, so a slow or
unreachable endpoint never blocks a loop; anything lost is filled in by
the CI export. Every function here swallows its errors.
"""

from __future__ import annotations

import contextlib
import functools
import importlib.util
import json
import os
import re
import subprocess
import threading
import time
from datetime import datetime
from typing import TYPE_CHECKING, Any
from uuid import uuid4

if TYPE_CHECKING:
    from pathlib import Path

__all__ = [
    "EVENT_HEARTBEAT",
    "EVENT_RUN",
    "EVENT_TRANSITION",
    "HEARTBEAT_SECONDS",
    "LIVE",
    "TELEMETRY_KEY",
    "configured_mode",
    "emit_transition",
    "endpoint",
    "identity_attributes",
    "make_logger",
    "repository_url",
    "run_attributes",
    "sdk_available",
    "track_run",
    "transition_attributes",
]

TELEMETRY_KEY = "telemetry"
LIVE = "live"
EVENT_TRANSITION = "dmx.transition"
EVENT_HEARTBEAT = "dmx.heartbeat"
EVENT_RUN = "dmx.run"
HEARTBEAT_SECONDS = 300
DEFAULT_ENDPOINT = "http://localhost:4318"

_TERMINAL = frozenset({"complete", "failed"})
_TICKET_FILE = "ticket.json"
_GIT_TIMEOUT_SECONDS = 10
# Timeline fields that become attributes of their own, or are not sent.
_ENTRY_SKIP = frozenset({"at", "dmx_version", "client"})

_GUARD = threading.Lock()
_logger: Any = None
_unavailable = False
_tracked: dict[str, tuple[Path, str, str, str]] = {}
_heartbeat: threading.Thread | None = None
_stop = threading.Event()


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------


def configured_mode(root: Path) -> str | None:
    """The ``telemetry:`` value in ``.dmx/config.md``, or ``None``."""
    try:
        text = (root / ".dmx" / "config.md").read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    match = re.search(rf"^{TELEMETRY_KEY}[ \t]*:[ \t]*([^\s#]+)", text, re.MULTILINE)
    return match.group(1).strip("'\"") if match else None


def _enabled(root: Path) -> bool:
    return configured_mode(root) == LIVE


def sdk_available() -> bool:
    """Whether the ``otel`` extra is installed."""
    try:
        return (
            importlib.util.find_spec("opentelemetry.sdk.logs") is not None
            and importlib.util.find_spec("opentelemetry.exporter.otlp.proto.http.log_exporter")
            is not None
        )
    except (ImportError, ValueError):
        return False


def endpoint() -> str:
    """Where log records go, as the SDK resolves it from the environment."""
    logs = os.environ.get("OTEL_EXPORTER_OTLP_LOGS_ENDPOINT")
    if logs:
        return logs
    base = os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT") or DEFAULT_ENDPOINT
    return f"{base.rstrip('/')}/v1/logs"


# ---------------------------------------------------------------------------
# Record attributes
# ---------------------------------------------------------------------------


_SCP_URL = re.compile(r"^(?:[^@/]+@)?(?P<host>[^:/]+):(?P<path>[^/].*)$")


def normalize_repository_url(url: str) -> str | None:
    """``host/owner/name`` from a remote URL, without credentials or ``.git``."""
    url = url.strip()
    if not url:
        return None
    if "://" in url:
        rest = url.split("://", 1)[1]
        authority, _, path = rest.partition("/")
        host = authority.rsplit("@", 1)[-1].split(":", 1)[0]
    else:
        match = _SCP_URL.match(url)
        if match is None:
            return None
        host, path = match.group("host"), match.group("path")
    path = path.strip("/").removesuffix(".git").strip("/")
    if not host or not path:
        return None
    return f"{host.lower()}/{path}"


@functools.cache
def repository_url(root: Path) -> str | None:
    """The ``origin`` remote of the repo at *root*, normalized, or ``None``."""
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), "remote", "get-url", "origin"],
            capture_output=True,
            text=True,
            timeout=_GIT_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return normalize_repository_url(proc.stdout) if proc.returncode == 0 else None


def _ticket_uuid(root: Path, job_id: str) -> str | None:
    try:
        data = json.loads(
            (root / ".dmx" / "jobs" / job_id / _TICKET_FILE).read_text(encoding="utf-8")
        )
    except (OSError, ValueError):
        return None
    ticket = data.get("ticket_uuid") if isinstance(data, dict) else None
    return ticket if isinstance(ticket, str) else None


def _put(attributes: dict[str, Any], key: str, value: object) -> None:
    if isinstance(value, bool | int | float | str) and value != "":
        attributes[key] = value


def identity_attributes(
    repo: str | None,
    ticket_uuid: str | None,
    state: dict[str, Any],
    spec_components: tuple[str, ...] = (),
) -> dict[str, Any]:
    """The attributes that say which run a record is about.

    ``dmx.components`` is the spec's ``components`` list, plus the component
    of a component loop (``<id>/<name>``), when there are any (GH-191).
    """
    from dmx.loop_history import loop_component  # noqa: PLC0415

    attributes: dict[str, Any] = {}
    _put(attributes, "vcs.repository.url", repo)
    _put(attributes, "dmx.ticket_uuid", ticket_uuid)
    _put(attributes, "dmx.job_id", state.get("job_id"))
    _put(attributes, "dmx.loop", state.get("loop_name"))
    _put(attributes, "dmx.task_id", state.get("task_id"))
    _put(attributes, "dmx.segment", state.get("segment"))
    _put(attributes, "dmx.client", state.get("client"))
    components = set(spec_components)
    owner = loop_component(str(state.get("loop_name") or ""))
    if owner:
        components.add(owner)
    if components:
        attributes["dmx.components"] = sorted(components)
    return attributes


def transition_attributes(identity: dict[str, Any], entry: dict[str, Any]) -> dict[str, Any]:
    """A transition record: the run's identity and the committed timeline *entry*."""
    attributes = dict(identity)
    for key, value in entry.items():
        if key not in _ENTRY_SKIP:
            _put(attributes, f"dmx.{key}", value)
    _put(attributes, "dmx.version", entry.get("dmx_version"))
    _put(attributes, "dmx.client", entry.get("client"))
    return attributes


def run_attributes(
    identity: dict[str, Any], state: dict[str, Any], version: str | None
) -> dict[str, Any]:
    """A run's figures: its status and ``derived`` totals, raw."""
    attributes = dict(identity)
    _put(attributes, "dmx.status", state.get("status"))
    _put(attributes, "dmx.version", version)
    derived = state.get("derived")
    if isinstance(derived, dict):
        _put(attributes, "dmx.agent_working_s", derived.get("agent_working_s"))
        gaps = derived.get("gaps_min")
        if isinstance(gaps, list):
            attributes["dmx.gaps_min"] = [float(g) for g in gaps if isinstance(g, int | float)]
    return attributes


def _spec_components(root: Path, job_id: str) -> tuple[str, ...]:
    from dmx.ticket_components import components_in_frontmatter  # noqa: PLC0415

    try:
        text = (root / ".dmx" / "jobs" / job_id / "spec.md").read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return ()
    return components_in_frontmatter(text) or ()


def _live_identity(root: Path, state: dict[str, Any]) -> dict[str, Any]:
    job_id = str(state.get("job_id") or "")
    ticket = _ticket_uuid(root, job_id) if job_id else None
    spec = _spec_components(root, job_id) if job_id else ()
    return identity_attributes(repository_url(root.resolve()), ticket, state, spec)


def _version() -> str | None:
    from dmx.loop_history import _dmx_version  # noqa: PLC0415

    return _dmx_version()


def nanoseconds(value: object) -> int | None:
    if not isinstance(value, str):
        return None
    try:
        return int(datetime.fromisoformat(value).timestamp() * 1_000_000_000)
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# Sending
# ---------------------------------------------------------------------------


def make_logger(exporter: Any = None, *, max_queue_size: int | None = None) -> tuple[Any, Any]:
    """``(provider, logger)`` sending through *exporter*, OTLP over HTTP by default.

    Raises ``ImportError`` when the ``otel`` extra is missing.
    """
    from opentelemetry.sdk.logs import LoggerProvider  # noqa: PLC0415
    from opentelemetry.sdk.logs.export import BatchLogRecordProcessor  # noqa: PLC0415
    from opentelemetry.sdk.resources import Resource  # noqa: PLC0415

    if exporter is None:
        from opentelemetry.exporter.otlp.proto.http.log_exporter import (  # noqa: PLC0415
            OTLPLogExporter,
        )

        exporter = OTLPLogExporter()
    resource = {"service.name": "dmx"}
    version = _version()
    if version:
        resource["service.version"] = version
    # Not the global provider: the host process may have its own.
    provider = LoggerProvider(resource=Resource.create(resource))
    provider.add_log_record_processor(
        BatchLogRecordProcessor(exporter, max_queue_size=max_queue_size)
    )
    return provider, provider.get_logger("dmx", version)


def _get_logger() -> Any:
    """The live logger, set up on first use; ``None`` if the extra is missing."""
    global _logger, _unavailable  # noqa: PLW0603
    if _logger is not None or _unavailable:
        return _logger
    with _GUARD:
        if _logger is not None or _unavailable:
            return _logger
        try:
            _provider, _logger = make_logger()
        except ImportError:
            _unavailable = True
            return None
        return _logger


def emit(logger: Any, event_name: str, timestamp: int | None, attributes: dict[str, Any]) -> None:
    """Send one record through *logger*."""
    logger.emit(
        timestamp=timestamp,
        body=attributes.get("dmx.event", event_name),
        attributes=attributes,
        event_name=event_name,
    )


def _emit(event_name: str, timestamp: int | None, attributes: dict[str, Any]) -> None:
    logger = _get_logger()
    if logger is not None:
        emit(logger, event_name, timestamp, attributes)


def emit_transition(root: Path, state: dict[str, Any], entry: dict[str, Any]) -> None:
    """Send one timeline *entry* of the run *state*, if live telemetry is on."""
    try:
        if not _enabled(root):
            return
        identity = _live_identity(root, state)
        at = nanoseconds(entry.get("at"))
        _emit(EVENT_TRANSITION, at, transition_attributes(identity, entry))
        _emit(EVENT_RUN, at, run_attributes(identity, state, _version()))
        _track(root, state)
    except Exception:  # noqa: BLE001, S110
        pass


def track_run(root: Path, job_id: str, loop_name: str, task_id: str) -> None:
    """Send heartbeats for this run while this process lives, if live telemetry is on."""
    try:
        if _enabled(root):
            _track(root, {"job_id": job_id, "loop_name": loop_name, "task_id": task_id})
    except Exception:  # noqa: BLE001, S110
        pass


def _track(root: Path, state: dict[str, Any]) -> None:
    global _heartbeat  # noqa: PLW0603
    task_id = str(state.get("task_id") or "")
    if not task_id:
        return
    if state.get("status") in _TERMINAL:
        _tracked.pop(task_id, None)
        return
    if _get_logger() is None:
        return
    _tracked[task_id] = (
        root,
        str(state.get("job_id") or ""),
        str(state.get("loop_name") or ""),
        task_id,
    )
    with _GUARD:
        if _heartbeat is None or not _heartbeat.is_alive():
            _heartbeat = threading.Thread(
                target=_heartbeat_loop, name="dmx-telemetry-heartbeat", daemon=True
            )
            _heartbeat.start()


def _heartbeat_loop() -> None:
    while not _stop.wait(HEARTBEAT_SECONDS):
        beat()


def _current_state(root: Path, job_id: str, loop_name: str, task_id: str) -> dict[str, Any] | None:
    """The run's state, following a rename of its job folder."""
    from dmx.loop_state import state_path  # noqa: PLC0415

    path = state_path(root, job_id, loop_name, task_id)
    if not path.is_file():
        found = sorted((root / ".dmx" / "jobs").glob(f"*/{path.name}"))
        if not found:
            return None
        path = found[0]
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def beat() -> int:
    """Send one heartbeat for each tracked run that isn't finished. Returns how many."""
    from dmx.loop_history import activity_summary  # noqa: PLC0415

    sent = 0
    for task_id, (root, job_id, loop_name, _task) in list(_tracked.items()):
        try:
            state = _current_state(root, job_id, loop_name, task_id)
            if state is None or state.get("status") in _TERMINAL:
                _tracked.pop(task_id, None)
                continue
            derived = activity_summary(task_id)
            if derived is not None:
                state["derived"] = derived
            attributes = run_attributes(_live_identity(root, state), state, _version())
            attributes["dmx.id"] = str(uuid4())
            _emit(EVENT_HEARTBEAT, time.time_ns(), attributes)
            sent += 1
        except Exception:  # noqa: BLE001, S112
            continue
    return sent


def _reset_for_tests(logger: Any = None) -> None:
    """Forget the logger and tracked runs; use *logger* if given."""
    global _logger, _unavailable  # noqa: PLW0603
    with contextlib.suppress(Exception):
        _tracked.clear()
    _logger = logger
    _unavailable = False
