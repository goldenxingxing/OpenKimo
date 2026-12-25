"""Session fork utilities.

Provides turn enumeration, wire/context truncation, and session forking
for both the Web API and CLI slash commands (/undo, /fork).
"""

from __future__ import annotations

import asyncio
import json
import mimetypes
import os
import re
import shutil
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from kimo_cli.session_state import load_session_state, save_session_state

CHECKPOINT_USER_PATTERN = re.compile(r"^<system>CHECKPOINT \d+</system>$")

# The first TextPart of a context-compaction summary message. Kept in sync with
# kimo_cli.soul.compaction.COMPACTION_OUTPUT_PREFIX (deliberately not imported:
# compaction pulls in the LLM stack, and session_fork is a lightweight module
# used by web/CLI paths that must not pay that).
_COMPACTION_SUMMARY_MARKER = (
    "<system>Previous context has been compacted. Here is the compaction output:</system>"
)

# Blocks that record the *source session's in-flight state*, not conversation
# history: a forked session must not inherit these as fresh todo items (they
# describe what the source was about to do — e.g. "report the 616.5s timeout").
_COMPACTION_SNAPSHOT_TAGS = (
    "current_focus",
    "completed_tasks",
    "active_issues",
    "important_context",
    "code_state",
)

# The backreference keeps the closing tag paired with the opening one so a
# missing closing tag does not swallow unrelated blocks in between.
_COMPACTION_SNAPSHOT_TAGS_RE = "|".join(_COMPACTION_SNAPSHOT_TAGS)
_COMPACTION_SNAPSHOT_RE = re.compile(
    rf"<(?P<tag>{_COMPACTION_SNAPSHOT_TAGS_RE})>.*?</(?P=tag)>",
    re.DOTALL,
)


def _strip_compaction_snapshot_text(text: str) -> str:
    """Remove the in-flight-state blocks from one compaction-summary text part.

    Keeps the ``<system>`` marker, the conversation digest, and the objective
    ``files_read``/``files_modified``/``latest_user_request`` blocks; drops only
    the blocks that describe what the *source* session had not finished.
    """
    return _COMPACTION_SNAPSHOT_RE.sub("", text)


def _strip_compaction_snapshot_line(line: str) -> str:
    """Strip compaction-snapshot blocks from one context.jsonl line, if it is a
    compaction summary user message; otherwise return it unchanged."""
    try:
        parsed = json.loads(line, strict=False)
    except json.JSONDecodeError:
        return line
    if not isinstance(parsed, dict):
        return line
    record: dict[str, Any] = parsed
    if record.get("role") != "user":
        return line
    content = record.get("content")
    if not isinstance(content, list) or not content:
        return line
    first = content[0]
    if not (
        isinstance(first, dict)
        and first.get("type") == "text"
        and first.get("text") == _COMPACTION_SUMMARY_MARKER
    ):
        return line
    kept: list[Any] = []
    for part in content:
        if not (isinstance(part, dict) and part.get("type") == "text"):
            kept.append(part)
            continue
        text = part.get("text")
        if not isinstance(text, str):
            kept.append(part)
            continue
        stripped = _strip_compaction_snapshot_text(text)
        if stripped.strip():
            part = dict(part)
            part["text"] = stripped
            kept.append(part)
    record["content"] = kept
    return json.dumps(record, ensure_ascii=False)


@dataclass(frozen=True, slots=True)
class TurnInfo:
    """Summary of a single turn for display in the selector."""

    index: int
    """0-based turn index."""
    user_text: str
    """First-line text of the user message."""


# ---------------------------------------------------------------------------
# Turn enumeration
# ---------------------------------------------------------------------------


def enumerate_turns(wire_path: Path) -> list[TurnInfo]:
    """Scan wire.jsonl and return a list of all turns with user message text.

    Each turn is identified by a ``TurnBegin`` record, whose ``user_input``
    field provides the user message text.
    """
    if not wire_path.exists():
        return []

    turns: list[TurnInfo] = []
    current_turn = -1

    with open(wire_path, encoding="utf-8") as f:
        for line in f:
            stripped = line.strip()
            if not stripped:
                continue

            try:
                parsed = json.loads(stripped)
            except json.JSONDecodeError:
                continue
            if not isinstance(parsed, dict):
                continue
            record: dict[str, Any] = parsed

            if record.get("type") == "metadata":
                continue

            message = record.get("message")
            if not isinstance(message, dict):
                continue
            msg_type: str | None = message.get("type")

            if msg_type == "TurnBegin":
                current_turn += 1
                payload = message.get("payload")
                user_input = payload.get("user_input", "") if isinstance(payload, dict) else ""
                text = _extract_user_text(user_input)
                turns.append(TurnInfo(index=current_turn, user_text=text))

    return turns


