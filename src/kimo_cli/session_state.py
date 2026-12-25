from __future__ import annotations

import json
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, ValidationError

from kimo_cli.memory.entry import MemoryEntry
from kimo_cli.utils.io import atomic_json_write
from kimo_cli.utils.logging import logger

STATE_FILE_NAME = "state.json"


class ApprovalStateData(BaseModel):
    yolo: bool = False
    afk: bool = False
    auto_approve_actions: set[str] = Field(default_factory=set)


class TodoItemState(BaseModel):
    """A single todo item stored in session or subagent state."""

    title: str
    status: Literal["pending", "in_progress", "done"]


class SessionState(BaseModel):
    version: int = 1
    approval: ApprovalStateData = Field(default_factory=ApprovalStateData)
    additional_dirs: list[str] = Field(default_factory=list)
    custom_title: str | None = None
    title_generated: bool = False
    title_generate_attempts: int = 0
    plan_mode: bool = False
    plan_session_id: str | None = None
    plan_slug: str | None = None
    # Archive state (previously in metadata.json)
    wire_mtime: float | None = None
    archived: bool = False
    archived_at: float | None = None
    auto_archive_exempt: bool = False
    # Todo list state
    todos: list[TodoItemState] = Field(default_factory=list)  # pyright: ignore[reportUnknownVariableType]
    # Multi-user ownership
    owner_id: str | None = None  # user ID of the user who created this session
    # Session-scoped memory (Layer 3 of the three-layer memory system).
    # Cleared when the session ends; persistent memory lives outside SessionState.
    session_memory: list[MemoryEntry] = Field(default_factory=list)  # pyright: ignore[reportUnknownVariableType]


_LEGACY_METADATA_FILENAME = "metadata.json"


def _migrate_legacy_metadata(session_dir: Path, state: SessionState) -> str:
    """Migrate fields from legacy metadata.json into SessionState.

    Returns:
        "migrated" - fields were merged into state, caller should save and delete legacy file
        "no_change" - legacy file parsed but no fields needed, caller can delete legacy file
        "skip" - legacy file missing or unreadable, caller should not touch it
    """
    metadata_file = session_dir / _LEGACY_METADATA_FILENAME
    if not metadata_file.exists():
        return "skip"
    try:
        data = json.loads(metadata_file.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return "skip"
    except Exception:
        # Leave the file intact for future retry — it may be temporarily unreadable
        return "skip"

    changed = False

    # Legacy values are untyped JSON. Copy only values with the field's type:
    # assigning a mismatched value would persist a state.json that fails
    # validation on the next load and resets the whole session state.
    # Migrate title fields (only if state has defaults)
    title = data.get("title")
    if state.custom_title is None and isinstance(title, str) and title and title != "Untitled":
        state.custom_title = title
        changed = True
    if not state.title_generated and data.get("title_generated") is True:
        state.title_generated = True
        changed = True
    attempts = data.get("title_generate_attempts")
    if (
        state.title_generate_attempts == 0
        and isinstance(attempts, int)
        and not isinstance(attempts, bool)
        and attempts > 0
    ):
        state.title_generate_attempts = attempts
        changed = True

    # Migrate archive fields
    if not state.archived and data.get("archived") is True:
        state.archived = True
        changed = True
    archived_at = data.get("archived_at")
    if (
        state.archived_at is None
        and isinstance(archived_at, (int, float))
        and not isinstance(archived_at, bool)
    ):
        state.archived_at = float(archived_at)
        changed = True
    if not state.auto_archive_exempt and data.get("auto_archive_exempt") is True:
        state.auto_archive_exempt = True
        changed = True

    # Migrate wire_mtime
    wire_mtime = data.get("wire_mtime")
    if (
        state.wire_mtime is None
        and isinstance(wire_mtime, (int, float))
        and not isinstance(wire_mtime, bool)
    ):
        state.wire_mtime = float(wire_mtime)
        changed = True

    return "migrated" if changed else "no_change"


def load_session_state(session_dir: Path) -> SessionState:
    state_file = session_dir / STATE_FILE_NAME
    if not state_file.exists():
        state = SessionState()
    else:
        try:
            with open(state_file, encoding="utf-8") as f:
                state = SessionState.model_validate(json.load(f))
        except (json.JSONDecodeError, ValidationError, UnicodeDecodeError, OSError) as e:
            logger.warning("Corrupted state file, using defaults: {path}", path=state_file)
            from kimo_cli.telemetry import track

            track("session_load_failed", reason=type(e).__name__)
            state = SessionState()

    # One-time migration from legacy metadata.json (best-effort)
    try:
        migration = _migrate_legacy_metadata(session_dir, state)
    except Exception:
        logger.warning(
            "Legacy metadata migration failed for {path}, skipping",
            path=session_dir,
            exc_info=True,
        )
        migration = "skip"
    if migration in ("migrated", "no_change"):
        try:
            if migration == "migrated":
                save_session_state(state, session_dir)
            (session_dir / _LEGACY_METADATA_FILENAME).unlink(missing_ok=True)
        except OSError:
            logger.warning(
                "Failed to persist migration for {path}, will retry next load",
                path=session_dir,
            )

    return state


def save_session_state(state: SessionState, session_dir: Path) -> None:
    state_file = session_dir / STATE_FILE_NAME
    atomic_json_write(state.model_dump(mode="json"), state_file)
