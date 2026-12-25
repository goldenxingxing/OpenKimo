"""Session storage with simple in-memory caching for web UI.

## Design Philosophy

This module uses a simple cache-aside pattern with TTL fallback:

1. **Cache on read**: First read populates cache, subsequent reads hit cache
2. **Invalidate on write**: API mutations call invalidate_sessions_cache()
3. **TTL fallback**: Cache expires after CACHE_TTL seconds as safety net

## Applicable Scope

This design works well when:
- Single worker process (e.g., `uvicorn app:app` without -w flag)
- All mutations go through the same API
- Occasional staleness (up to CACHE_TTL) from external changes is acceptable
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast
from uuid import UUID

from pydantic import ConfigDict, Field, ValidationError

from kimo_cli.metadata import WorkDirMeta, load_metadata
from kimo_cli.session import Session as KimoCLISession
from kimo_cli.session_state import (
    STATE_FILE_NAME,
    SessionState,
    load_session_state,
    save_session_state,
)
from kimo_cli.utils.logging import logger
from kimo_cli.web.models import Session
from kimo_cli.wire.file import WireFile

# Cache configuration
CACHE_TTL = 5.0  # seconds - balance between freshness and performance

# Auto-archive configuration
AUTO_ARCHIVE_DAYS = 15  # Sessions older than this will be auto-archived

_sessions_cache: list[JointSession] | None = None
_cache_timestamp: float = 0.0
_sessions_index_cache: list[SessionIndexEntry] | None = None
_index_cache_timestamp: float = 0.0

# Serializes the check-then-act of the two caches below. Endpoint handlers
# build them from thread-pool workers; without a lock, two workers missing the
# cache at once both scan the whole session tree and the loser's build is
# discarded. Reentrant because load_all_sessions_cached() builds through
# load_all_sessions() → _load_sessions_index_cached(), which takes it again.
_cache_lock = threading.RLock()


def invalidate_sessions_cache() -> None:
    """Clear the sessions cache.

    Call this after any mutation (create/update/delete).
    This ensures the next read sees fresh data.
    """
    global _sessions_cache, _cache_timestamp, _sessions_index_cache, _index_cache_timestamp
    with _cache_lock:
        _sessions_cache = None
        _cache_timestamp = 0.0
        _sessions_index_cache = None
        _index_cache_timestamp = 0.0


class JointSession(Session):
    """Combined session model with both web UI and kimo-cli session data."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    kimo_cli_session: KimoCLISession = Field(exclude=True)


@dataclass(slots=True)
class SessionIndexEntry:
    session_id: UUID
    session_dir: Path
    context_file: Path
    work_dir: str
    work_dir_meta: WorkDirMeta
    last_updated: datetime
    title: str
    state: SessionState
    # True once the title was derived from wire.jsonl for this index-cache
    # generation. Entries are shared objects until the TTL rebuilds them, so
    # the flag is what stops every search from re-reading the wire file of
    # every untitled session.
    title_derived: bool = False