def _extract_user_text(user_input: Any) -> str:
    """Extract plain text from a TurnBegin user_input (string or content parts).

    Tolerates malformed values (``None``, numbers, objects): returns ``""``.
    """
    if isinstance(user_input, str):
        return user_input
    if not isinstance(user_input, list):
        return ""

    parts: list[str] = []
    for part in user_input:
        if isinstance(part, dict):
            part_dict = cast(dict[str, Any], part)
            text = part_dict.get("text")
            if isinstance(text, str):
                parts.append(text)
        elif isinstance(part, str):
            parts.append(part)
    return " ".join(parts)


# ---------------------------------------------------------------------------
# Wire / context truncation (extracted from web/api/sessions.py)
# ---------------------------------------------------------------------------


def truncate_wire_at_turn(wire_path: Path, turn_index: int) -> list[str]:
    """Read wire.jsonl and return all lines up to and including the given turn.

    Args:
        wire_path: Path to the wire.jsonl file
        turn_index: 0-based turn index. Returns turns 0..turn_index inclusive.

    Returns:
        List of raw JSON lines (including the metadata header)

    Raises:
        ValueError: If turn_index is out of range
    """
    if not wire_path.exists():
        raise ValueError("wire.jsonl not found")
    if turn_index < 0:
        raise ValueError(f"turn_index {turn_index} out of range")

    lines: list[str] = []
    current_turn = -1  # Will become 0 on first TurnBegin

    with open(wire_path, encoding="utf-8") as f:
        for line in f:
            stripped = line.strip()
            if not stripped:
                continue

            try:
                parsed = json.loads(stripped)
            except json.JSONDecodeError:
                continue
            if not isinstance(parsed, dict):
                continue
            record: dict[str, Any] = parsed

            # Always keep metadata header
            if record.get("type") == "metadata":
                lines.append(stripped)
                continue

            message = record.get("message")
            msg_type: str | None = message.get("type") if isinstance(message, dict) else None

            if msg_type == "TurnBegin":
                current_turn += 1
                if current_turn > turn_index:
                    break

            if current_turn <= turn_index:
                lines.append(stripped)

            # Stop after the TurnEnd of the target turn
            if msg_type == "TurnEnd" and current_turn == turn_index:
                break

    if current_turn < turn_index:
        raise ValueError(f"turn_index {turn_index} out of range (max turn: {current_turn})")

    return lines


def _is_checkpoint_user_message(record: dict[str, Any]) -> bool:
    """Whether a context line is the synthetic user checkpoint marker."""
    if record.get("role") != "user":
        return False

    content = record.get("content")
    if isinstance(content, str):
        return CHECKPOINT_USER_PATTERN.fullmatch(content.strip()) is not None

    parts = cast(list[Any], content) if isinstance(content, list) else []
    if len(parts) == 1 and isinstance(parts[0], dict):
        first_part = cast(dict[str, Any], parts[0])
        text = first_part.get("text")
        if isinstance(text, str):
            return CHECKPOINT_USER_PATTERN.fullmatch(text.strip()) is not None

    return False


def _wire_turn_inputs(wire_path: Path) -> list[str]:
    """Return TurnBegin inputs in wire order, including slash-only turns."""
    inputs: list[str] = []
    for raw_line in _read_all_lines(wire_path):
        try:
            line = json.loads(raw_line)
        except json.JSONDecodeError:
            continue
        if not isinstance(line, dict):
            continue
        message = line.get("message")
        if isinstance(message, dict) and message.get("type") == "TurnBegin":
            payload = message.get("payload")
            user_input = payload.get("user_input", "") if isinstance(payload, dict) else ""
            inputs.append(_extract_user_text(user_input))
    return inputs


def _is_real_turn_input(text: str) -> bool:
    """Whether a wire TurnBegin input is a real user message (not a slash command)."""
    return bool(text.strip()) and not text.lstrip().startswith("/")


