"""
Telemetry event tracking for kimo-cli.

This module has NO dependencies on other kimo_cli modules to avoid import cycles.
track() can be called at any point during startup, even before the sink is attached.
Events are buffered in memory and flushed once the sink is ready.

Usage:
    from kimo_cli.telemetry import track, set_context, attach_sink

    # Early in startup — events queue in memory
    track("first_launch")

    # After app init — attach sink to start flushing
    set_context(device_id="abc", session_id="def")
    attach_sink(sink)
"""

from __future__ import annotations

import asyncio
import atexit
import time
import uuid
from collections import deque
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from kimo_cli.telemetry.sink import EventSink

# ---------------------------------------------------------------------------
# Module-level state (zero dependencies)
# ---------------------------------------------------------------------------

_MAX_QUEUE_SIZE = 1000
"""Maximum number of events to buffer before sink is attached."""

_MAX_TRACKED_SESSIONS = 1000
"""How many session ids are remembered for the session_started de-duplication."""

_event_queue: deque[dict[str, Any]] = deque(maxlen=_MAX_QUEUE_SIZE)
"""Events buffered before sink is attached."""

# Per-session identifiers and sink live in ContextVars so concurrent sessions
# (e.g. multiple ACP sessions in one process) never overwrite each other.
_device_id: ContextVar[str | None] = ContextVar("kimo_telemetry_device_id", default=None)
_session_id: ContextVar[str | None] = ContextVar("kimo_telemetry_session_id", default=None)
_sink: ContextVar[EventSink | None] = ContextVar("kimo_telemetry_sink", default=None)
_client_info: tuple[str, str | None] | None = None
"""(name, version) tuple, set atomically via set_client_info."""
_session_started_sessions: set[str] = set()
"""Session ids that already emitted the session_started event in this process."""
_session_started_order: deque[str] = deque()
"""Insertion order of ``_session_started_sessions``, used to evict the oldest."""
_disabled: bool = False
_background_tasks: set[asyncio.Task[Any]] = set()

# ---------------------------------------------------------------------------
# Current request trace id (x-trace-id response header)
# ---------------------------------------------------------------------------
#
# The ContextVar is intentionally the only process-global state here. Each
# turn task (foreground turn, subagent, background task) sees the trace id of
# its own latest LLM request, and tool tasks created after the request inherit
# it. Root-session UI state is owned by KimoSoul and passed to the UI through
# an explicit session-bound getter.
_trace_id_var: ContextVar[str | None] = ContextVar("kimo_telemetry_trace_id", default=None)


def set_current_trace_id(trace_id: str | None) -> None:
    """Record the trace id of the latest LLM request in the current context."""
    _trace_id_var.set(trace_id)


def get_current_trace_id() -> str | None:
    """The trace id of the latest LLM request in the current task context."""
    return _trace_id_var.get()


def set_context(*, device_id: str, session_id: str) -> None:
    """Set device and session identifiers for the current task context."""
    _device_id.set(device_id)
    _session_id.set(session_id)


@dataclass(frozen=True, slots=True)
class TelemetryScope:
    """Snapshot of the per-session telemetry identity and sink."""

    device_id: str | None
    session_id: str | None
    sink: EventSink | None


def capture_scope() -> TelemetryScope:
    """Snapshot the current context's telemetry identity and sink.

    Long-lived session objects (e.g. ACP sessions) capture this after their
    CLI is created and re-enter it for work that runs in another task context.
    """
    return TelemetryScope(_device_id.get(), _session_id.get(), _sink.get())


@contextmanager
def use_scope(scope: TelemetryScope) -> Iterator[None]:
    """Run the enclosed code with ``scope``'s telemetry identity and sink."""
    device_token = _device_id.set(scope.device_id)
    session_token = _session_id.set(scope.session_id)
    sink_token = _sink.set(scope.sink)
    try:
        yield
    finally:
        _sink.reset(sink_token)
        _session_id.reset(session_token)
        _device_id.reset(device_token)


def set_client_info(*, name: str, version: str | None = None) -> None:
    """Set the wire/acp client name and version (e.g. VSCode 1.90.0, zed 0.180.0).

    Called by wire/acp servers after receiving the client's initialize message.
    Values are passed through verbatim — backend is responsible for any
    validation, normalization or alerting on anomalous values.
    """
    global _client_info
    if not name:
        return
    _client_info = (name, version)


