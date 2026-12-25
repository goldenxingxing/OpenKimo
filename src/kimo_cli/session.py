from __future__ import annotations

import asyncio
import builtins
import contextlib
import json
import os
import re
import shutil
import threading
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from kaos.path import KaosPath
from kosong.message import Message

from kimo_cli.metadata import WorkDirMeta, _metadata_lock, load_metadata, save_metadata
from kimo_cli.session_state import (
    STATE_FILE_NAME,
    SessionState,
    load_session_state,
    save_session_state,
)
from kimo_cli.utils.logging import logger
from kimo_cli.utils.string import fold_message_markup, shorten
from kimo_cli.wire.file import WireFile
from kimo_cli.wire.types import TurnBegin

# Fields whose source of truth is the web API / title generator: they are
# reloaded from disk on every ``save_state`` instead of being written back.
_EXTERNAL_STATE_FIELDS = frozenset(
    {
        "custom_title",
        "title_generated",
        "title_generate_attempts",
        "archived",
        "archived_at",
        "auto_archive_exempt",
        "wire_mtime",
        "owner_id",
    }
)

_state_thread_lock = threading.Lock()


@contextlib.contextmanager
def session_state_lock(session_dir: Path) -> Iterator[None]:
    """Serialize ``state.json`` read-modify-write across threads and processes."""
    with _state_thread_lock, _metadata_lock(session_dir / STATE_FILE_NAME):
        yield