def truncate_context_at_turn(
    context_path: Path, turn_index: int, *, wire_path: Path | None = None
) -> list[str]:
    """Truncate context at the boundary derived from its wire turn.

    Context also contains synthetic user messages (compaction summaries,
    checkpoints and injected state), while slash-only wire turns may have no
    user message at all. When the wire is available, locate the next real
    turn's original input instead of counting context user records. The old
    counting fallback remains for standalone callers and legacy partial files.
    """
    if not context_path.exists():
        return []

    lines = _read_all_lines(context_path)
    if wire_path is not None and wire_path.exists():
        turn_inputs = _wire_turn_inputs(wire_path)
        if turn_index < 0 or turn_index >= len(turn_inputs):
            raise ValueError(
                f"turn_index {turn_index} out of range (have {len(turn_inputs)} turns)"
            )
        real_inputs = [text for text in turn_inputs if _is_real_turn_input(text)]
        selected_inputs = [
            text for text in turn_inputs[: turn_index + 1] if _is_real_turn_input(text)
        ]
        next_inputs = real_inputs[len(selected_inputs) :]
        later_slash_turns = [
            text
            for text in turn_inputs[turn_index + 1 :]
            if text.strip() and not _is_real_turn_input(text)
        ]

        def _matches_turn(line: str, user_input: str) -> bool:
            try:
                record = json.loads(line, strict=False)
            except json.JSONDecodeError:
                return False
            if not isinstance(record, dict):
                return False
            if record.get("role") != "user" or _is_checkpoint_user_message(record):
                return False
            content = record.get("content")
            if not isinstance(content, (str, list)):
                return False
            return _extract_user_text(content) == user_input

        # Advance past selected real turns in order so repeated user text cannot
        # anchor the cut to an earlier occurrence. Synthetic context-only user
        # records are simply skipped by this alignment. Selected turns that are
        # missing (folded into a compaction summary) leave ``last_selected_index``
        # as None, which is fine only when the fork point is the very last turn.
        search_start = 0
        last_selected_index: int | None = -1 if not selected_inputs else None
        for selected_input in selected_inputs:
            last_selected_index = None
            for index in range(search_start, len(lines)):
                if _matches_turn(lines[index], selected_input):
                    search_start = index + 1
                    last_selected_index = index
                    break

        # Fail closed when the next boundary cannot be located: returning the
        # whole context would hand the model turns that the wire says were undone
        # (typical when context.jsonl was compacted after ``turn_index``).
        candidate: list[str]
        if next_inputs:
            next_user_input = next_inputs[0]
            cut_index: int | None = None
            for index in range(search_start, len(lines)):
                if _matches_turn(lines[index], next_user_input):
                    cut_index = index
                    break
            if cut_index is None:
                raise ValueError(
                    f"Cannot align context with wire turn {turn_index}: the next turn's "
                    "user message is missing from context.jsonl (the context was likely "
                    "compacted). Refusing to fork a desynchronized session."
                )
            if last_selected_index is None:
                raise ValueError(
                    f"Cannot align context with wire turn {turn_index}: the turn's own "
                    "user message is missing from context.jsonl (the context was likely "
                    "compacted at or after this turn). Refusing to fork a desynchronized "
                    "session."
                )
            candidate = lines[:cut_index]
        else:
            # Forking at the last real turn keeps the trailing context, unless a
            # later slash turn may have written its own context messages (skill
            # slash commands do), in which case the boundary is unknown.
            if later_slash_turns:
                raise ValueError(
                    f"Cannot bound context at wire turn {turn_index}: later slash turns "
                    "may have written context messages. Refusing to fork a desynchronized "
                    "session."
                )
            candidate = lines
        return candidate

    result = []
    current_turn = -1
    for line in lines:
        try:
            record = json.loads(line, strict=False)
        except json.JSONDecodeError:
            continue
        if not isinstance(record, dict):
            continue
        if record.get("role") == "user" and not _is_checkpoint_user_message(record):
            current_turn += 1
            if current_turn > turn_index:
                break
        if current_turn <= turn_index:
            result.append(line)
    return result


# ---------------------------------------------------------------------------
# Full fork operation
# ---------------------------------------------------------------------------


async def fork_session(
    source_session_dir: Path,
    work_dir: Any,  # KaosPath
    turn_index: int | None = None,
    title_prefix: str = "Fork",
    source_title: str | None = None,
) -> str:
    """Fork a session, creating a new session with history up to the given turn.

    Args:
        source_session_dir: Path to the source session directory.
        work_dir: The KaosPath work directory.
        turn_index: 0-based turn index (inclusive). If None, copy all turns.
        title_prefix: Prefix for the forked session title.
        source_title: Title of the source session (used for the fork title).

    Returns:
        The new session ID.

    Raises:
        ValueError: If turn_index is out of range, the source session is missing its
            wire.jsonl/context.jsonl, or the context cannot be aligned with the wire
            (e.g. it was compacted after the fork point).
    """
    from kimo_cli.session import Session as KimoCLISession

    # Blocking reads/truncation run off the event loop (this coroutine is awaited
    # directly on the FastAPI loop). Raises ValueError before any session is
    # created, so a desynchronized fork never leaves a directory behind.
    wire_lines, context_lines = await asyncio.to_thread(
        _collect_fork_lines, source_session_dir, turn_index
    )

    new_session = await KimoCLISession.create(work_dir=work_dir)
    new_session_dir = new_session.dir

    try:
        await asyncio.to_thread(
            _materialize_fork,
            source_session_dir,
            new_session_dir,
            wire_lines,
            context_lines,
            title_prefix,
            source_title,
        )
    except BaseException:
        # Never leave a half-written, title-less session directory behind.
        shutil.rmtree(new_session_dir, ignore_errors=True)
        raise

    return new_session.id


