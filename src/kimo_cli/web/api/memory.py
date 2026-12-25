"""Memory API: persistent / session memory + recent summaries.

Authorization model:

- All persistent-memory operations are scoped to the *caller's own* user
  directory. Anonymous (static-token-only) callers operate on the
  ``__anonymous__`` bucket.
- ``GET /recent`` is read-only and scoped to the caller.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from pathlib import Path
from typing import Any, cast
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response, status
from fastapi.responses import StreamingResponse
from kosong.message import Message
from pydantic import BaseModel, Field, ValidationError

from kimo_cli.memory import (
    RECENT_FILENAME,
    MemoryEntry,
    SessionSummary,
    append_summary,
    delete_entry,
    get_persistent_memory_file,
    get_user_memory_dir,
    read_entries,
    read_recent_summaries,
    resolve_owner_id,
    update_entry,
    upsert_entry,
)
from kimo_cli.memory.archivist import (
    raw_tail_summary,
    summary_from_compaction_result,
)
from kimo_cli.memory.candidates import CANDIDATES_FILENAME, CandidateFile
from kimo_cli.memory.entry import MemoryKind
from kimo_cli.utils.logging import logger
from kimo_cli.web.store.sessions import load_session_by_id
from kimo_cli.web.user_auth import (
    get_current_user,
    require_current_user,
    require_current_user_sse,
)

router = APIRouter(prefix="/api/memory", tags=["memory"])

#: Strong references to the archive tasks nobody awaits; see the archive
#: endpoint below for why this is not optional.
_background_archives: set[asyncio.Task[None]] = set()

#: One archive per owner/session at a time. Without the guard two archives of
#: the same session overlap, and the older snapshot — summarized from an
#: earlier read of the context — can finish last and supersede the newer
#: result on disk.
_inflight_archives: dict[tuple[str, str], asyncio.Task[None]] = {}


def _release_inflight_archive(key: tuple[str, str], task: asyncio.Task[None]) -> None:
    """Drop the in-flight guard, but only while it still points at ``task``.

    Done callbacks are scheduled, not run inline: a task that finished (or was
    cancelled) can have its callback fire *after* a newer archive for the same
    key has already replaced it in the map. Popping unconditionally would
    remove the newer task's guard and let a third archive overlap it.
    """
    if _inflight_archives.get(key) is task:
        _inflight_archives.pop(key, None)


# ----------------------- helpers -----------------------


def _check_session_owner(
    session_id: UUID, user: dict[str, Any], session: Any | None = None
) -> None:
    """Refuse a session the caller may not access, per the /api/sessions policy.

    Delegates to :func:`may_access_session` so ownerless sessions and the
    work-dir allow-list are judged exactly as ``GET /api/sessions/{id}`` does.
    """
    from kimo_cli.web.api.sessions import may_access_session

    if session is None:
        session = load_session_by_id(session_id)
    if session is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session not found")
    if not may_access_session(session, user):
        # 404, matching /api/sessions/{id}: a 403 here and a 404 there answer
        # two different questions about the same id: "it exists and is not
        # yours" versus "no such session" — which hands back exactly the
        # existence the 404 convention is there to withhold.
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session not found")


def _caller_owner_id(user: dict[str, Any] | None) -> str:
    if user is None:
        return resolve_owner_id(None)
    return resolve_owner_id(user.get("id"))


# ----------------------- persistent memory (per-user) -----------------------


class PersistentEntry(BaseModel):
    id: str
    kind: MemoryKind
    content: str
    created_at: float
    updated_at: float | None = None

    @classmethod
    def from_entry(cls, e: MemoryEntry) -> PersistentEntry:
        return cls(
            id=e.id,
            kind=e.kind,
            content=e.content,
            created_at=e.created_at,
            updated_at=e.updated_at,
        )


class PossibleDuplicate(BaseModel):
    id: str
    content: str
    similarity: float


class PersistentWriteResult(PersistentEntry):
    """The stored entry, plus what the write did to get there.

    A write may fold into an entry that already existed, so the caller cannot
    assume the returned id is new. The extra fields are optional and the base
    shape is unchanged, so an existing client that just reads the entry keeps
    working.
    """

    merged: bool = False
    replaced: str | None = None
    similarity: float | None = None
    possible_duplicates: list[PossibleDuplicate] = Field(default_factory=list[PossibleDuplicate])


class PersistentAddRequest(BaseModel):
    kind: MemoryKind
    content: str = Field(min_length=1)


class PersistentUpdateRequest(BaseModel):
    content: str = Field(min_length=1)


@router.get("/persistent", summary="List the caller's persistent memory entries")
async def list_persistent(
    user: dict[str, Any] | None = Depends(get_current_user),  # noqa: B008
) -> list[PersistentEntry]:
    path = get_persistent_memory_file(_caller_owner_id(user))
    entries = await asyncio.to_thread(read_entries, path)
    return [PersistentEntry.from_entry(e) for e in entries]


@router.post("/persistent", summary="Add a persistent memory entry", status_code=201)
async def add_persistent(
    body: PersistentAddRequest,
    response: Response,
    user: dict[str, Any] | None = Depends(get_current_user),  # noqa: B008
) -> PersistentWriteResult:
    """Store a fact, folding it into a near-identical existing entry if one exists.

    Deduplication is not gated on confirmation here as it is on the tool path.
    The caller is the owner acting on their own data and sees the result
    immediately, whereas on the tool path the model chose the wording and the
    user may not be watching.
    """
    path = get_persistent_memory_file(_caller_owner_id(user))
    result = await asyncio.to_thread(
        upsert_entry,
        path,
        MemoryEntry(kind=body.kind, scope="persistent", content=body.content),
    )
    if result.merged:
        # Nothing was created, so do not keep claiming 201.
        response.status_code = status.HTTP_200_OK
    # Report what is on disk, not what we asked for: on a merge they differ.
    return PersistentWriteResult(
        **PersistentEntry.from_entry(result.entry).model_dump(),
        merged=result.merged,
        replaced=result.replaced_content,
        similarity=result.score if result.merged else None,
        possible_duplicates=[
            PossibleDuplicate(id=entry_id, content=content, similarity=score)
            for entry_id, content, score in result.advisories
        ],
    )


@router.put("/persistent/{entry_id}", summary="Update a persistent memory entry")
async def update_persistent(
    entry_id: str,
    body: PersistentUpdateRequest,
    user: dict[str, Any] | None = Depends(get_current_user),  # noqa: B008
) -> PersistentEntry:
    path = get_persistent_memory_file(_caller_owner_id(user))
    updated = await asyncio.to_thread(update_entry, path, entry_id, body.content)
    if updated is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Entry not found")
    return PersistentEntry.from_entry(updated)


@router.delete(
    "/persistent/{entry_id}",
    summary="Delete a persistent memory entry",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_persistent(
    entry_id: str,
    user: dict[str, Any] | None = Depends(get_current_user),  # noqa: B008
) -> None:
    path = get_persistent_memory_file(_caller_owner_id(user))
    if not await asyncio.to_thread(delete_entry, path, entry_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Entry not found")


# --------------------------- suggested memories ----------------------------
#
# Extraction proposes; a person decides. The agent has had `promote` and
# `dismiss` since the tool existed, and the preamble lists what is waiting —
# but it raises a suggestion only when the subject comes up, which is the
# right default and leaves anything off-topic queued until it expires. Five
# proposals sat here for two days for exactly that reason, and there was no
# way for their owner to see them without asking the agent first.


class CandidateView(BaseModel):
    id: str
    kind: MemoryKind
    content: str
    key: str | None = None
    created_at: float
    session_id: str | None = None


def _candidate_file(user: dict[str, Any] | None) -> CandidateFile:
    return CandidateFile(get_user_memory_dir(_caller_owner_id(user)) / CANDIDATES_FILENAME)


@router.get("/candidates", summary="List memories awaiting the caller's decision")
async def list_candidates(
    user: dict[str, Any] | None = Depends(get_current_user),  # noqa: B008
) -> list[CandidateView]:
    candidates = await asyncio.to_thread(_candidate_file(user).read)
    return [CandidateView(**c.model_dump()) for c in candidates]


@router.post(
    "/candidates/{candidate_id}/promote",
    summary="Keep a suggested memory",
    status_code=status.HTTP_201_CREATED,
)
async def promote_candidate(
    candidate_id: str,
    response: Response,
    user: dict[str, Any] | None = Depends(get_current_user),  # noqa: B008
) -> PersistentWriteResult:
    """Move a suggestion into persistent memory.

    Written first and taken off the queue second, as on the tool path: if the
    write fails the suggestion is still there to decide on again, where the
    other order would drop it silently.

    No separate confirmation. The caller is the owner acting on their own data
    and pressing the button is the decision — the gate this package cares about
    is that nothing arrives here without one.
    """
    queue = _candidate_file(user)
    wanted = candidate_id.strip().lower()
    candidates = await asyncio.to_thread(queue.read)
    candidate = next((c for c in candidates if c.id.lower() == wanted), None)
    if candidate is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No such suggestion. It may have been promoted, dismissed, or expired.",
        )

    result = await asyncio.to_thread(
        upsert_entry,
        get_persistent_memory_file(_caller_owner_id(user)),
        MemoryEntry(
            kind=candidate.kind,
            scope="persistent",
            content=candidate.content,
            key=candidate.key,
        ),
    )
    await asyncio.to_thread(queue.take, candidate.id)
    if result.merged:
        response.status_code = status.HTTP_200_OK
    return PersistentWriteResult(
        **PersistentEntry.from_entry(result.entry).model_dump(),
        merged=result.merged,
        replaced=result.replaced_content,
        similarity=result.score if result.merged else None,
        possible_duplicates=[
            PossibleDuplicate(id=entry_id, content=content, similarity=score)
            for entry_id, content, score in result.advisories
        ],
    )


@router.delete(
    "/candidates/{candidate_id}",
    summary="Discard a suggested memory",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def dismiss_candidate(
    candidate_id: str,
    user: dict[str, Any] | None = Depends(get_current_user),  # noqa: B008
) -> None:
    """Nothing was stored, so nothing is lost — the suggestion just stops being offered."""
    wanted = candidate_id.strip().lower()
    queue = _candidate_file(user)
    candidates = await asyncio.to_thread(queue.read)
    match = next((c for c in candidates if c.id.lower() == wanted), None)
    if match is None or await asyncio.to_thread(queue.take, match.id) is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No such suggestion")


# ----------------------- recent summaries (read-only) -----------------------


class RecentSummaryView(BaseModel):
    id: str
    session_id: str
    created_at: float
    trigger: str
    summary: str
    work_dir: str | None = None

    @classmethod
    def from_summary(cls, s: SessionSummary) -> RecentSummaryView:
        return cls(
            id=s.id,
            session_id=s.session_id,
            created_at=s.created_at,
            trigger=s.trigger,
            summary=s.summary,
            work_dir=s.work_dir,
        )


@router.get("/recent", summary="List the caller's recent session summaries")
async def list_recent(
    limit: int = 50,
    user: dict[str, Any] | None = Depends(get_current_user),  # noqa: B008
) -> list[RecentSummaryView]:
    if limit <= 0:
        limit = 50
    if limit > 200:
        limit = 200
    path = get_user_memory_dir(_caller_owner_id(user)) / RECENT_FILENAME
    summaries = await asyncio.to_thread(read_recent_summaries, path, limit=limit)
    return [RecentSummaryView.from_summary(s) for s in summaries]


# ----------------------- on-demand archive -----------------------

# Special "role" markers used in context.jsonl that are not real Messages.
_CONTEXT_NON_MESSAGE_ROLES = frozenset({"_system_prompt", "_usage", "_checkpoint"})

# Need at least this many messages in history before a manual summary is worth
# producing — anything shorter is just the raw turn(s) verbatim.
_MIN_HISTORY_FOR_MANUAL_ARCHIVE = 2


def _load_context_messages(path: Path) -> list[Message]:
    """Read ``context.jsonl`` and return the validated ``Message`` records.

    Skips internal ``_system_prompt`` / ``_usage`` / ``_checkpoint`` records and
    silently drops malformed lines (logged at warning level).
    """
    if not path.is_file():
        return []
    out: list[Message] = []
    with open(path, encoding="utf-8") as f:
        for line_no, raw in enumerate(f, start=1):
            line = raw.strip()
            if not line:
                continue
            try:
                obj = json.loads(line, strict=False)
            except json.JSONDecodeError as exc:
                logger.warning(
                    "Skipping malformed context line {n} in {p}: {e}",
                    n=line_no,
                    p=path,
                    e=exc,
                )
                continue
            if not isinstance(obj, dict):
                continue
            obj_dict = cast(dict[str, Any], obj)
            role = obj_dict.get("role")
            # A non-string role (e.g. ``[]``) would raise TypeError on the
            # frozenset lookup, outside the try below, and abort the whole load.
            if isinstance(role, str) and role in _CONTEXT_NON_MESSAGE_ROLES:
                continue
            try:
                out.append(Message.model_validate(obj_dict))
            except ValidationError as exc:
                logger.warning(
                    "Skipping invalid context message line {n} in {p}: {e}",
                    n=line_no,
                    p=path,
                    e=exc,
                )
    return out


def _summary_from_compaction_result(result: Any) -> str:
    """Extract summary text only when compaction actually produced a summary.

    Delegates to ``archivist.summary_from_compaction_result``, which returns
    ``""`` on a no-op compaction result so callers fall back to
    ``raw_tail_summary`` instead of archiving only the first message.
    """
    return summary_from_compaction_result(result)


async def _summarize_via_llm(history: list[Message]) -> str:
    """Run a one-shot SimpleCompaction over ``history`` and return summary text.

    Constructs an LLM from the configured default provider/model. Returns ""
    on any failure or if no default LLM is configured — caller falls back to
    ``raw_tail_summary``.
    """
    from kimo_cli.auth.oauth import OAuthManager
    from kimo_cli.config import load_config
    from kimo_cli.llm import create_llm
    from kimo_cli.soul.compaction import SimpleCompaction

    try:
        config = await asyncio.to_thread(load_config)
    except Exception:
        logger.warning("memory archive: load_config failed", exc_info=True)
        return ""
    model_name = config.default_model
    if not model_name or model_name not in config.models:
        return ""
    model_config = config.models[model_name]
    provider_config = config.providers.get(model_config.provider)
    if provider_config is None:
        return ""

    try:
        oauth = await asyncio.to_thread(OAuthManager, config)
    except Exception:
        # Constructing the manager loads tokens, may migrate them and writes
        # config — blocking I/O that can fail. The docstring promises "" on any
        # failure, so the archive falls back to raw_tail_summary instead.
        logger.warning("memory archive: oauth init failed", exc_info=True)
        return ""
    try:
        await oauth.ensure_fresh()
    except Exception:
        logger.warning("memory archive: oauth refresh failed", exc_info=True)

    try:
        llm = create_llm(provider_config, model_config, oauth=oauth)
        if llm is None:
            return ""
        result = await SimpleCompaction().compact(history, llm)
        return _summary_from_compaction_result(result)
    except Exception:
        logger.warning("memory archive: LLM summary failed", exc_info=True)
        return ""


class ArchiveAccepted(BaseModel):
    session_id: str
    status: str = Field(default="queued")


class MemoryEventBus:
    """In-process pub/sub for per-user memory events.

    Multi-tab safe (a user can have multiple SSE connections; each is its own
    queue). Not durable across server restarts — frontend has a safety timeout
    that reconciles stuck in-flight states.
    """

    def __init__(self) -> None:
        self._subs: dict[str, list[asyncio.Queue[dict[str, Any]]]] = {}

    def subscribe(self, owner_id: str) -> asyncio.Queue[dict[str, Any]]:
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=64)
        self._subs.setdefault(owner_id, []).append(queue)
        return queue

    def unsubscribe(self, owner_id: str, queue: asyncio.Queue[dict[str, Any]]) -> None:
        queues = self._subs.get(owner_id)
        if not queues:
            return
        with contextlib.suppress(ValueError):
            queues.remove(queue)
        if not queues:
            self._subs.pop(owner_id, None)

    def publish(self, owner_id: str, event: dict[str, Any]) -> None:
        for queue in list(self._subs.get(owner_id, ())):
            try:
                queue.put_nowait(event)
            except asyncio.QueueFull:
                logger.warning("memory event bus: dropped event for {o} (queue full)", o=owner_id)


_BUS = MemoryEventBus()


def _stored_summary_for(path: Path, session_id: str, summary_text: str) -> SessionSummary | None:
    """The on-disk record to report when an append dropped its input as a repeat.

    Prefers an exact match on *summary_text* (this session's among them); only
    when no record carries that text does this session's latest record win.
    """
    records = read_recent_summaries(path)
    exact = [s for s in records if s.summary == summary_text]
    own_exact = [s for s in exact if s.session_id == session_id]
    if own_exact:
        return own_exact[-1]
    if exact:
        return exact[-1]
    own = [s for s in records if s.session_id == session_id]
    if own:
        return own[-1]
    return None


async def _run_archive_in_background(
    session_id: UUID,
    owner_id: str,
    history: list[Message],
    work_dir: str | None,
) -> None:
    """Summarize ``history`` and append the result to the user's recent.jsonl.

    Always publishes either an ``archive.completed`` or ``archive.failed`` event
    to the user's SSE bus. Never raises.
    """
    try:
        summary_text = (await _summarize_via_llm(history)).strip()
        if not summary_text:
            summary_text = raw_tail_summary(history).strip()
        if not summary_text:
            raise RuntimeError("Failed to produce any summary text")

        summary = SessionSummary(
            session_id=str(session_id),
            trigger="manual",
            summary=summary_text,
            work_dir=work_dir,
        )
        recent_path = get_user_memory_dir(owner_id) / RECENT_FILENAME
        # append_summary rewrites/trims recent.jsonl and _stored_summary_for
        # reads the whole file back: blocking file I/O, off the event loop
        # like every other store call in this module.
        append_result = await asyncio.to_thread(append_summary, recent_path, summary)
        # The store may have folded this into the session's existing record, or
        # dropped it as an exact repeat. Report what is actually on disk, never
        # the incoming object — on an exact repeat it was not written, and the
        # UI must not add a row that no longer exists on the next refetch.
        stored = append_result.stored
        if stored is None:
            stored = await asyncio.to_thread(
                _stored_summary_for, recent_path, str(session_id), summary_text
            )
            if stored is None:
                raise RuntimeError("Archive added nothing and no stored record was found")
        _BUS.publish(
            owner_id,
            {
                "type": "archive.completed",
                "session_id": str(session_id),
                "deduplicated": append_result.stored is None,
                "summary": RecentSummaryView.from_summary(stored).model_dump(mode="json"),
            },
        )
    except Exception as exc:
        logger.warning("memory archive: background task failed", exc_info=True)
        _BUS.publish(
            owner_id,
            {
                "type": "archive.failed",
                "session_id": str(session_id),
                "error": str(exc) or "Archive failed",
            },
        )


@router.post(
    "/sessions/{session_id}/archive",
    summary="Queue a summary of the session in the background",
    status_code=status.HTTP_202_ACCEPTED,
)
async def archive_session(
    session_id: UUID,
    user: dict[str, Any] = Depends(require_current_user),  # noqa: B008
) -> ArchiveAccepted:
    """Kick off a manual archive job and return immediately.

    Validation (existence, ownership, minimum history) runs synchronously so
    4xx errors surface in the original HTTP response. The actual LLM
    summarization runs in :func:`_run_archive_in_background`; completion or
    failure is pushed to the caller's SSE channel at ``GET /api/memory/events``.
    """
    session = await asyncio.to_thread(load_session_by_id, session_id)
    if session is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Session not found")
    await asyncio.to_thread(_check_session_owner, session_id, user, session)

    history = await asyncio.to_thread(_load_context_messages, session.kimo_cli_session.context_file)
    if len(history) < _MIN_HISTORY_FOR_MANUAL_ARCHIVE:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            detail="Session has too little conversation history to summarize",
        )

    work_dir_str: str | None = None
    try:
        work_dir_str = str(session.kimo_cli_session.work_dir)
    except Exception:
        work_dir_str = None

    owner_id = _caller_owner_id(user)
    key = (owner_id, str(session_id))
    running = _inflight_archives.get(key)
    if running is not None and not running.done():
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail="An archive is already running for this session; wait for it to finish.",
        )
    # Hold the reference. asyncio keeps only a weak one, so a task nobody
    # awaits can be garbage-collected while it runs — the archive disappears
    # mid-flight and neither archive.completed nor archive.failed is ever
    # delivered.
    task = asyncio.create_task(
        _run_archive_in_background(session_id, owner_id, history, work_dir_str)
    )
    _background_archives.add(task)
    task.add_done_callback(_background_archives.discard)
    _inflight_archives[key] = task
    task.add_done_callback(lambda done: _release_inflight_archive(key, done))
    return ArchiveAccepted(session_id=str(session_id))


@router.get("/events", summary="Stream memory events for the caller")
async def memory_events(
    user: dict[str, Any] = Depends(require_current_user_sse),  # noqa: B008
) -> StreamingResponse:
    """Server-Sent Events stream of memory events for the calling user.

    Currently emits ``archive.completed`` and ``archive.failed`` events for
    manual archive jobs the caller has started. Auto-archives that happen in
    the worker process are not pushed here (different process); the frontend
    discovers them by polling ``GET /api/memory/recent``.

    Authentication: prefer cookie ``kimo_session``; falls back to ``?token=``
    query param so browser ``EventSource`` (which cannot send headers) works.
    """
    owner_id = _caller_owner_id(user)
    queue = _BUS.subscribe(owner_id)

    async def gen():
        try:
            yield ": connected\n\n"
            while True:
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=15.0)
                    yield f"data: {json.dumps(event)}\n\n"
                except TimeoutError:
                    yield ": ping\n\n"
        finally:
            _BUS.unsubscribe(owner_id, queue)

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "X-Accel-Buffering": "no",
        },
    )