@dataclass(slots=True, kw_only=True)
class Session:
    """A session of a work directory."""

    # static metadata
    id: str
    """The session ID."""
    work_dir: KaosPath
    """The absolute path of the work directory."""
    work_dir_meta: WorkDirMeta
    """The metadata of the work directory."""
    context_file: Path
    """The absolute path to the file storing the message history."""
    wire_file: WireFile
    """The wire message log file wrapper."""

    # session state
    state: SessionState
    """Persisted session state (approval settings, plan mode, workspace scope, etc.)."""

    # refreshable metadata
    title: str
    """The title of the session."""
    updated_at: float
    """The timestamp of the last update to the session."""
    storage_dir: Path | None = None
    """Resolved directory for this session, including legacy locations."""
    state_baseline: SessionState | None = None
    """State as last loaded/saved, used to merge concurrent on-disk changes."""

    def _storage_path(self) -> Path:
        """The session directory path without creating it on disk."""
        return self.storage_dir or (self.work_dir_meta.sessions_dir / self.id)

    @property
    def dir(self) -> Path:
        """The absolute path of the session directory."""
        path = self._storage_path()
        path.mkdir(parents=True, exist_ok=True)
        return path

    @property
    def subagents_dir(self) -> Path:
        """The absolute path of the subagent instances directory."""
        path = self.dir / "subagents"
        path.mkdir(parents=True, exist_ok=True)
        return path

    def is_empty(self) -> bool:
        """Whether the session has any context history or a custom title."""
        if self.state.custom_title:
            return False
        if not self.wire_file.is_empty():
            return False
        try:
            with self.context_file.open(encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    record = json.loads(line, strict=False)
                    role = record.get("role") if isinstance(record, dict) else None
                    if isinstance(role, str) and not role.startswith("_"):
                        return False
        except FileNotFoundError:
            return True
        except (OSError, ValueError, TypeError):
            logger.exception("Failed to read context file {file}:", file=self.context_file)
            return False
        return True

    def save_state(self) -> None:
        """Persist the session state to disk.

        Holds the shared ``state.json`` lock across the whole load-merge-save
        sequence, reloads externally-mutable fields (title, archive) from disk
        and applies only the fields this session actually changed, so
        concurrent writers (web API, background tasks) cannot lose updates.
        """
        session_dir = self._storage_path()
        with session_state_lock(session_dir):
            fresh = load_session_state(session_dir)
            baseline = self.state_baseline
            for name in SessionState.model_fields:
                if name in _EXTERNAL_STATE_FIELDS:
                    continue
                value = getattr(self.state, name)
                if baseline is None or value != getattr(baseline, name):
                    setattr(fresh, name, value)
            save_session_state(fresh, session_dir)
        for name in SessionState.model_fields:
            setattr(self.state, name, getattr(fresh, name))
        self.state_baseline = fresh.model_copy(deep=True)

    async def delete(self) -> None:
        """Delete the session directory.

        The path is computed without creating it, and only a missing directory
        is treated as success: real deletion failures (permissions, busy files)
        propagate so callers do not believe a surviving session was removed.
        """
        session_dir = self._storage_path()
        if not session_dir.exists():
            return
        try:
            await asyncio.to_thread(shutil.rmtree, session_dir)
        except FileNotFoundError:
            return

    async def refresh(self) -> None:
        self.title = "Untitled"
        try:
            self.updated_at = (await asyncio.to_thread(self.context_file.stat)).st_mtime
        except OSError:
            self.updated_at = 0.0

        if self.state.custom_title:
            self.title = self.state.custom_title
            return

        try:
            async for record in self.wire_file.iter_records():
                wire_msg = record.to_wire_message()
                if isinstance(wire_msg, TurnBegin):
                    self.title = shorten(
                        fold_message_markup(
                            Message(role="user", content=wire_msg.user_input).extract_text(" ")
                        ),
                        width=50,
                    )
                    return
        except Exception:
            logger.exception(
                "Failed to derive session title from wire file {file}:",
                file=self.wire_file.path,
            )

    async def first_prompt(self) -> str | None:
        """What the person first asked in this session, as they wrote it.

        Slash commands are left out: they name a command, not a subject. A
        turn that was stopped or failed still counts, so a session whose
        first turn was cut short is not named after the "continue" that
        followed it.
        """
        from kimo_cli.utils.slashcmd import parse_slash_command_call

        async for record in self.wire_file.iter_records():
            wire_msg = record.to_wire_message()
            if not isinstance(wire_msg, TurnBegin):
                continue
            text = fold_message_markup(
                Message(role="user", content=wire_msg.user_input).extract_text(" ")
            ).strip()
            if text and parse_slash_command_call(text) is None:
                return text
        return None

    @staticmethod
    async def create(
        work_dir: KaosPath,
        session_id: str | None = None,
        _context_file: Path | None = None,
    ) -> Session:
        """Create a new session for a work directory."""
        work_dir = work_dir.canonical()
        logger.debug("Creating new session for work directory: {work_dir}", work_dir=work_dir)

        # Verify subprocesses (``kimo --print --quiet`` spawned by
        # ``evolution.verify``) run with a work_dir under
        # ``<share>/evolution/verify_runs/...``.  Those are internal
        # artifacts, not user work directories: they must never surface in
        # the "recent work dirs" picker.  The subprocess env carries
        # KIMO_EVOLUTION_SUBPROCESS=1 (set by ``evolution.verify``), so we
        # keep such sessions out of ``metadata.work_dirs`` / ``last_work_dir``
        # entirely while still using a WorkDirMeta to locate the session dir.
        is_evolution_subprocess = os.environ.get("KIMO_EVOLUTION_SUBPROCESS") == "1"

        metadata = load_metadata()
        work_dir_meta = metadata.get_work_dir_meta(work_dir)
        if work_dir_meta is None:
            if is_evolution_subprocess:
                work_dir_meta = WorkDirMeta(path=str(work_dir))
            else:
                work_dir_meta = metadata.new_work_dir_meta(work_dir)
        if not is_evolution_subprocess:
            metadata.last_work_dir = str(work_dir)

        if session_id is None:
            session_id = str(uuid.uuid4())
        _validate_session_id(session_id)
        session_dir = work_dir_meta.sessions_dir / session_id
        try:
            session_dir.mkdir(parents=True, exist_ok=False)
        except FileExistsError as exc:
            raise ValueError(f"Session already exists: {session_id!r}") from exc
        try:
            if output_dir := work_dir_meta.output_dir:
                output_dir.mkdir(parents=True, exist_ok=True)

            if _context_file is None:
                context_file = session_dir / "context.jsonl"
            else:
                logger.warning(
                    "Using provided context file: {context_file}", context_file=_context_file
                )
                _context_file.parent.mkdir(parents=True, exist_ok=True)
                if _context_file.exists() and not _context_file.is_file():
                    raise ValueError(f"Context file is not a regular file: {_context_file}")
                context_file = _context_file

            if context_file.exists():
                # truncate in place: unlinking first would destroy a pre-existing
                # file if a later setup step failed
                logger.warning(
                    "Context file already exists, truncating: {context_file}",
                    context_file=context_file,
                )
            with context_file.open("w", encoding="utf-8"):
                pass

            if not is_evolution_subprocess:
                save_metadata(metadata)
        except BaseException:
            # Roll back the directory we just created so the session ID is not
            # left permanently unusable by a half-initialised session.
            with contextlib.suppress(Exception):
                shutil.rmtree(session_dir, ignore_errors=True)
            raise

        state = SessionState()
        session = Session(
            id=session_id,
            work_dir=work_dir,
            work_dir_meta=work_dir_meta,
            context_file=context_file,
            wire_file=WireFile(path=session_dir / "wire.jsonl"),
            state=state,
            state_baseline=state.model_copy(deep=True),
            title="",
            updated_at=0.0,
            storage_dir=session_dir,
        )
        await session.refresh()
        return session

    @staticmethod
    async def find(work_dir: KaosPath, session_id: str) -> Session | None:
        """Find a session by work directory and session ID."""
        _validate_session_id(session_id)
        work_dir = work_dir.canonical()
        logger.debug(
            "Finding session for work directory: {work_dir}, session ID: {session_id}",
            work_dir=work_dir,
            session_id=session_id,
        )

        metadata = await asyncio.to_thread(load_metadata)
        work_dir_meta = metadata.get_work_dir_meta(work_dir)
        if work_dir_meta is None:
            logger.debug("Work directory never been used")
            return None

        session_dir = await asyncio.to_thread(_find_session_dir, work_dir_meta, session_id)
        if session_dir is None:
            logger.debug("Session directory not found: {session_dir}", session_dir=session_dir)
            return None

        session = await asyncio.to_thread(
            _session_from_dir,
            work_dir,
            work_dir_meta,
            session_id,
            session_dir,
        )
        if session is None:
            return None
        await session.refresh()
        return session

    @staticmethod
    async def list(work_dir: KaosPath) -> builtins.list[Session]:
        """List all sessions for a work directory."""
        work_dir = work_dir.canonical()
        logger.debug("Listing sessions for work directory: {work_dir}", work_dir=work_dir)

        metadata = await asyncio.to_thread(load_metadata)
        work_dir_meta = metadata.get_work_dir_meta(work_dir)
        if work_dir_meta is None:
            logger.debug("Work directory never been used")
            return []

        sessions = await asyncio.to_thread(_load_sessions, work_dir, work_dir_meta)
        for session in sessions:
            await session.refresh()
        sessions.sort(key=lambda session: session.updated_at, reverse=True)
        return sessions

    @classmethod
    async def list_all(cls) -> builtins.list[Session]:
        """List sessions across all known work directories."""
        all_sessions: list[Session] = []
        for wd in await asyncio.to_thread(load_metadata).work_dirs:
            sessions = await cls.list(KaosPath.unsafe_from_local_path(Path(wd.path)))
            all_sessions.extend(sessions)
        all_sessions.sort(key=lambda s: s.updated_at, reverse=True)
        return all_sessions

    @staticmethod
    async def continue_(work_dir: KaosPath) -> Session | None:
        """Get the last session for a work directory."""
        work_dir = work_dir.canonical()
        logger.debug("Continuing session for work directory: {work_dir}", work_dir=work_dir)

        metadata = load_metadata()
        work_dir_meta = metadata.get_work_dir_meta(work_dir)
        if work_dir_meta is None:
            logger.debug("Work directory never been used")
            return None
        if work_dir_meta.last_session_id is None:
            logger.debug("Work directory never had a session")
            return None

        logger.debug(
            "Found last session for work directory: {session_id}",
            session_id=work_dir_meta.last_session_id,
        )
        return await Session.find(work_dir, work_dir_meta.last_session_id)


def _validate_session_id(session_id: str) -> None:
    # Session IDs come from CLI/ACP callers. Keep them a single path component
    # so crafted absolute paths, separators, or '../' cannot escape session storage.
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", session_id):
        raise ValueError(f"Invalid session id: {session_id!r}")


def _session_from_dir(
    work_dir: KaosPath,
    work_dir_meta: WorkDirMeta,
    session_id: str,
    session_dir: Path,
) -> Session | None:
    """Build a session from a resolved directory, or ``None`` without a context file."""
    context_file = session_dir / "context.jsonl"
    if not context_file.exists():
        logger.debug("Session context file not found: {context_file}", context_file=context_file)
        return None
    state = load_session_state(session_dir)
    return Session(
        id=session_id,
        work_dir=work_dir,
        work_dir_meta=work_dir_meta,
        context_file=context_file,
        wire_file=WireFile(path=session_dir / "wire.jsonl"),
        state=state,
        state_baseline=state.model_copy(deep=True),
        title="",
        updated_at=0.0,
        storage_dir=session_dir,
    )


def _load_sessions(work_dir: KaosPath, work_dir_meta: WorkDirMeta) -> builtins.list[Session]:
    """Scan session directories and load their metadata (blocking; run in a thread)."""
    session_ids = {
        path.name if path.is_dir() else path.stem
        for sessions_dir in work_dir_meta.readable_sessions_dirs
        if sessions_dir.is_dir()
        for path in sessions_dir.iterdir()
        if path.is_dir() or path.suffix == ".jsonl"
    }

    sessions: builtins.list[Session] = []
    for session_id in session_ids:
        session_dir = _find_session_dir(work_dir_meta, session_id)
        if session_dir is None:
            logger.debug("Session directory not found: {session_dir}", session_dir=session_dir)
            continue
        session = _session_from_dir(work_dir, work_dir_meta, session_id, session_dir)
        if session is None:
            continue
        if session.is_empty():
            logger.debug(
                "Session context file is empty: {context_file}", context_file=session.context_file
            )
            continue
        sessions.append(session)
    return sessions


def _find_session_dir(work_dir_meta: WorkDirMeta, session_id: str) -> Path | None:
    for sessions_dir in work_dir_meta.readable_sessions_dirs:
        _migrate_session_context_file(sessions_dir, session_id)
        session_dir = sessions_dir / session_id
        # Only a directory that actually holds the transcript counts: an empty
        # or half-created directory in a higher-priority root must not shadow a
        # complete session of the same ID stored in a later (legacy) root.
        if session_dir.is_dir() and (session_dir / "context.jsonl").is_file():
            return session_dir
    return None


def _migrate_session_context_file(sessions_dir: Path, session_id: str) -> None:
    old_context_file = sessions_dir / f"{session_id}.jsonl"
    new_context_file = sessions_dir / session_id / "context.jsonl"
    if old_context_file.exists() and not new_context_file.exists():
        new_context_file.parent.mkdir(parents=True, exist_ok=True)
        try:
            old_context_file.rename(new_context_file)
        except OSError:
            if new_context_file.exists() or not old_context_file.exists():
                return
            raise
        logger.info(
            "Migrated session context file from {old} to {new}",
            old=old_context_file,
            new=new_context_file,
        )