def _collect_fork_lines(
    source_session_dir: Path, turn_index: int | None
) -> tuple[list[str], list[str]]:
    """Read (and truncate) the wire/context lines of the source session.

    Raises:
        ValueError: If either source file is missing, or the truncation fails.
    """
    wire_path = source_session_dir / "wire.jsonl"
    context_path = source_session_dir / "context.jsonl"
    for required in (wire_path, context_path):
        if not required.is_file():
            raise ValueError(f"source session is missing {required.name}")

    if turn_index is not None:
        truncated_wire_lines = truncate_wire_at_turn(wire_path, turn_index)
        truncated_context_lines = truncate_context_at_turn(
            context_path, turn_index, wire_path=wire_path
        )
    else:
        # Copy all content
        truncated_wire_lines = _read_all_lines(wire_path)
        truncated_context_lines = _read_all_lines(context_path)
    return truncated_wire_lines, truncated_context_lines


def _write_lines_atomic(path: Path, lines: list[str]) -> None:
    """Write lines to a unique temp file, fsync it, then atomically replace ``path``."""
    tmp_path = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            for line in lines:
                f.write(line + "\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def _materialize_fork(
    source_session_dir: Path,
    new_session_dir: Path,
    truncated_wire_lines: list[str],
    truncated_context_lines: list[str],
    title_prefix: str,
    source_title: str | None,
) -> None:
    """Write the forked session's files and state (blocking; run in a worker thread)."""
    # Copy referenced video files
    _copy_referenced_videos(source_session_dir, new_session_dir, truncated_wire_lines)

    # Write truncated wire.jsonl
    new_wire_path = new_session_dir / "wire.jsonl"
    _write_lines_atomic(new_wire_path, truncated_wire_lines)

    # Write truncated context.jsonl (overwrites the empty file from create()).
    # Compaction summaries carried over from the source are stripped of their
    # in-flight-state blocks (current_focus/active_issues/...): those describe
    # the source session's unfinished work, which a fork must not inherit.
    new_context_path = new_session_dir / "context.jsonl"
    _write_lines_atomic(
        new_context_path,
        [_strip_compaction_snapshot_line(line) for line in truncated_context_lines],
    )

    # Set title and inherit ownership (without owner_id the forked session is
    # filtered out of the session list for authenticated users — looks "killed")
    src_state = load_session_state(source_session_dir)
    if source_title is None:
        source_title = src_state.custom_title or "Untitled"

    fork_title = f"{title_prefix}: {source_title}"

    new_state = load_session_state(new_session_dir)
    new_state.custom_title = fork_title
    new_state.title_generated = True
    new_state.wire_mtime = new_wire_path.stat().st_mtime
    new_state.owner_id = src_state.owner_id
    save_session_state(new_state, new_session_dir)


def _read_all_lines(path: Path) -> list[str]:
    """Read all non-empty lines from a file."""
    if not path.exists():
        return []
    lines: list[str] = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            stripped = line.strip()
            if stripped:
                lines.append(stripped)
    return lines


def _copy_referenced_videos(
    source_dir: Path,
    new_session_dir: Path,
    wire_lines: list[str],
) -> None:
    """Copy video files referenced in the wire lines to the new session."""
    source_uploads = source_dir / "uploads"
    if not source_uploads.is_dir():
        return

    referenced_videos: set[str] = set()
    trailing_punct = ".,;:'。，；：、"
    for line in wire_lines:
        for match in re.finditer(r"uploads/([^\"\\<>\s]+)", line):
            # Strip URL query/fragment and trailing markdown punctuation (e.g.
            # the closing ')' of [v](uploads/a.mp4)) without eating balanced
            # parentheses that are part of the filename itself.
            fname = match.group(1).split("?", 1)[0].split("#", 1)[0].rstrip(trailing_punct)
            while (fname.endswith(")") and fname.count(")") > fname.count("(")) or (
                fname.endswith("]") and fname.count("]") > fname.count("[")
            ):
                fname = fname[:-1].rstrip(trailing_punct)
            mime, _ = mimetypes.guess_type(fname)
            if mime and mime.startswith("video/") and "/" not in fname and ".." not in fname:
                referenced_videos.add(fname)

    files_to_copy = [
        source_uploads / name for name in referenced_videos if (source_uploads / name).is_file()
    ]
    if files_to_copy:
        new_uploads = new_session_dir / "uploads"
        new_uploads.mkdir(parents=True, exist_ok=True)
        copied_names: list[str] = []
        for vf in files_to_copy:
            shutil.copy2(vf, new_uploads / vf.name)
            copied_names.append(vf.name)
        (new_uploads / ".sent").write_text(json.dumps(copied_names), encoding="utf-8")