def get_client_info() -> tuple[str, str | None] | None:
    """Return the current (name, version) tuple, or None if unset.

    Used by session-level telemetry to attribute wire/acp sessions.
    """
    return _client_info


def _on_flush_done(task: asyncio.Task[Any]) -> None:
    _background_tasks.discard(task)
    with suppress(asyncio.CancelledError):
        task.exception()


def track_session_started_once(
    *,
    ui_mode: str,
    resumed: bool,
    client_name: str | None = None,
    client_version: str | None = None,
) -> None:
    """Emit one session_started event for the current session in this process."""
    session_id = _session_id.get()
    if not session_id or session_id in _session_started_sessions:
        return

    ui = (ui_mode or "unknown").strip().lower()
    name = client_name
    version = client_version
    if name is None and ui in {"wire", "acp"}:
        client_info = get_client_info()
        if client_info is not None:
            name, version = client_info
    if not name:
        name = ui or "unknown"

    _session_started_sessions.add(session_id)
    _session_started_order.append(session_id)
    # Bound the set: a long-lived ACP process keeps creating sessions, and the
    # ids would otherwise accumulate for the lifetime of the process.
    while len(_session_started_order) > _MAX_TRACKED_SESSIONS:
        oldest = _session_started_order.popleft()
        _session_started_sessions.discard(oldest)
    track(
        "session_started",
        client_name=name,
        client_version=version,
        ui_mode=ui,
        resumed=resumed,
    )

    sink = _sink.get()
    if sink is not None:
        with suppress(Exception):
            task = asyncio.get_running_loop().create_task(sink.flush())
            _background_tasks.add(task)
            task.add_done_callback(_on_flush_done)


def disable() -> None:
    """Permanently disable telemetry for this process. Events are silently dropped."""
    global _disabled
    _disabled = True
    _event_queue.clear()
    _session_started_sessions.clear()
    _session_started_order.clear()
    sink = _sink.get()
    if sink is not None:
        with suppress(Exception):
            sink.clear_buffer()


def attach_sink(sink: EventSink) -> None:
    """Attach the event sink and drain any queued events.

    Multi-session ACP mode calls ``KimoCLI.create()`` per session, which
    means ``attach_sink`` runs again while a previous sink may hold
    un-flushed buffered events. Flush the old sink synchronously (writes
    any pending events to the disk fallback) before replacing it, so
    earlier sessions' events are not silently orphaned.
    """
    previous = _sink.get()
    if previous is not None and previous is not sink:
        # flush_sync already swallows its own transport failures;
        # ``suppress`` guards against truly unexpected errors so sink
        # replacement is never blocked by a flaky predecessor.
        with suppress(Exception):
            previous.flush_sync()
    _sink.set(sink)
    # Drain events that were queued before sink was ready,
    # backfilling device_id/session_id for events tracked before set_context().
    device_id = _device_id.get()
    session_id = _session_id.get()
    if _event_queue:
        for event in list(_event_queue):
            if event.get("device_id") is None:
                event["device_id"] = device_id
            if event.get("session_id") is None:
                event["session_id"] = session_id
            # Only drain events that belong to this session; another session's
            # queued events stay queued until their own sink attaches.
            if event.get("session_id") == session_id:
                _event_queue.remove(event)
                sink.accept(event)


def track(event: str, **properties: bool | int | float | str | None) -> None:
    """
    Record a telemetry event.

    This function is non-blocking: it appends to an in-memory list.
    Safe to call from synchronous prompt_toolkit key handlers.

    Args:
        event: Event name (e.g. "input_command").
        **properties: Event properties. String values should only be used for
            known enum-like values (command names, mode names, error types).
            NEVER pass user input, file paths, or code snippets.
    """
    if _disabled:
        return

    record = {
        "event_id": uuid.uuid4().hex,
        "device_id": _device_id.get(),
        "session_id": _session_id.get(),
        "event": event,
        "timestamp": time.time(),
        "properties": properties if properties else {},
    }

    sink = _sink.get()
    if sink is not None:
        sink.accept(record)
    else:
        _event_queue.append(record)


def get_sink() -> EventSink | None:
    """Return the current sink, or None if not attached."""
    return _sink.get()


def flush_sync() -> None:
    """Synchronously flush any buffered events. Called on exit."""
    sink = _sink.get()
    if sink is not None:
        sink.flush_sync()


# Register atexit handler to flush remaining events on normal exit
atexit.register(flush_sync)