def _derive_title_from_wire(session_dir: Path) -> str:
    wire_file = session_dir / "wire.jsonl"
    if not wire_file.exists():
        return "Untitled"

    try:
        import json

        from kosong.message import Message

        from kimo_cli.utils.string import fold_message_markup, shorten

        with open(wire_file, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    record = json.loads(line)
                    message = record.get("message", {})
                    if message.get("type") == "TurnBegin":
                        user_input = message.get("payload", {}).get("user_input")
                        if user_input:
                            msg = Message(role="user", content=user_input)
                            text = msg.extract_text(" ")
                            title = shorten(fold_message_markup(text), width=300)
                            if title:
                                return title
                except (ValueError, AttributeError, TypeError):
                    # ValidationError from Message(...) is a ValueError: one
                    # malformed line must only skip itself, not abort the scan.
                    continue
    except Exception as e:
        logger.debug("Failed to extract session title: {err}", err=e)
    return "Untitled"


def session_last_activity(session_dir: Path, context_file: Path) -> datetime:
    """When the session was last actually used.

    The wire file is appended to only when something happens in the session.
    The context file is not a reliable signal: opening a session can rewrite it
    in place (refreshing the Wiki block of the system prompt), which made a
    session untouched for days read as used the moment it was opened. Legacy
    sessions without a wire file fall back to the context file.
    """
    wire_file = session_dir / "wire.jsonl"
    source = wire_file if wire_file.exists() else context_file
    return datetime.fromtimestamp(source.stat().st_mtime, tz=UTC)


def _iter_session_dirs(wd: WorkDirMeta) -> list[tuple[Path, Path]]:
    session_dirs: list[tuple[Path, Path]] = []

    # Latest sessions
    for sessions_root in wd.readable_sessions_dirs:
        for context_file in sessions_root.glob("*/context.jsonl"):
            session_dir = context_file.parent
            session_dirs.append((session_dir, context_file))

    # Legacy sessions
    for sessions_root in wd.readable_sessions_dirs:
        for context_file in sessions_root.glob("*.jsonl"):
            session_dir = context_file.parent / context_file.stem
            converted_context_file = session_dir / "context.jsonl"
            if converted_context_file.exists():
                continue
            session_dirs.append((session_dir, context_file))

    return session_dirs


def _ensure_title(entry: SessionIndexEntry, *, refresh: bool) -> None:
    """Ensure session has a title.

    Reads title exclusively from SessionState.custom_title (source of truth).
    Falls back to deriving from wire.jsonl if custom_title is not set.
    """
    if entry.state.custom_title:
        entry.title = entry.state.custom_title
        return

    if not refresh:
        if entry.title and entry.title != "Untitled":
            return
        entry.title = "Untitled"
        return

    if entry.title_derived:
        # Already derived within this index-cache generation. The derived
        # value (including a derived "Untitled") is reused until the cache
        # TTL rebuilds the entry, instead of re-opening wire.jsonl on every
        # search pass.
        return

    # Derive title from wire.jsonl (no persistence — the title will be
    # persisted to SessionState by the soul layer or generate-title endpoint)
    entry.title = _derive_title_from_wire(entry.session_dir)
    entry.title_derived = True


def _build_kimo_session(entry: SessionIndexEntry) -> KimoCLISession:
    from kaos.path import KaosPath

    return KimoCLISession(
        id=str(entry.session_id),
        work_dir=KaosPath.unsafe_from_local_path(Path(entry.work_dir)),
        work_dir_meta=entry.work_dir_meta,
        context_file=entry.context_file,
        wire_file=WireFile(entry.session_dir / "wire.jsonl"),
        state=entry.state,
        title=entry.title,
        updated_at=entry.last_updated.timestamp(),
        storage_dir=entry.session_dir,
    )


def _read_session_config(session_dir: Path) -> dict[str, Any] | None:
    """Read ``session_config.json`` for a session, or None when unavailable."""
    cfg_file = session_dir / "session_config.json"
    if not cfg_file.exists():
        return None
    try:
        import json

        cfg: Any = json.loads(cfg_file.read_text(encoding="utf-8"))
    except Exception as e:
        logger.debug("Failed to read config: {err}", err=e)
        return None
    return cast("dict[str, Any]", cfg) if isinstance(cfg, dict) else None


def _model_override_from_config(cfg: dict[str, Any] | None) -> str | None:
    if cfg is None:
        return None
    model = cfg.get("model")
    return model if isinstance(model, str) and model else None


def _agent_name_from_config(cfg: dict[str, Any] | None) -> str | None:
    if cfg is None:
        return None
    name = cfg.get("agent_name")
    if isinstance(name, str) and name:
        return name
    spec = cfg.get("agent_spec_path")
    if not isinstance(spec, str) or not spec:
        return None
    parent = Path(spec).parent
    # Only the built-in layout encodes the name in the directory.
    if parent.name == "agents":
        return None
    return parent.name or None


def load_session_model_override(session_dir: Path) -> str | None:
    """Read the per-session model override from ``session_config.json``.

    Returns None when the file is missing, unreadable, or has no ``model`` key.
    """
    return _model_override_from_config(_read_session_config(session_dir))


def load_session_agent_name(session_dir: Path) -> str | None:
    """Name of the agent spec the session was created with.

    Read from ``agent_name`` in ``session_config.json``, which the create path
    persists because the spec path alone cannot answer it: built-ins live in
    ``agents/<name>/agent.yaml`` but discovered specs are plain
    ``<name>.yaml`` files under ``.kimo/agents``, so ``Path(spec).parent.name``
    is ``"agents"`` for every user/project agent. Sessions created before that
    key existed fall back to the built-in layout.
    """
    return _agent_name_from_config(_read_session_config(session_dir))


def _build_joint_session(entry: SessionIndexEntry) -> JointSession:
    kimo_session = _build_kimo_session(entry)
    # Read session_config.json once per session instead of once per field.
    cfg = _read_session_config(entry.session_dir)
    return JointSession(
        session_id=entry.session_id,
        title=entry.title,
        last_updated=entry.last_updated,
        is_running=False,
        status=None,
        work_dir=entry.work_dir,
        session_dir=str(entry.session_dir),
        kimo_cli_session=kimo_session,
        archived=entry.state.archived,
        owner_id=entry.state.owner_id,
        model=_model_override_from_config(cfg),
        agent_name=_agent_name_from_config(cfg),
    )


def _should_auto_archive(last_updated: datetime, state: SessionState) -> bool:
    """Check if a session should be auto-archived based on age and exemption status."""
    if state.archived:
        return False

    if state.auto_archive_exempt:
        return False

    now = datetime.now(tz=UTC)
    age_days = (now - last_updated).days
    return age_days >= AUTO_ARCHIVE_DAYS


def _build_sessions_index() -> list[SessionIndexEntry]:
    """Build the sessions index from disk.

    Note: This function only reads data and does NOT perform auto-archive writes.
    Auto-archive is handled separately by run_auto_archive() to avoid disk writes
    during read operations.
    """
    metadata = load_metadata()
    entries: list[SessionIndexEntry] = []

    for wd in metadata.work_dirs:
        for session_dir, context_file in _iter_session_dirs(wd):
            try:
                session_id = UUID(session_dir.name)
            except (ValueError, AttributeError, TypeError):
                continue

            # The session may be deleted at any point between the glob and the
            # reads below (existence probe, activity stat, state load). On some
            # Python/pathlib versions the existence probe itself raises rather
            # than returning False, so guard the whole probe+read sequence.
            try:
                if not context_file.exists():
                    continue
                last_updated = session_last_activity(session_dir, context_file)
                state = load_session_state(session_dir)
            except OSError:
                # The session was deleted between the glob and the stat.
                continue
            title = state.custom_title or "Untitled"

            entries.append(
                SessionIndexEntry(
                    session_id=session_id,
                    session_dir=session_dir,
                    context_file=context_file,
                    work_dir=wd.path,
                    work_dir_meta=wd,
                    last_updated=last_updated,
                    title=title,
                    state=state,
                )
            )

    entries.sort(key=lambda x: (x.last_updated, str(x.session_id)), reverse=True)
    return entries


# Track when auto-archive was last run to avoid running too frequently
_last_auto_archive_time: float = 0.0
AUTO_ARCHIVE_INTERVAL = 300.0  # Run auto-archive at most once every 5 minutes
# Serializes the throttle check with the scan: two threads could both pass a
# bare time comparison and archive the same sessions concurrently.
_auto_archive_lock = threading.Lock()


def _load_state_for_archive(session_dir: Path) -> SessionState | None:
    """Load session state for an archive write, or None when it must not be written.

    ``load_session_state`` falls back to blank defaults when an existing state
    file is unreadable; writing those defaults back with ``archived=True``
    would wipe the session's owner, todos and custom title. A missing file is a
    normal legacy session and still gets defaults; an existing file that
    cannot be parsed is skipped until it is repaired.
    """
    state_file = session_dir / STATE_FILE_NAME
    try:
        # A broken symlink fails exists() but is still an existing entry that
        # must not be silently replaced with defaults.
        if state_file.exists() or state_file.is_symlink():
            try:
                payload: Any = json.loads(state_file.read_text(encoding="utf-8"))
            except (OSError, ValueError, UnicodeDecodeError):
                return None
            if not isinstance(payload, dict):
                return None
            try:
                SessionState.model_validate(payload)
            except ValidationError:
                return None
    except OSError:
        return None
    return load_session_state(session_dir)


def run_auto_archive() -> int:
    """Run auto-archive on old sessions.

    This function is designed to be called periodically (e.g., on app startup,
    or via a background task) rather than on every read operation.

    Returns:
        Number of sessions that were auto-archived.
    """
    global _last_auto_archive_time

    if not _auto_archive_lock.acquire(blocking=False):
        # Another thread is already archiving; that run counts for us too.
        return 0
    try:
        now = time.time()
        if now - _last_auto_archive_time < AUTO_ARCHIVE_INTERVAL:
            return 0

        archived_count = 0
        failed_count = 0

        try:
            # Load fresh index (bypass cache to get current state)
            entries = _build_sessions_index()
        except Exception as exc:
            # A scan failure must not escape this pass: it runs inside the
            # session-list request, and the throttle below still advances so
            # the next GET does not rescan immediately.
            logger.warning("Auto-archive scan failed: {err}", err=exc)
            entries = []

        try:
            for entry in entries:
                # Per-session isolation: one unexpected error (a race between
                # exists() and stat(), a pathlib error, ...) is recorded and
                # skipped instead of aborting the whole pass.
                try:
                    if not entry.context_file.exists():
                        # Deleted between the index scan and this pass. Never
                        # resurrect a removed session by writing state for it.
                        continue
                    # Re-read activity from disk: the index scan may be stale
                    # (a cached or throttled list, or a turn that landed since),
                    # and archiving a session that was just used loses its place
                    # in the default view. The real file mtime is the truth.
                    activity = session_last_activity(entry.session_dir, entry.context_file)
                    if not _should_auto_archive(activity, entry.state):
                        continue
                    if not entry.context_file.exists():
                        # Deleted between the activity read and this point. Never
                        # resurrect a removed session by writing state for it.
                        continue
                    if not entry.session_dir.is_dir():
                        # Legacy layout: the context file sits directly below
                        # the sessions root and the per-session directory may
                        # not exist yet. Create it so the archived flag has
                        # somewhere to live; the legacy context stays where it
                        # is.
                        entry.session_dir.mkdir(parents=True, exist_ok=True)
                    # Re-read the state right before writing: a rename,
                    # unarchive, or exemption that landed after the index scan
                    # must win over the scan's stale copy.
                    fresh_state = _load_state_for_archive(entry.session_dir)
                    if fresh_state is None:
                        failed_count += 1
                        logger.warning(
                            "Auto-archive skipped for session {id}: state file is unreadable",
                            id=entry.session_id,
                        )
                        continue
                    if not _should_auto_archive(activity, fresh_state):
                        continue
                    fresh_state.archived = True
                    fresh_state.archived_at = time.time()
                    save_session_state(fresh_state, entry.session_dir)
                except Exception as exc:
                    vanished = False
                    try:
                        vanished = not entry.context_file.exists()
                    except OSError:
                        vanished = True
                    if not vanished:
                        # A genuine failure, not a delete race. Record it and
                        # keep going: one unwritable session must not abort the
                        # whole pass — a re-raise both 500s the session-list
                        # request and, by leaving the throttle timestamp
                        # untouched, turns every subsequent GET into another
                        # full scan.
                        failed_count += 1
                        logger.warning(
                            "Auto-archive failed for session {id}: {err}",
                            id=entry.session_id,
                            err=exc,
                        )
                    # Otherwise the session vanished mid-run; nothing left to archive.
                    continue
                archived_count += 1
        finally:
            # Set on every completed pass, including one with per-session
            # failures: those are logged above, and retrying them is the next
            # throttled run's job, not every session-list request's.
            _last_auto_archive_time = now

        if failed_count:
            logger.warning(
                "Auto-archive pass completed with {n} failed session(s); "
                "they stay unarchived until the next throttled run",
                n=failed_count,
            )

        # Invalidate cache if we archived anything
        if archived_count > 0:
            invalidate_sessions_cache()

        return archived_count
    finally:
        _auto_archive_lock.release()


def _load_sessions_index_cached() -> list[SessionIndexEntry]:
    """The cached index, as a copy: the list is shared state, so handing out
    the object itself would let one caller's in-place edit corrupt every
    other caller's view."""
    global _sessions_index_cache, _index_cache_timestamp

    now = time.time()
    with _cache_lock:
        if _sessions_index_cache is not None and (now - _index_cache_timestamp) < CACHE_TTL:
            return list(_sessions_index_cache)

        _sessions_index_cache = _build_sessions_index()
        _index_cache_timestamp = now
        return list(_sessions_index_cache)


def load_all_sessions() -> list[JointSession]:
    """Load all sessions from all work directories."""
    entries = _load_sessions_index_cached()
    sessions: list[JointSession] = []

    for entry in entries:
        _ensure_title(entry, refresh=False)
        sessions.append(_build_joint_session(entry))

    sessions.sort(key=lambda x: x.last_updated, reverse=True)
    return sessions


def load_all_sessions_cached() -> list[JointSession]:
    """Cached version of load_all_sessions().

    Returns cached data if:
    - Cache exists AND
    - Cache is younger than CACHE_TTL

    Otherwise, refreshes from disk and updates cache.
    """
    global _sessions_cache, _cache_timestamp

    now = time.time()
    with _cache_lock:
        if _sessions_cache is not None and (now - _cache_timestamp) < CACHE_TTL:
            return list(_sessions_cache)

        _sessions_cache = load_all_sessions()
        _cache_timestamp = now
        # Copy for the same reason as _load_sessions_index_cached(): callers
        # must not be able to mutate the shared cached list in place.
        return list(_sessions_cache)


def _entry_matches_query(entry: SessionIndexEntry, query_text: str) -> bool:
    """Whether a session matches a lower-cased query.

    The placeholder title is not a real title: matching it would make every
    untitled session (or every session when the query is "untitled") a hit,
    and would stop its wire title from ever being derived.
    """
    title = entry.title or ""
    if title and title != "Untitled" and query_text in title.lower():
        return True
    return query_text in (entry.work_dir or "").lower()


def load_sessions_page(
    *,
    limit: int = 100,
    offset: int = 0,
    query: str | None = None,
    archived: bool | None = None,
    owner_filter: Callable[[str | None], bool] | None = None,
) -> list[JointSession]:
    """Load a paginated list of sessions, optionally filtered by query and archived status.

    Args:
        limit: Maximum number of sessions to return.
        offset: Number of sessions to skip.
        query: Optional search query to filter by title or work_dir.
        archived: Filter by archived status.
            - None (default): Only return non-archived sessions.
            - True: Only return archived sessions.
            - False: Only return non-archived sessions.
        owner_filter: Decides which owners the caller may see, given each
            session's ``owner_id``. Applied *before* the page is cut, which is
            the whole point of it being here: filtering the page afterwards
            pages across everybody's sessions, so a user asking for the first
            100 got however many of their own happened to fall inside the
            global first 100, and later offsets skipped other people's
            sessions rather than their own.
    """
    entries = list(_load_sessions_index_cached())

    # Filter by archived status
    if archived is None or archived is False:
        entries = [e for e in entries if not e.state.archived]
    else:
        entries = [e for e in entries if e.state.archived]

    if owner_filter is not None:
        entries = [e for e in entries if owner_filter(e.state.owner_id)]

    query_text = query.strip().lower() if query else ""
    has_query = bool(query_text)
    if has_query:
        matched_entries: list[SessionIndexEntry] = []
        for entry in entries:
            if not _entry_matches_query(entry, query_text):
                _ensure_title(entry, refresh=True)
            if _entry_matches_query(entry, query_text):
                matched_entries.append(entry)
        entries = matched_entries

    if offset < 0:
        offset = 0
    if limit <= 0:
        limit = 100

    page_entries = entries[offset : offset + limit]

    if not has_query:
        for entry in page_entries:
            if not entry.title or entry.title == "Untitled":
                _ensure_title(entry, refresh=True)

    return [_build_joint_session(entry) for entry in page_entries]


def load_session_by_id(id: UUID) -> JointSession | None:
    """Load a session by ID.

    This function first checks the cache/disk scan, then falls back to
    directly constructing the session from metadata if not found (handles
    newly created sessions with empty context files).
    """
    global_metadata = load_metadata()
    session_id_str = str(id)

    for wd in global_metadata.work_dirs:
        for sessions_root in wd.readable_sessions_dirs:
            session_dir = sessions_root / session_id_str
            context_file = session_dir / "context.jsonl"

            if context_file.exists():
                try:
                    last_updated = session_last_activity(session_dir, context_file)
                except OSError:
                    # Deleted between the exists() check and the stat.
                    continue
                state = load_session_state(session_dir)
                entry = SessionIndexEntry(
                    session_id=id,
                    session_dir=session_dir,
                    context_file=context_file,
                    work_dir=wd.path,
                    work_dir_meta=wd,
                    last_updated=last_updated,
                    title="Untitled",
                    state=state,
                )
                _ensure_title(entry, refresh=True)
                return _build_joint_session(entry)

            # Oldest sessions stored context directly below the sessions root.
            legacy_context = sessions_root / f"{session_id_str}.jsonl"
            if legacy_context.exists():
                try:
                    last_updated = session_last_activity(session_dir, legacy_context)
                except OSError:
                    # Deleted between the exists() check and the stat.
                    continue
                state = load_session_state(session_dir)
                entry = SessionIndexEntry(
                    session_id=id,
                    session_dir=session_dir,
                    context_file=legacy_context,
                    work_dir=wd.path,
                    work_dir_meta=wd,
                    last_updated=last_updated,
                    title="Untitled",
                    state=state,
                )
                _ensure_title(entry, refresh=True)
                return _build_joint_session(entry)

    return None


if __name__ == "__main__":
    start_time = time.time()
    sessions = load_all_sessions()
    print(f"Found {len(sessions)} Sessions in {time.time() - start_time:.2f} seconds:")
    for session in sessions:
        print(session.last_updated, session.session_id, session.title)
