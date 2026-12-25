"""Sessions API routes."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import contextvars
import json
import mimetypes
import os
import shutil
import threading
import time
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, cast
from urllib.parse import quote
from uuid import UUID, uuid4
from weakref import WeakKeyDictionary

from fastapi import APIRouter, Depends, HTTPException, Request, UploadFile, status
from fastapi.responses import FileResponse, Response, StreamingResponse
from kaos.path import KaosPath
from pydantic import BaseModel, Field
from starlette.requests import HTTPConnection
from starlette.websockets import WebSocket, WebSocketDisconnect

from kimo_cli import logger
from kimo_cli.agentspec import builtin_agent_file, discover_user_agent_specs
from kimo_cli.background.status_counts import background_status_counts
from kimo_cli.metadata import load_metadata, save_metadata
from kimo_cli.session import Session as KimoCLISession
from kimo_cli.share import get_share_dir
from kimo_cli.utils.subprocess_env import get_clean_env
from kimo_cli.web.auth import (
    is_origin_allowed,
    is_private_ip,
    parse_bearer_token,
    verify_token,
)
from kimo_cli.web.models import (
    GenerateTitleRequest,
    GenerateTitleResponse,
    GitDiffStats,
    GitFileDiff,
    Session,
    SessionStatus,
    UpdateSessionRequest,
)
from kimo_cli.web.runner.container import ContainerRunner
from kimo_cli.web.runner.messages import new_session_status_message, send_history_complete
from kimo_cli.web.runner.process import KimoCLIRunner
from kimo_cli.web.session_owner import read_session_owner, write_session_owner
from kimo_cli.web.store.sessions import (
    JointSession,
    invalidate_sessions_cache,
    load_session_by_id,
    load_sessions_page,
    run_auto_archive,
    session_last_activity,
)
from kimo_cli.wire.jsonrpc import (
    JSONRPCInMessageAdapter,
    JSONRPCPromptMessage,
)
from kimo_cli.wire.serde import deserialize_wire_message
from kimo_cli.wire.types import is_request

router = APIRouter(prefix="/api/sessions", tags=["sessions"])
work_dirs_router = APIRouter(prefix="/api/work-dirs", tags=["work-dirs"])
agents_router = APIRouter(prefix="/api/agents", tags=["agents"])

# Constants
MAX_UPLOAD_SIZE = 100 * 1024 * 1024  # 100 MiB
MAX_DOWNLOAD_SIZE = 100 * 1024 * 1024  # 100 MiB, enforced inside the container too
CONTAINER_FILE_CHUNK_SIZE = 1024 * 1024
# Directory listings arrive as a single JSON line; allow far more than the
# asyncio StreamReader default (64 KiB) before readline() gives up.
CONTAINER_RESPONSE_LINE_LIMIT = 16 * 1024 * 1024
DEFAULT_MAX_PUBLIC_PATH_DEPTH = 6
SENSITIVE_PATH_PARTS = {
    "id_rsa",
    "id_ed25519",
    "known_hosts",
    "credentials",
    ".aws",
    ".ssh",
    ".gnupg",
    ".kube",
    ".npmrc",
    ".pypirc",
    ".netrc",
}
SENSITIVE_PATH_EXTENSIONS = {
    ".pem",
    ".key",
    ".p12",
    ".pfx",
    ".kdbx",
    ".der",
}
# Home directory patterns to detect if resolved path escapes to sensitive locations
SENSITIVE_HOME_PATHS = {
    ".ssh",
    ".gnupg",
    ".aws",
    ".kube",
}


def sanitize_filename(filename: str) -> str:
    """Remove potentially dangerous characters from filename."""
    # Keep only alphanumeric, dots, underscores, hyphens, and spaces
    safe = "".join(c for c in filename if c.isalnum() or c in "._- ")
    return safe.strip() or "unnamed"


def get_runner(req: Request) -> KimoCLIRunner:
    """Get the KimoCLIRunner from the FastAPI app state."""
    return req.app.state.runner


def get_runner_ws(ws: WebSocket) -> KimoCLIRunner:
    """Get the KimoCLIRunner from the FastAPI app state (for WebSocket routes)."""
    return ws.app.state.runner


def _allowed_work_dir_roots(user: dict[str, Any]) -> list[Path]:
    """Return the directory trees an authenticated deployment exposes to a user.

    ``KIMO_WEB_ALLOWED_WORK_DIRS`` is an ``os.pathsep``-separated allowlist.
    ``KIMO_DEFAULT_WORK_DIR`` remains allowed for backwards compatibility. With
    neither setting, each user gets an isolated workspace below the share dir.
    A ``{user_id}`` placeholder in either setting permits per-user roots.
    """
    configured = os.environ.get("KIMO_WEB_ALLOWED_WORK_DIRS", "")
    root_values = [value for value in configured.split(os.pathsep) if value.strip()]
    default_dir = os.environ.get("KIMO_DEFAULT_WORK_DIR")
    if default_dir:
        root_values.insert(0, default_dir)
    if not root_values:
        root_values.append(str(get_share_dir() / "workspaces" / "{user_id}"))

    user_id = quote(str(user["id"]), safe="")
    return [
        Path(value.replace("{user_id}", user_id)).expanduser().resolve() for value in root_values
    ]


def may_access_work_dir(work_dir: str | Path, user: dict[str, Any] | None) -> bool:
    """Apply directory authorization only to genuinely multi-user identities.

    Anonymous/static-token and ``local_owner`` callers retain the single-user
    directory picker. Admins already have cross-session access and keep it.
    Other authenticated users may select only an allowed root or a descendant;
    this is an application-level boundary, not a reliance on service-account
    OS permissions.
    """
    if user is None or user.get("auth_mode") == "local" or user.get("role") == "admin":
        return True
    path = Path(work_dir).expanduser().resolve()
    return any(path.is_relative_to(root) for root in _allowed_work_dir_roots(user))


def _ensure_work_dir_allowed(work_dir: Path, user: dict[str, Any] | None) -> None:
    if may_access_work_dir(work_dir, user):
        return
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail=(
            "Working directory is outside the allowed roots. "
            "Configure KIMO_WEB_ALLOWED_WORK_DIRS to grant access."
        ),
    )


def ensure_session_access(session: Session, connection: HTTPConnection) -> None:
    """Refuse a session that belongs to somebody else.

    Listing has always filtered by owner. The per-session routes checked
    nothing at all, so in a multi-user deployment any logged-in user who knew
    (or guessed, or once saw) another user's session id could read that user's
    work-dir files, fork the session, retitle it, or delete it.

    A session with no owner stays reachable by a caller who is not logged in —
    single-user installs, static-token deployments, and everything created
    before multi-user existed, where the middleware is the only gate there is.
    A *logged-in* caller does not get that exception: list_sessions already
    hides ownerless sessions from them, so allowing one to be opened by id only
    widened access without giving anybody back their own history.

    404 rather than 403, so the answer does not confirm the id.
    """
    from kimo_cli.web.user_auth import user_from_connection

    try:
        user = user_from_connection(connection)
    except Exception:  # pragma: no cover - defensive
        logger.debug("Session owner lookup failed")
        user = None

    if may_access_session(session, user):
        return

    raise HTTPException(
        status_code=status.HTTP_404_NOT_FOUND,
        detail="Session not found",
    )


def may_access_session(session: Session, user: dict[str, Any] | None) -> bool:
    """The access rule itself, so HTTP and the socket cannot drift apart.

    The socket carried its own copy of this and skipped the check entirely for
    an ownerless session — which is exactly the case the HTTP side denies a
    logged-in caller. A session hidden from someone's list was still
    streamable to them by id.
    """
    if user is not None and user.get("role") == "admin":
        return True
    owner_id = getattr(session, "owner_id", None)
    if owner_id is None:
        owner_allowed = user is None
    else:
        owner_allowed = user is not None and user.get("id") == owner_id
    if not owner_allowed:
        return False
    work_dir = getattr(session, "work_dir", None)
    return work_dir is None or may_access_work_dir(work_dir, user)


def get_editable_session(
    session_id: UUID,
    runner: KimoCLIRunner,
    connection: HTTPConnection,
) -> JointSession:
    """Get a session and verify the caller may edit it and it's not busy."""
    session = load_session_by_id(session_id)
    if session is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Session not found",
        )
    ensure_session_access(session, connection)
    # Check if session is busy
    session_process = runner.get_session(session_id)
    if session_process and session_process.is_busy:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Session is busy. Please wait for it to complete before modifying.",
        )
    return session


def _relative_parts(path: Path) -> list[str]:
    return [part for part in path.parts if part not in {"", "."}]


def _is_sensitive_relative_path(rel_path: Path) -> bool:
    parts = _relative_parts(rel_path)
    for part in parts:
        if part.startswith("."):
            return True
        if part.lower() in SENSITIVE_PATH_PARTS:
            return True
    return rel_path.suffix.lower() in SENSITIVE_PATH_EXTENSIONS


def _contains_symlink(path: Path, base: Path) -> bool:
    """Check if any component of the path (relative to base) is a symlink."""
    try:
        current = base
        rel_parts = path.relative_to(base).parts
        for part in rel_parts:
            current = current / part
            if current.is_symlink():
                return True
    except (ValueError, OSError):
        return True
    return False


def _is_path_in_sensitive_location(path: Path) -> bool:
    """Check if resolved path points to a sensitive location (e.g., ~/.ssh, ~/.aws)."""
    try:
        home = Path.home()
        if path.is_relative_to(home):
            rel_to_home = path.relative_to(home)
            first_part = rel_to_home.parts[0] if rel_to_home.parts else ""
            if first_part in SENSITIVE_HOME_PATHS:
                return True
    except (ValueError, RuntimeError):
        pass
    return False


def _ensure_public_file_access_allowed(
    rel_path: Path,
    restrict_sensitive_apis: bool,
    max_path_depth: int = DEFAULT_MAX_PUBLIC_PATH_DEPTH,
) -> None:
    if not restrict_sensitive_apis:
        return
    rel_parts = _relative_parts(rel_path)
    if len(rel_parts) > max_path_depth:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Path too deep for public access "
            f"(max depth: {max_path_depth}, current: {len(rel_parts)}).",
        )
    if _is_sensitive_relative_path(rel_path):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Access to sensitive files is disabled.",
        )


def _read_wire_lines(wire_file: Path) -> list[str]:
    """Read and parse wire.jsonl into JSONRPC event strings (runs in thread)."""
    result: list[str] = []
    with open(wire_file, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
                if not isinstance(record, dict):
                    continue
                record = cast(dict[str, Any], record)
                record_type = record.get("type")
                if isinstance(record_type, str) and record_type == "metadata":
                    continue
                message_raw = record.get("message")
                if not isinstance(message_raw, dict):
                    continue
                message_raw = cast(dict[str, Any], message_raw)
                message = deserialize_wire_message(message_raw)
                _is_req = is_request(message)
                event_msg: dict[str, Any] = {
                    "jsonrpc": "2.0",
                    "method": "request" if _is_req else "event",
                    "params": message_raw,
                }
                ts = record.get("timestamp")
                if isinstance(ts, (int, float)):
                    event_msg["timestamp"] = ts
                if _is_req:
                    # JSON-RPC requests require a top-level ``id`` so the
                    # client can correlate its response.  Use the request's
                    # own ``id`` field (e.g. ApprovalRequest.id,
                    # QuestionRequest.id).  Note: ``message_raw`` wraps data
                    # as ``{"type": ..., "payload": {...}}`` so the id lives
                    # on the deserialized object, not at the raw dict top level.
                    event_msg["id"] = message.id
                result.append(json.dumps(event_msg, ensure_ascii=False))
            except (json.JSONDecodeError, KeyError, ValueError, TypeError):
                continue
    return result


async def replay_history(ws: WebSocket, session_dir: Path) -> None:
    """Replay historical wire messages from wire.jsonl to a WebSocket.

    Raises on failure. Swallowing here would hand the caller a truncated
    replay that it then announced as complete, and the client -- which had
    already emptied its message list when the first replayed frame arrived --
    would keep the gap as its permanent view until the session was reopened.
    The caller decides whether to send ``history_complete``.
    """
    wire_file = session_dir / "wire.jsonl"
    if not await asyncio.to_thread(wire_file.exists):
        return

    lines = await asyncio.to_thread(_read_wire_lines, wire_file)
    for event_text in lines:
        await ws.send_text(event_text)


@router.get("/", summary="List all sessions")
async def list_sessions(
    request: Request,
    runner: KimoCLIRunner = Depends(get_runner),
    limit: int = 100,
    offset: int = 0,
    q: str | None = None,
    archived: bool | None = None,
    all: bool = False,
) -> list[Session]:
    """List sessions with optional pagination and search.

    Args:
        limit: Maximum number of sessions to return (default 100, max 500).
        offset: Number of sessions to skip (default 0).
        q: Optional search query to filter by title or work_dir.
        archived: Filter by archived status.
            - None (default): Only return non-archived sessions.
            - True: Only return archived sessions.
        all: Admin-only flag; when True, return sessions for all users.
    """
    from kimo_cli.web.user_auth import get_current_user as _get_current_user

    if limit <= 0:
        limit = 100
    if limit > 500:
        limit = 500
    if offset < 0:
        offset = 0

    # Run auto-archive in background (throttled internally, runs at most once per 5 minutes)
    await asyncio.to_thread(run_auto_archive)

    current_user = _get_current_user(request)

    # Who this caller may see, decided before the page is cut rather than
    # after. Filtering the returned page paged across everybody's sessions: a
    # user asking for the first 100 got however many of their own happened to
    # fall inside the global first 100, and offset=100 skipped a hundred other
    # people's sessions rather than a hundred of theirs — so their history
    # looked truncated and pages came back empty with more still to come.
    owner_filter: Callable[[str | None], bool] | None = None
    if current_user is not None:
        is_admin = current_user.get("role") == "admin"
        if not is_admin or not all:
            _mine = current_user["id"]

            def _owner_filter(owner: str | None, _mine: str = _mine) -> bool:
                return owner == _mine

            owner_filter = _owner_filter
    else:
        # Unauthenticated (static-token-only) callers may only see ownerless sessions.
        def _ownerless_filter(owner: str | None) -> bool:
            return owner is None

        owner_filter = _ownerless_filter

    sessions = await asyncio.to_thread(
        load_sessions_page,
        limit=limit,
        offset=offset,
        query=q,
        archived=archived,
        owner_filter=owner_filter,
    )

    # Resolve every session's background counts in parallel: awaiting one
    # worker-thread round-trip per session serialized up to `limit` waits.
    async def _counts(session_dir: Any) -> tuple[int, int]:
        if session_dir is None:
            return 0, 0
        return await asyncio.to_thread(background_status_counts, Path(session_dir))

    counts = await asyncio.gather(*(_counts(session.session_dir) for session in sessions))

    for session, (background_tasks, background_interrupted) in zip(sessions, counts, strict=True):
        session_process = runner.get_session(session.session_id)
        session.is_running = session_process is not None and session_process.is_running
        if session_process:
            session.status = session_process.status.model_copy(
                update={
                    "background_tasks": background_tasks,
                    "background_interrupted": background_interrupted,
                }
            )
        elif background_tasks or background_interrupted:
            # No live process: surface background state with a synthetic status
            # so the list can still show running or interrupted tasks.
            session.status = SessionStatus(
                session_id=session.session_id,
                state="stopped",
                seq=0,
                worker_id=None,
                reason=None,
                detail=None,
                updated_at=datetime.now(UTC),
                background_tasks=background_tasks,
                background_interrupted=background_interrupted,
            )
        else:
            session.status = None
    return cast(list[Session], sessions)


@router.get("/activity", summary="Stream the run state of the caller's sessions")
async def session_activity(
    request: Request,
    runner: KimoCLIRunner = Depends(get_runner),
) -> StreamingResponse:
    """Server-Sent Events: one ``snapshot`` on connect, then an ``activity`` per change.

    The page streams one session over its socket and polls the list for the
    rest — not at all while hidden — so a session that finished, or stopped to
    ask for an approval, went unnoticed. This carries every change.

    Only the caller's own sessions, as the default session list shows them;
    an admin is not alerted about other people's work. Registered ahead of
    ``/{session_id}``, which would otherwise take ``activity`` for an id.
    ``?token=`` is accepted because ``EventSource`` cannot send headers.
    """
    from kimo_cli.web.user_auth import get_current_user_sse

    user = await asyncio.to_thread(get_current_user_sse, request)
    mine = user["id"] if user is not None else None
    owners: dict[UUID, bool] = {}

    async def visible(session_id: UUID) -> bool:
        if session_id not in owners:
            session = await asyncio.to_thread(load_session_by_id, session_id)
            owners[session_id] = session is not None and getattr(session, "owner_id", None) == mine
        return owners[session_id]

    # Subscribed before the snapshot is taken, so no change falls between the
    # two; the page drops anything not newer than what it already holds.
    queue = runner.activity.subscribe()

    async def gen():
        try:
            snapshot = [
                activity.model_dump(mode="json")
                for activity in runner.activity_snapshot()
                if await visible(activity.session_id)
            ]
            yield f"data: {json.dumps({'type': 'snapshot', 'sessions': snapshot})}\n\n"
            while True:
                try:
                    activity = await asyncio.wait_for(queue.get(), timeout=15.0)
                except TimeoutError:
                    yield ": ping\n\n"
                    continue
                if await visible(activity.session_id):
                    event = {"type": "activity", **activity.model_dump(mode="json")}
                    yield f"data: {json.dumps(event)}\n\n"
        finally:
            runner.activity.unsubscribe(queue)

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"},
    )


@router.get("/{session_id}", summary="Get session")
async def get_session(
    session_id: UUID,
    http_request: Request,
    runner: KimoCLIRunner = Depends(get_runner),
) -> Session | None:
    """Get a session by ID."""
    session = await asyncio.to_thread(load_session_by_id, session_id)
    if session is not None:
        ensure_session_access(session, http_request)
        session_process = runner.get_session(session_id)
        session.is_running = session_process is not None and session_process.is_running
        background_tasks = background_interrupted = 0
        if session.session_dir is not None:
            background_tasks, background_interrupted = await asyncio.to_thread(
                background_status_counts, Path(session.session_dir)
            )
        if session_process:
            session.status = session_process.status.model_copy(
                update={
                    "background_tasks": background_tasks,
                    "background_interrupted": background_interrupted,
                }
            )
        elif background_tasks or background_interrupted:
            # Mirror list_sessions: surface background state without a live process.
            session.status = SessionStatus(
                session_id=session.session_id,
                state="stopped",
                seq=0,
                worker_id=None,
                reason=None,
                detail=None,
                updated_at=datetime.now(UTC),
                background_tasks=background_tasks,
                background_interrupted=background_interrupted,
            )
        else:
            session.status = None
    return session


COMPUTER_SESSION_TITLE = "电脑操作"
"""Name of the session created from the 电脑操作 entry."""

COMPUTER_WORKSPACE_NAME = "cua_workspace"
"""Directory name of the computer-use workspace (inside the startup directory)."""


def _is_computer_workspace(path: str | Path) -> bool:
    """True for any cua_workspace directory, old (app data) or new (startup dir)."""
    return Path(path).name == COMPUTER_WORKSPACE_NAME


def _startup_dir_for(request: Request, user: dict[str, Any] | None = None) -> Path:
    """The directory the UI calls "startup": last work dir, else the app default.

    Mirrors ``GET /api/work-dirs/startup`` so the computer-use workspace lands
    somewhere the user can find, on every platform — including that endpoint's
    authorization rule: ``last_work_dir`` is process-global metadata, so in a
    multi-user deployment it may name another user's directory and must be
    filtered by the caller's work-dir roots.
    """
    try:
        last = load_metadata().last_work_dir
    except Exception:  # pragma: no cover - metadata is best effort
        last = None
    if last and may_access_work_dir(last, user) and Path(last).is_dir():
        return Path(last)
    default = getattr(request.app.state, "startup_dir", None)
    return Path(default) if default else Path.home()


def _computer_workspace_dir(request: Request, user: dict[str, Any] | None = None) -> Path:
    base = _startup_dir_for(request, user)
    # The startup dir is the last work dir, which may itself be (or once have
    # been) the computer-use workspace; never nest cua_workspace/cua_workspace.
    while _is_computer_workspace(base):
        base = base.parent
    return base / COMPUTER_WORKSPACE_NAME


@router.post("/", summary="Create a new session")
async def create_session(
    http_request: Request,
    request: CreateSessionRequest | None = None,
) -> Session:
    """Create a new session."""
    from kimo_cli.web.user_auth import get_current_user as _get_current_user

    current_user = _get_current_user(http_request)
    multi_user = (
        current_user is not None
        and current_user.get("auth_mode") != "local"
        and current_user.get("role") != "admin"
    )

    # One canonical spelling of the agent name. ``builtin_agent_file`` strips
    # it, so comparing the raw client string here let "computer " resolve to
    # the packaged spec (exposing the desktop tools) while not counting as a
    # computer session.
    agent_name = request.agent_name.strip() if request is not None and request.agent_name else None
    is_computer_agent = agent_name == "computer"

    # Use provided work_dir or default to user's home directory
    requested_work_dir: Path | None = None
    create_dir = False
    if request is not None and request.work_dir:
        requested_work_dir = Path(request.work_dir).expanduser().resolve()
        create_dir = request.create_dir
        # The computer-use workspace is reserved for the 电脑操作 entry. A normal
        # chat session created in there would be invisible to the picker and
        # would show up as a stray entry next to the desktop session.
        #
        # Matched by name on the *resolved* path. Comparing against the path
        # recomputed from metadata was not enough: ``last_work_dir`` is rewritten
        # by every session create, so after the user opened a chat in B the
        # reserved path became ``B/cua_workspace`` and a create in the still-live
        # ``A/cua_workspace`` slipped through. Resolving first still stops
        # ``~/cua_workspace``, a symlink into it and ``x/../cua_workspace``.
        if not is_computer_agent and _is_computer_workspace(requested_work_dir):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    "cua_workspace is reserved for the 电脑操作 session"
                    " (create it from the 电脑操作 entry)"
                ),
            )

    if requested_work_dir is not None:
        work_dir_path = requested_work_dir
        _ensure_work_dir_allowed(work_dir_path, current_user)
        # Validate the directory exists. Stat/mkdir are blocking syscalls;
        # keep them off the event loop so one slow filesystem cannot stall
        # every other session on this server.
        if not await asyncio.to_thread(work_dir_path.exists):
            if create_dir:
                # Auto-create the directory
                try:
                    await asyncio.to_thread(work_dir_path.mkdir, parents=True, exist_ok=True)
                except PermissionError as e:
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail=f"Permission denied: cannot create directory {work_dir_path}",
                    ) from e
                except OSError as e:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail=f"Failed to create directory: {e}",
                    ) from e
            else:
                # Return 404 to indicate directory does not exist
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"Directory does not exist: {work_dir_path}",
                )
        if not await asyncio.to_thread(work_dir_path.is_dir):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Path is not a directory: {work_dir_path}",
            )
        work_dir = KaosPath.unsafe_from_local_path(work_dir_path)
    elif is_computer_agent:
        # One workspace inside the startup directory: the user can find it, and
        # the path is built with pathlib so Windows/Linux behave the same. In a
        # multi-user deployment the startup dir is the service account's, so the
        # workspace is partitioned per user like every other default.
        if multi_user:
            assert current_user is not None
            cua_dir = _allowed_work_dir_roots(current_user)[0] / COMPUTER_WORKSPACE_NAME
        else:
            # Reading the startup dir means reading metadata.json and stat-ing
            # paths: blocking work, kept off the event loop like the checks above.
            cua_dir = await asyncio.to_thread(_computer_workspace_dir, http_request, current_user)
        await asyncio.to_thread(cua_dir.mkdir, parents=True, exist_ok=True)
        work_dir = KaosPath.unsafe_from_local_path(cua_dir)
    else:
        default_dir = os.environ.get("KIMO_DEFAULT_WORK_DIR")
        if default_dir:
            if multi_user:
                assert current_user is not None
                default_path = _allowed_work_dir_roots(current_user)[0]
            else:
                default_path = Path(default_dir).expanduser().resolve()
            await asyncio.to_thread(default_path.mkdir, parents=True, exist_ok=True)
            work_dir = KaosPath.unsafe_from_local_path(default_path)
        elif multi_user:
            # Never default a multi-user caller to the service account's home:
            # doing so would make every service-readable dotfile selectable.
            assert current_user is not None
            default_path = _allowed_work_dir_roots(current_user)[0]
            await asyncio.to_thread(default_path.mkdir, parents=True, exist_ok=True)
            work_dir = KaosPath.unsafe_from_local_path(default_path)
        else:
            work_dir = KaosPath.unsafe_from_local_path(Path.home())
    # Resolve agent_name → absolute spec path before session is created so we
    # can reject early if the name is unknown.
    agent_spec_path: Path | None = None
    if agent_name is not None:
        # Built-in specs (default/okabe/computer) resolve by name first, then
        # user/project specs discovered on disk.
        builtin = builtin_agent_file(agent_name)
        if builtin is not None and builtin.is_file():
            agent_spec_path = builtin.resolve()
        else:
            # Discovery walks the filesystem looking for agent specs.
            discovered = await asyncio.to_thread(discover_user_agent_specs, Path(str(work_dir)))
            match = next((d for d in discovered if d.name == agent_name), None)
            if match is None:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Unknown agent: {agent_name}",
                )
            agent_spec_path = match.path.resolve()

    # Validate the per-session model override (if any) against the effective
    # model list (config.toml merged with env-provided models). Done before
    # the session is created so a bad model name leaves nothing on disk.
    session_model: str | None = None
    if request is not None and request.model is not None:
        from kimo_cli.web.api.config import get_effective_model_names

        if request.model not in get_effective_model_names():
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Model '{request.model}' not found in config",
            )
        session_model = request.model

    kimo_cli_session = await KimoCLISession.create(work_dir=work_dir)
    # Approval policy is opt-in: clients without an interactive approval
    # surface (e.g. IM bridges) request yolo=True explicitly at creation;
    # interactive web UI sessions keep the approval gate untouched.
    computer_session = is_computer_agent
    if computer_session or (request is not None and request.yolo is not None):
        from kimo_cli.session_state import (
            load_session_state as _load_state,
        )
        from kimo_cli.session_state import (
            save_session_state as _save_state,
        )

        _state = await asyncio.to_thread(_load_state, kimo_cli_session.dir)
        if request is not None and request.yolo is not None:
            _state.approval.yolo = request.yolo
        # The computer-use session is shown as the 电脑操作 entry's own row, so
        # it is named up front: an "Untitled" placeholder would be the only
        # thing the user sees until the first turn.
        if computer_session and not _state.custom_title:
            _state.custom_title = COMPUTER_SESSION_TITLE
        await asyncio.to_thread(_save_state, _state, kimo_cli_session.dir)
    response_title = COMPUTER_SESSION_TITLE if computer_session else kimo_cli_session.title
    context_file = kimo_cli_session.dir / "context.jsonl"

    # Persist per-session config (thinking override + model override + agent spec path)
    _cfg: dict[str, Any] = {}
    if request is not None and request.thinking is not None:
        _cfg["thinking"] = request.thinking
    if session_model is not None:
        _cfg["model"] = session_model
    if agent_spec_path is not None:
        _cfg["agent_spec_path"] = str(agent_spec_path)
    if agent_name is not None:
        # The spec path alone cannot say which agent a session runs: discovered
        # specs are plain ``<name>.yaml`` files, so the parent directory is
        # always "agents". Persist the resolved name next to it.
        _cfg["agent_name"] = agent_name
    if _cfg:
        await asyncio.to_thread(
            (kimo_cli_session.dir / "session_config.json").write_text,
            json.dumps(_cfg),
            encoding="utf-8",
        )

    # Persist owner_id so session list filtering works correctly
    session_owner_id = current_user["id"] if current_user is not None else None
    if session_owner_id is not None:
        from kimo_cli.session_state import load_session_state, save_session_state

        _state = await asyncio.to_thread(load_session_state, kimo_cli_session.dir)
        _state.owner_id = session_owner_id
        await asyncio.to_thread(save_session_state, _state, kimo_cli_session.dir)

    # The owner that decides the container's memory mount and KIMO_USER_ID is
    # recorded in the gateway-only index (C2103): state.json lives in the
    # session directory, which the sandbox mounts read-write and may rewrite.
    try:
        await asyncio.to_thread(
            write_session_owner,
            get_share_dir(),
            UUID(kimo_cli_session.id),
            session_owner_id,
        )
    except (OSError, ValueError) as exc:
        if session_owner_id is not None:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Failed to persist session ownership",
            ) from exc
        logger.warning(
            "Failed to record anonymous session owner for {session_id}: {err}",
            session_id=kimo_cli_session.id,
            err=exc,
        )

    invalidate_sessions_cache()
    invalidate_work_dirs_cache()
    return Session(
        session_id=UUID(kimo_cli_session.id),
        title=response_title,
        agent_name="computer" if computer_session else None,
        last_updated=await asyncio.to_thread(
            session_last_activity, kimo_cli_session.dir, context_file
        ),
        is_running=False,
        status=SessionStatus(
            session_id=UUID(kimo_cli_session.id),
            state="stopped",
            seq=0,
            worker_id=None,
            reason=None,
            detail=None,
            updated_at=datetime.now(UTC),
        ),
        work_dir=str(work_dir),
        session_dir=str(kimo_cli_session.dir),
        model=session_model,
    )


class CreateSessionRequest(BaseModel):
    """Create session request."""

    work_dir: str | None = None
    create_dir: bool = False  # Whether to auto-create directory if it doesn't exist
    thinking: bool | None = None  # Per-session thinking override; None = use global config
    agent_name: str | None = None  # Name of a discovered agent spec
    model: str | None = None  # Per-session model override; None = use global default model
    yolo: bool | None = None  # Per-session auto-approve override; None = keep
    # the approval gate (default off)


class ForkSessionRequest(BaseModel):
    """Fork session request."""

    turn_index: int = Field(..., ge=0)  # 0-based, fork includes this turn and all previous turns


class UploadSessionFileResponse(BaseModel):
    """Upload file response."""

    path: str
    filename: str
    size: int


@router.post("/{session_id}/files", summary="Upload file to session")
async def upload_session_file(
    session_id: UUID,
    file: UploadFile,
    http_request: Request,
    runner: KimoCLIRunner = Depends(get_runner),
) -> UploadSessionFileResponse:
    """Upload a file to a session."""
    session = await asyncio.to_thread(get_editable_session, session_id, runner, http_request)
    session_dir = session.kimo_cli_session.dir
    upload_dir = session_dir / "uploads"
    await asyncio.to_thread(upload_dir.mkdir, parents=True, exist_ok=True)

    # Read at most the limit plus one byte, so an oversized upload is rejected
    # before the whole body is buffered in memory.
    content = await file.read(MAX_UPLOAD_SIZE + 1)
    if len(content) > MAX_UPLOAD_SIZE:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=f"File too large (max {MAX_UPLOAD_SIZE // 1024 // 1024}MB)",
        )

    # Generate safe filename
    file_name = str(uuid4())
    if file.filename:
        safe_name = sanitize_filename(file.filename)
        name, ext = os.path.splitext(safe_name)
        file_name = f"{name}_{file_name[:6]}{ext}"

    upload_path = upload_dir / file_name
    # A 100 MiB synchronous write can stall every session on this event loop.
    await asyncio.to_thread(upload_path.write_bytes, content)

    return UploadSessionFileResponse(
        path=str(upload_path),
        filename=file_name,
        size=len(content),
    )


@router.post("/{session_id}/ui-diagnostic", summary="Append a UI diagnostic event")
async def append_ui_diagnostic(
    session_id: UUID,
    payload: dict[str, Any],
    http_request: Request,
) -> Response:
    """Append a frontend UI diagnostic event to the session directory.

    The virtualized message list writes a geometry snapshot here when it detects
    blank viewport space while more messages still exist below, so a message-list
    layout problem can be inspected offline afterwards without the reader opening
    a console in the moment. Written to <session_dir>/ui-diagnostic.jsonl so it is
    removed together with the session, and deliberately bypasses the busy check —
    the interesting state is exactly while a turn is streaming.
    """
    session = await asyncio.to_thread(load_session_by_id, session_id)
    if session is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Session not found",
        )
    ensure_session_access(session, http_request)
    session_dir = session.kimo_cli_session.dir
    record = {
        "ts": datetime.now(UTC).isoformat(),
        "payload": payload,
    }
    line = json.dumps(record, ensure_ascii=False, default=str)

    def _append() -> None:
        with open(session_dir / "ui-diagnostic.jsonl", "a", encoding="utf-8") as handle:
            handle.write(line + "\n")

    await asyncio.to_thread(_append)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# Upload media types a browser would execute as active content in the
# application's own origin; these are served as attachments instead of inline.
_ACTIVE_UPLOAD_MEDIA_TYPES = frozenset({"text/html", "image/svg+xml", "application/xhtml+xml"})


@router.get(
    "/{session_id}/uploads/{path:path}",
    summary="Get uploaded file from session uploads",
)
async def get_session_upload_file(
    session_id: UUID,
    path: str,
    http_request: Request,
) -> Response:
    """Get a file from a session's uploads directory."""
    session = await asyncio.to_thread(load_session_by_id, session_id)
    if session is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Session not found",
        )
    ensure_session_access(session, http_request)

    uploads_dir = (session.kimo_cli_session.dir / "uploads").resolve()
    uploads_dir_exists = await asyncio.to_thread(uploads_dir.exists)
    if not uploads_dir_exists:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Uploads directory not found",
        )

    file_path = (uploads_dir / path).resolve()
    if not file_path.is_relative_to(uploads_dir):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid path: path traversal not allowed",
        )

    file_path_is_file = await asyncio.to_thread(file_path.is_file)
    if not file_path_is_file:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="File not found",
        )

    media_type, _ = mimetypes.guess_type(file_path.name)
    encoded_filename = quote(file_path.name, safe="")
    # Uploads are user-controlled bytes served from the application's own
    # origin. Active content (HTML/SVG/XHTML) rendered inline would execute
    # script with the viewer's credentials — the sibling get_session_file
    # route already forces a download everywhere; here it is enough to force
    # one for the active types and keep previews inline for the rest.
    disposition = (
        "attachment" if (media_type or "").lower() in _ACTIVE_UPLOAD_MEDIA_TYPES else "inline"
    )
    return FileResponse(
        file_path,
        media_type=media_type or "application/octet-stream",
        headers={
            "Content-Disposition": f"{disposition}; filename*=UTF-8''{encoded_filename}",
        },
    )


async def _get_file_from_container(
    container_name: str,
    path: str,
    work_dir: Path,
    restrict_sensitive_apis: bool,
    max_path_depth: int,
) -> Response:
    """Read a file or list a directory from a running session container."""

    # Verify the container is running before attempting to read from it
    check_proc = await asyncio.create_subprocess_exec(
        "docker",
        "inspect",
        "--format={{.State.Running}}",
        container_name,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, _ = await check_proc.communicate()
    if check_proc.returncode != 0 or stdout.decode().strip() != "true":
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Session container is not running",
        )

    script = b"""import json, os, sys
from pathlib import Path

work_dir = Path(os.environ["_WORK_DIR"]).resolve()
path = os.environ["_PATH"]
requested = work_dir / path
file_path = requested.resolve()

try:
    rel = file_path.relative_to(work_dir)
except ValueError:
    print(json.dumps({"error": "traversal"}))
    sys.exit(0)

restrict = os.environ.get("_RESTRICT") == "true"
max_depth = int(os.environ.get("_MAX_DEPTH", "6"))
max_file_size = int(os.environ["_MAX_FILE_SIZE"])
sensitive_parts = set(json.loads(os.environ["_SENSITIVE_PARTS"]))
sensitive_exts = set(json.loads(os.environ["_SENSITIVE_EXTS"]))

def is_sensitive(rel_path):
    parts = [p for p in rel_path.parts if p not in ("", ".")]
    for part in parts:
        if part.startswith("."):
            return True
        if part.lower() in sensitive_parts:
            return True
    return rel_path.suffix.lower() in sensitive_exts

if restrict:
    rel_parts = [p for p in rel.parts if p not in ("", ".")]
    if len(rel_parts) > max_depth:
        print(json.dumps({"error": "toodeep"}))
        sys.exit(0)
    if is_sensitive(rel):
        print(json.dumps({"error": "sensitive"}))
        sys.exit(0)
    try:
        current = work_dir
        # Walk the *unresolved* request path: resolve() has already followed
        # any symlink, so checking file_path can never see it.
        for part in requested.relative_to(work_dir).parts:
            current = current / part
            if current.is_symlink():
                print(json.dumps({"error": "symlink"}))
                sys.exit(0)
    except (ValueError, OSError):
        print(json.dumps({"error": "symlink"}))
        sys.exit(0)

if not file_path.exists():
    print(json.dumps({"error": "notfound"}))
    sys.exit(0)

if file_path.is_dir():
    entries = []
    for sub in file_path.iterdir():
        rel_sub = rel / sub.name
        if restrict and is_sensitive(rel_sub):
            continue
        if sub.is_dir():
            entries.append({"name": sub.name, "type": "directory"})
        else:
            try:
                size = sub.stat().st_size
            except OSError:
                size = 0
            entries.append({"name": sub.name, "type": "file", "size": size})
    entries.sort(key=lambda x: (x["type"], x["name"]))
    print(json.dumps({"type": "directory", "entries": entries}))
else:
    size = file_path.stat().st_size
    if size > max_file_size:
        print(json.dumps({"error": "toolarge"}))
        sys.exit(0)
    # A flushed JSON line carries metadata; the file itself follows as raw
    # bytes. This avoids whole-file read/base64/JSON copies in the container.
    header = json.dumps({"type": "file", "name": file_path.name, "size": size})
    sys.stdout.buffer.write(header.encode() + b"\n")
    sys.stdout.buffer.flush()
    with file_path.open("rb") as source:
        while chunk := source.read(1024 * 1024):
            sys.stdout.buffer.write(chunk)
    sys.stdout.buffer.flush()
"""

    proc = await asyncio.create_subprocess_exec(
        "docker",
        "exec",
        "-i",
        "-e",
        f"_WORK_DIR={str(work_dir)}",
        "-e",
        f"_PATH={path}",
        "-e",
        f"_RESTRICT={'true' if restrict_sensitive_apis else 'false'}",
        "-e",
        f"_MAX_DEPTH={max_path_depth}",
        "-e",
        f"_MAX_FILE_SIZE={MAX_DOWNLOAD_SIZE}",
        "-e",
        f"_SENSITIVE_PARTS={json.dumps(list(SENSITIVE_PATH_PARTS))}",
        "-e",
        f"_SENSITIVE_EXTS={json.dumps(list(SENSITIVE_PATH_EXTENSIONS))}",
        container_name,
        "python",
        "-",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        # A directory listing is one JSON line; the default 64 KiB StreamReader
        # limit would make readline() raise ValueError on a large directory.
        limit=CONTAINER_RESPONSE_LINE_LIMIT,
    )
    assert proc.stdin is not None
    assert proc.stdout is not None
    assert proc.stderr is not None
    stdin = proc.stdin
    stdout = proc.stdout
    stderr = proc.stderr
    stdin.write(script)
    await stdin.drain()
    stdin.close()
    # Drain stderr concurrently so a failing Docker command cannot deadlock.
    stderr_task = asyncio.create_task(stderr.read())

    async def finish_process() -> None:
        returncode = await proc.wait()
        stderr = await stderr_task
        if returncode != 0:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Failed to read from container: {stderr.decode()}",
            )

    async def abort_process() -> None:
        if proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
        await proc.wait()
        await stderr_task

    try:
        header = await stdout.readline()
        result = json.loads(header)
    except asyncio.CancelledError:
        await abort_process()
        raise
    except ValueError as e:
        # JSONDecodeError, UnicodeDecodeError and StreamReader line-limit
        # overruns all land here: clean up the process, then report.
        await abort_process()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Invalid response from container: {e}",
        ) from e

    if result.get("type") == "file":
        name = result.get("name")
        size = result.get("size")
        if not isinstance(name, str) or not isinstance(size, int) or size < 0:
            await abort_process()
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Invalid file response from container",
            )
        if size > MAX_DOWNLOAD_SIZE:
            await abort_process()
            raise HTTPException(
                status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                detail=f"File too large (max {MAX_DOWNLOAD_SIZE // 1024 // 1024}MB)",
            )

        async def stream_file() -> AsyncIterator[bytes]:
            remaining = size
            try:
                while chunk := await stdout.read(CONTAINER_FILE_CHUNK_SIZE):
                    if len(chunk) > remaining:
                        raise RuntimeError("Container file exceeded its declared size")
                    remaining -= len(chunk)
                    yield chunk
                await finish_process()
                if remaining:
                    raise RuntimeError("Container file was truncated")
            finally:
                # A disconnected client cancels the stream; never leave docker
                # exec running in that case.
                await abort_process()

        media_type, _ = mimetypes.guess_type(name)
        encoded_filename = quote(name, safe="")
        return StreamingResponse(
            stream_file(),
            media_type=media_type or "application/octet-stream",
            headers={
                "Content-Disposition": f"attachment; filename*=UTF-8''{encoded_filename}",
                "Content-Length": str(size),
            },
        )

    try:
        await finish_process()
    except asyncio.CancelledError:
        await abort_process()
        raise
    error = result.get("error")
    if error == "traversal":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid path: path traversal not allowed",
        )
    if error == "notfound":
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="File not found",
        )
    if error == "toodeep":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Path too deep for public access (max depth: {max_path_depth}).",
        )
    if error == "sensitive":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Access to sensitive files is disabled.",
        )
    if error == "symlink":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Symbolic links are not allowed in public mode.",
        )
    if error == "toolarge":
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=f"File too large (max {MAX_DOWNLOAD_SIZE // 1024 // 1024}MB)",
        )

    if result.get("type") == "directory":
        return Response(content=json.dumps(result["entries"]), media_type="application/json")

    raise HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail="Invalid response from container: missing file or directory result",
    )


@router.get(
    "/{session_id}/files/{path:path}",
    summary="Get file or list directory from session work_dir",
)
async def get_session_file(
    session_id: UUID,
    path: str,
    request: Request,
) -> Response:
    """Get a file or list directory from session work directory."""
    session = await asyncio.to_thread(load_session_by_id, session_id)
    if session is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Session not found",
        )
    ensure_session_access(session, request)

    runner = request.app.state.runner
    work_dir = Path(str(session.kimo_cli_session.work_dir)).resolve()

    # In container mode, read from the session container when it is alive
    if isinstance(runner, ContainerRunner):
        session_process = runner.get_session(session_id)
        if session_process is not None and session_process.is_alive:
            restrict_sensitive_apis = getattr(request.app.state, "restrict_sensitive_apis", False)
            max_path_depth = (
                getattr(request.app.state, "max_public_path_depth", None)
                or DEFAULT_MAX_PUBLIC_PATH_DEPTH
            )
            return await _get_file_from_container(
                session_process.container_name,
                path,
                work_dir,
                restrict_sensitive_apis,
                max_path_depth,
            )

    requested_path = work_dir / path
    file_path = requested_path.resolve()

    # Check path traversal
    if not file_path.is_relative_to(work_dir):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid path: path traversal not allowed",
        )

    rel_path = file_path.relative_to(work_dir)
    restrict_sensitive_apis = getattr(request.app.state, "restrict_sensitive_apis", False)
    max_path_depth = (
        getattr(request.app.state, "max_public_path_depth", None) or DEFAULT_MAX_PUBLIC_PATH_DEPTH
    )

    # Additional security checks when restricting sensitive APIs
    if restrict_sensitive_apis:
        # Check for symlinks in the path
        contains_symlink = await asyncio.to_thread(_contains_symlink, requested_path, work_dir)
        if contains_symlink:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Symbolic links are not allowed in public mode.",
            )

        # Check if resolved path points to sensitive location
        if _is_path_in_sensitive_location(file_path):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Access to sensitive system directories is not allowed.",
            )

    _ensure_public_file_access_allowed(rel_path, restrict_sensitive_apis, max_path_depth)

    file_path_exists = await asyncio.to_thread(file_path.exists)
    if not file_path_exists:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="File not found",
        )

    file_path_is_dir = await asyncio.to_thread(file_path.is_dir)
    if file_path_is_dir:
        result = await asyncio.to_thread(
            _list_directory_entries, file_path, rel_path, restrict_sensitive_apis
        )
        return Response(content=json.dumps(result), media_type="application/json")

    media_type, _ = mimetypes.guess_type(file_path.name)
    encoded_filename = quote(file_path.name, safe="")
    return FileResponse(
        file_path,
        media_type=media_type or "application/octet-stream",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{encoded_filename}"},
    )


def _list_directory_entries(
    file_path: Path, rel_path: Path, restrict_sensitive_apis: bool
) -> list[dict[str, str | int]]:
    """Build one directory listing. Runs in a thread-pool worker: a large
    directory is many blocking stat calls."""
    result: list[dict[str, str | int]] = []
    for subpath in file_path.iterdir():
        if restrict_sensitive_apis:
            rel_subpath = rel_path / subpath.name
            if _is_sensitive_relative_path(rel_subpath):
                continue
        if subpath.is_dir():
            result.append({"name": subpath.name, "type": "directory"})
        else:
            try:
                size = subpath.stat().st_size
            except OSError:
                size = 0
            result.append({"name": subpath.name, "type": "file", "size": size})
    result.sort(key=lambda x: (cast(str, x["type"]), cast(str, x["name"])))
    return result


def _update_last_session_id(session: JointSession) -> None:
    """Update last_session_id for the session's work directory.

    Runs in a thread-pool worker (``asyncio.to_thread``), so the
    read-modify-write of metadata.json needs its own lock: without one two
    concurrent calls interleave load/save and the second save silently
    drops the first call's update.
    """
    kimo_session = session.kimo_cli_session
    work_dir = kimo_session.work_dir

    with _metadata_rmw_lock:
        metadata = load_metadata()
        work_dir_meta = metadata.get_work_dir_meta(work_dir)

        if work_dir_meta is None:
            work_dir_meta = metadata.new_work_dir_meta(work_dir)

        work_dir_meta.last_session_id = kimo_session.id
        save_metadata(metadata)


# Serializes every metadata.json read-modify-write done off the event loop
# (``asyncio.to_thread`` in the websocket handler and in delete_session).
_metadata_rmw_lock = threading.Lock()


# Set around the ``asyncio.to_thread`` call in delete_session; ``to_thread``
# copies the context into the worker, so the locked clear knows which session
# is being deleted without changing the worker's call signature.
_clear_last_session_guard: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "_clear_last_session_guard", default=None
)


def _clear_last_session_id(work_dir_path: str) -> None:
    """Clear last_session_id for a work dir in metadata.json.

    Runs in a thread-pool worker (``asyncio.to_thread`` in delete_session):
    the read-modify-write of metadata.json is blocking disk I/O, and the lock
    stays here, inside the worker, where it serializes against the other
    metadata RMW writers.

    When the caller set ``_clear_last_session_guard`` the pointer is only
    cleared if it still refers to that session: a concurrent prompt may have
    moved it to another session between the caller's outer check and this
    locked read.
    """
    expected = _clear_last_session_guard.get()
    with _metadata_rmw_lock:
        metadata = load_metadata()
        for wd in metadata.work_dirs:
            if wd.path == work_dir_path:
                if expected is not None and wd.last_session_id != expected:
                    break
                wd.last_session_id = None
                break
        save_metadata(metadata)


@router.delete("/{session_id}", summary="Delete a session")
async def delete_session(
    session_id: UUID,
    http_request: Request,
    runner: KimoCLIRunner = Depends(get_runner),
) -> None:
    """Delete a session."""
    session = await asyncio.to_thread(get_editable_session, session_id, runner, http_request)
    session_process = runner.get_session(session_id)
    if session_process is not None:
        await session_process.stop()
    await runner.forget_session(session_id)
    wd_meta = session.kimo_cli_session.work_dir_meta
    if wd_meta.last_session_id == str(session_id):
        # The metadata read-modify-write is blocking disk I/O; keep it (and
        # its lock) off the event loop.
        token = _clear_last_session_guard.set(str(session_id))
        try:
            await asyncio.to_thread(_clear_last_session_id, wd_meta.path)
        finally:
            _clear_last_session_guard.reset(token)
    session_dir = session.kimo_cli_session.dir
    context_file = session.kimo_cli_session.context_file

    def _remove_session_dir() -> None:
        if session_dir.exists():
            shutil.rmtree(session_dir)
        # The oldest layout kept the context file directly below the
        # sessions root, outside session_dir. Deleting only the directory
        # left that file behind, and the next index scan resurrected the
        # "deleted" session from it.
        if context_file.parent != session_dir:
            with contextlib.suppress(OSError):
                context_file.unlink()

    # Recursive deletion can be slow; keep it off the event loop.
    await asyncio.to_thread(_remove_session_dir)
    invalidate_sessions_cache()


def _write_model_override(session_dir: Path, model: str) -> None:
    """Persist the per-session model override. Runs in a thread-pool worker:
    read-modify-write of session_config.json is blocking file I/O."""
    cfg_file = session_dir / "session_config.json"
    cfg: dict[str, Any] = {}
    if cfg_file.exists():
        try:
            loaded_cfg: Any = json.loads(cfg_file.read_text(encoding="utf-8"))
            if isinstance(loaded_cfg, dict):
                cfg = cast("dict[str, Any]", loaded_cfg)
        except Exception:
            cfg = {}
    cfg["model"] = model
    cfg_file.write_text(json.dumps(cfg), encoding="utf-8")


@router.patch("/{session_id}", summary="Update session")
async def update_session(
    session_id: UUID,
    request: UpdateSessionRequest,
    http_request: Request,
    runner: KimoCLIRunner = Depends(get_runner),
) -> Session:
    """Update a session (e.g., rename title, archive/unarchive, or switch model)."""
    from kimo_cli.session_state import load_session_state, save_session_state

    # A model switch requires the session to be idle: reject with 409 while
    # the session is generating a response. Other updates (title/archive)
    # keep the existing get_editable_session 400 behaviour.
    session_process = runner.get_session(session_id)
    if request.model is not None:
        session = await asyncio.to_thread(load_session_by_id, session_id)
        if session is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Session not found",
            )
        ensure_session_access(session, http_request)
        if session_process and session_process.is_busy:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Session is busy generating a response. "
                "Please wait for it to complete before switching model.",
            )
        # Validate before any writes so a bad model name aborts the whole PATCH.
        from kimo_cli.web.api.config import get_effective_model_names

        if request.model not in get_effective_model_names():
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Model '{request.model}' not found in config",
            )
    else:
        session = await asyncio.to_thread(get_editable_session, session_id, runner, http_request)
    session_dir = session.kimo_cli_session.dir
    # Pre-flight read: surface an unreadable state file before taking the prompt
    # lock or touching the worker.  The values actually written are re-read
    # under the shared state lock inside _persist_updates.
    await asyncio.to_thread(load_session_state, session_dir)

    async def _persist_updates() -> None:
        """Persist title/archive and the model override.

        Only called once the update is known to be allowed (after the
        in-lock busy re-check on the restart path), so a 409 never leaves
        part of the PATCH on disk while the response says it failed.
        """
        from kimo_cli.session import session_state_lock

        def _apply_state() -> None:
            # Read-modify-write under the shared state.json lock: reload the
            # latest state and touch only the fields this PATCH owns, so a
            # concurrent PATCH (or title generation) cannot be overwritten.
            with session_state_lock(session_dir):
                state = load_session_state(session_dir)
                if request.title is not None:
                    state.custom_title = request.title
                    state.title_generated = True
                if request.archived is not None:
                    state.archived = request.archived
                    if request.archived:
                        state.archived_at = time.time()
                        state.auto_archive_exempt = False
                    else:
                        state.archived_at = None
                        state.auto_archive_exempt = True
                save_session_state(state, session_dir)

        await asyncio.to_thread(_apply_state)

        # Update per-session model override if provided
        if request.model is not None:
            await asyncio.to_thread(_write_model_override, session_dir, request.model)

    # A model override on a running worker needs a restart, and the restart
    # path must first re-check busy under the prompt lock. Persist only after
    # that re-check passes: writing title/archive/model first and then
    # answering 409 would leave the "failed" switch half-applied on disk.
    needs_restart = (
        request.model is not None and session_process is not None and session_process.is_running
    )
    if needs_restart:
        assert session_process is not None
        # Serialize with the WebSocket prompt path: _send_session_prompt's
        # busy check + send is indivisible under this per-session lock, so
        # re-checking busy and restarting while holding it means no prompt
        # can start a turn in the window between the idle check above and
        # the restart killing the worker.
        async with _prompt_lock_for(session_process):
            if session_process.is_busy and session_process.status.state != "error":
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Session is busy generating a response. "
                    "Please wait for it to complete before switching model.",
                )
            await _persist_updates()
            await session_process.restart_worker(reason="model_update")
    elif request.model is not None and session_process is not None:
        # Serialize with a concurrent WS prompt start so the worker cannot
        # read session_config.json before the override lands on disk.
        async with _prompt_lock_for(session_process):
            if session_process.is_running:
                if session_process.is_busy and session_process.status.state != "error":
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail="Session is busy generating a response. "
                        "Please wait for it to complete before switching model.",
                    )
                await _persist_updates()
                await session_process.restart_worker(reason="model_update")
            else:
                await _persist_updates()
    else:
        await _persist_updates()

    # Invalidate cache to force reload
    invalidate_sessions_cache()

    # Return updated session
    updated_session = await asyncio.to_thread(load_session_by_id, session_id)
    if updated_session is None:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to reload session after update",
        )
    return updated_session


def extract_first_turn_from_wire(session_dir: Path) -> tuple[str, str] | None:
    """Extract the first turn's user message and assistant response from wire.jsonl.

    A first turn that was stopped before any reply still has what the person
    asked; the response is then empty. Requiring one left such a session to be
    named after whichever later turn finished first, often a bare "continue".

    Returns:
        tuple[str, str] | None: (user_message, assistant_response) or None if not found
    """
    wire_file = session_dir / "wire.jsonl"
    if not wire_file.exists():
        return None

    user_message: str | None = None
    assistant_response_parts: list[str] = []
    in_first_turn = False

    try:
        with open(wire_file, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    record = json.loads(line)
                    message = record.get("message", {})
                    msg_type = message.get("type")

                    if msg_type == "TurnBegin":
                        if in_first_turn:
                            # Second turn started, stop
                            break
                        in_first_turn = True
                        user_input = message.get("payload", {}).get("user_input")
                        if user_input:
                            from kosong.message import Message

                            msg = Message(role="user", content=user_input)
                            user_message = msg.extract_text(" ")

                    elif msg_type == "ContentPart" and in_first_turn:
                        payload = message.get("payload", {})
                        if payload.get("type") == "text" and payload.get("text"):
                            assistant_response_parts.append(payload["text"])

                    elif msg_type == "TurnEnd" and in_first_turn:
                        break

                except json.JSONDecodeError:
                    continue
    except OSError:
        return None

    if user_message:
        return (user_message, "".join(assistant_response_parts))
    return None


@router.post("/{session_id}/fork", summary="Fork a session at a specific turn")
async def fork_session_endpoint(
    session_id: UUID,
    request: ForkSessionRequest,
    http_request: Request,
    runner: KimoCLIRunner = Depends(get_runner),
) -> Session:
    """Fork a session, creating a new session with history up to the specified turn.

    The new session shares the same work_dir as the original session.
    """
    from kimo_cli.session_fork import fork_session as do_fork

    source_session = await asyncio.to_thread(get_editable_session, session_id, runner, http_request)
    source_dir = source_session.kimo_cli_session.dir
    work_dir = source_session.kimo_cli_session.work_dir

    # A fork does not carry session_config.json, so a fork of the computer-use
    # session would come out as an ordinary session whose work dir is the
    # reserved cua_workspace — exactly the stray entry the create path rejects.
    if getattr(source_session, "agent_name", None) == "computer":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=("The 电脑操作 session cannot be forked (start a new run instead)"),
        )

    source_title = source_session.title

    try:
        # fork_session does blocking file I/O (whole-history reads, per-line
        # writes, video copies); run it on a worker thread with its own loop so
        # the web server's event loop is not stalled by a large fork.
        new_session_id = await asyncio.to_thread(
            lambda: asyncio.run(
                do_fork(
                    source_session_dir=source_dir,
                    work_dir=work_dir,
                    turn_index=request.turn_index,
                    title_prefix="Fork",
                    source_title=source_title,
                )
            )
        )
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e),
        ) from e

    invalidate_sessions_cache()
    invalidate_work_dirs_cache()

    def _load_forked_session_info() -> tuple[Path, str]:
        """Runs in a thread-pool worker: metadata + session state reads."""
        from kimo_cli.metadata import load_metadata
        from kimo_cli.session_state import load_session_state

        metadata = load_metadata()
        work_dir_meta = metadata.get_work_dir_meta(work_dir)
        if work_dir_meta is None:
            # An explicit HTTP error behaves identically under python -O; an
            # assert would disappear and turn this into an AttributeError.
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Work directory metadata not found for the forked session",
            )
        new_session_dir = work_dir_meta.sessions_dir / new_session_id
        new_state = load_session_state(new_session_dir)
        return new_session_dir, new_state.custom_title or f"Fork: {source_title}"

    new_session_dir, fork_title = await asyncio.to_thread(_load_forked_session_info)

    # The fork inherits only the source's gateway-side owner record; a legacy
    # source without one keeps the fork anonymous, exactly like the container
    # resolves both sessions (state.json is sandbox-writable and not trusted).
    try:
        source_owner = read_session_owner(get_share_dir(), source_session.session_id)
        await asyncio.to_thread(
            write_session_owner,
            get_share_dir(),
            UUID(new_session_id),
            source_owner.owner_id if source_owner is not None else None,
        )
    except (OSError, ValueError) as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to persist forked session ownership",
        ) from exc

    context_file = new_session_dir / "context.jsonl"
    return Session(
        session_id=UUID(new_session_id),
        title=fork_title,
        last_updated=await asyncio.to_thread(session_last_activity, new_session_dir, context_file),
        is_running=False,
        status=SessionStatus(
            session_id=UUID(new_session_id),
            state="stopped",
            seq=0,
            worker_id=None,
            reason=None,
            detail=None,
            updated_at=datetime.now(UTC),
        ),
        work_dir=str(work_dir),
        session_dir=str(new_session_dir),
    )


@router.post("/{session_id}/generate-title", summary="Generate session title using AI")
async def generate_session_title(
    session_id: UUID,
    http_request: Request,
    request: GenerateTitleRequest | None = None,
    runner: KimoCLIRunner = Depends(get_runner),
) -> GenerateTitleResponse:
    """Generate a concise session title using AI based on the first conversation turn.

    If request body is empty or parameters are missing, the backend will
    automatically read the first turn from wire.jsonl.
    """
    session = await asyncio.to_thread(get_editable_session, session_id, runner, http_request)
    session_dir = session.kimo_cli_session.dir

    from kimo_cli.session_state import load_session_state, save_session_state

    state = await asyncio.to_thread(load_session_state, session_dir)

    # Check if title was already generated (avoid duplicate calls)
    if state.title_generated:
        return GenerateTitleResponse(title=state.custom_title or "Untitled")

    # Get message content: prefer request parameters, otherwise read from wire.jsonl
    user_message = request.user_message if request else None
    assistant_response = request.assistant_response if request else None

    if not user_message or not assistant_response:
        first_turn = await asyncio.to_thread(extract_first_turn_from_wire, session_dir)
        if first_turn:
            user_message = user_message or first_turn[0]
            assistant_response = assistant_response or first_turn[1]

    # If still no user message, return default title
    if not user_message:
        return GenerateTitleResponse(title="Untitled")

    from kimo_cli.utils.string import fold_message_markup, shorten

    # What the person wrote, not the pasted text and file contents it carries:
    # both the fallback and the model's prompt were built from the raw markup.
    user_message = fold_message_markup(user_message)
    user_text = user_message.strip()
    user_text = " ".join(user_text.split())
    fallback_title = shorten(user_text, width=50) or "Untitled"

    # If AI generation failed too many times, use fallback and mark as generated
    if state.title_generate_attempts >= 3:
        fresh = await asyncio.to_thread(load_session_state, session_dir)
        # Respect a title finalized by another request/user action while we
        # were preparing a fallback.
        if fresh.title_generated:
            invalidate_sessions_cache()
            return GenerateTitleResponse(title=fresh.custom_title or "Untitled")
        fresh.custom_title = fallback_title
        fresh.title_generated = True
        await asyncio.to_thread(save_session_state, fresh, session_dir)
        invalidate_sessions_cache()
        return GenerateTitleResponse(title=fallback_title)

    # Try to generate title using AI
    title = fallback_title
    ai_generated = False
    try:
        from kosong import generate
        from kosong.message import Message

        from kimo_cli.auth.oauth import OAuthManager
        from kimo_cli.config import load_config
        from kimo_cli.llm import (
            create_llm,
        )

        config = load_config()
        model_name = config.default_model

        if model_name and model_name in config.models:
            model_config = config.models[model_name]
            provider_config = config.providers.get(model_config.provider)

            if provider_config:
                oauth = OAuthManager(config)
                await oauth.ensure_fresh()
                llm = create_llm(provider_config, model_config, oauth=oauth)

                if llm:
                    system_prompt = (
                        "Generate a concise session title (max 50 characters) "
                        "based on the conversation. "
                        "Only respond with the title text, nothing else. "
                        "No quotes, no explanation."
                    )

                    prompt = f"""User: {user_message[:300]}
Assistant: {(assistant_response or "")[:300]}

Title:"""

                    result = await generate(
                        chat_provider=llm.chat_provider,
                        system_prompt=system_prompt,
                        tools=[],
                        history=[Message(role="user", content=prompt)],
                    )

                    generated_title = result.message.extract_text().strip()
                    # Remove quotes if present
                    generated_title = generated_title.strip("\"'")

                    if generated_title and len(generated_title) <= 50:
                        title = generated_title
                        ai_generated = True
                    elif generated_title:
                        title = shorten(generated_title, width=50)
                        ai_generated = True

    except Exception as e:
        logger.warning(f"Failed to generate title using AI: {e}")
        # Keep fallback_title, ai_generated stays False

    # Read-modify-write: reload fresh state to avoid overwriting
    # worker changes made during the LLM call
    fresh = await asyncio.to_thread(load_session_state, session_dir)
    # Another request or manual rename may have finalized the title while the
    # LLM call was in flight. Preserve that newer title instead of clobbering it.
    if fresh.title_generated:
        invalidate_sessions_cache()
        return GenerateTitleResponse(title=fresh.custom_title or "Untitled")
    fresh.custom_title = title
    if ai_generated:
        fresh.title_generated = True
    else:
        fresh.title_generate_attempts = fresh.title_generate_attempts + 1
    await asyncio.to_thread(save_session_state, fresh, session_dir)

    # Invalidate cache
    invalidate_sessions_cache()

    return GenerateTitleResponse(title=title)


# The runner's prompt registration and stdin write are deliberately not changed
# here. Serializing the API-side busy check and send closes the two-socket race
# without growing a lock entry per deleted session: process replacement or
# deletion lets the weak key and its lock be collected.
_session_prompt_locks: WeakKeyDictionary[object, asyncio.Lock] = WeakKeyDictionary()


def _prompt_lock_for(session_process: object) -> asyncio.Lock:
    lock = _session_prompt_locks.get(session_process)
    if lock is None:
        lock = asyncio.Lock()
        _session_prompt_locks[session_process] = lock
    return lock


async def _send_session_prompt(
    session_process: Any,
    in_message: JSONRPCPromptMessage,
    message: str,
) -> None:
    """Hand one prompt to the runner as an indivisible API step.

    This never refuses because a turn is running. Whether the prompt may
    interrupt that turn is decided by the worker against its live state; a
    "not now" answer (PROMPT_NOT_NOW) is held on the session process and run
    when the turn ends. Predicting that decision here from the mirrored
    ``waiting_on_background`` snapshot raced the worker: a prompt that landed
    as a foreground tool started bounced back with "An agent turn is already in
    progress" and ended up in the browser's in-memory queue.

    A prompt that arrives while others are already waiting still goes to the
    worker first: only it knows whether the running turn is interruptible. If
    the turn is parked on background task(s) the prompt replaces it; otherwise
    the worker answers PROMPT_NOT_NOW and the runner holds the prompt behind
    whatever is already waiting, so messages still run in the order the user
    typed them. A queue left over from an earlier turn (a stopped worker, a
    crash-loop skip) is flushed first: it must not block this message forever
    with nothing left to drain it.
    """
    async with _prompt_lock_for(session_process):
        if session_process.status.state == "error":
            logger.info(
                "Clearing stale in-flight prompts for "
                f"session {session_process.session_id} (was in error state)"
            )
            session_process.clear_in_flight()

        if session_process.is_busy:
            # Hand it to the worker even when older prompts are held: queueing
            # here instead made one held message disable the parked-turn
            # interrupt for good. Every later prompt went straight into the
            # hold queue, so a turn parked in TaskOutput(block=true) could
            # never be replaced — even though the worker would have accepted
            # it. A refusal (PROMPT_NOT_NOW) is held by the runner, appended
            # behind the prompts already waiting, so order is still preserved
            # when the turn is genuinely uninterruptible.
            await session_process.send_message(message)
            return

        if session_process.pending_prompt_count > 0:
            # A prompt can outlive the turn it was held for: a stopped worker or
            # a crash-loop skip leaves the queue behind with nothing to drain
            # it. Flushing first keeps such a leftover from sitting in front of
            # this message forever; whatever is still held after the flush gets
            # this message behind it.
            await session_process.drain_pending_prompt()
            if session_process.pending_prompt_count > 0 and session_process.enqueue_prompt(
                in_message.id, message
            ):
                return

        await session_process.send_message(message)


_WS_TOKEN_PROTOCOL = "kimo-token"
_WS_AUTH_PROTOCOL_PREFIX = "kimo-auth."


def _websocket_offered_protocols(websocket: WebSocket) -> list[str]:
    offered = websocket.headers.get("sec-websocket-protocol")
    if not offered:
        return []
    return [part.strip() for part in offered.split(",") if part.strip()]


def _websocket_auth_token(websocket: WebSocket) -> str | None:
    """Extract a static session token from non-URL WebSocket transports.

    Browser WebSockets cannot set an Authorization header, so the frontend
    offers a ``kimo-auth.<base64url-token>`` subprotocol next to the public
    ``kimo-token`` marker. Non-browser clients may use the ordinary Bearer
    header. The long-lived token is never read from the query string: URLs
    leak into access logs, browser history and Referer headers.
    """
    bearer = parse_bearer_token(websocket.headers.get("authorization"))
    if bearer:
        return bearer
    for protocol in _websocket_offered_protocols(websocket):
        if not protocol.startswith(_WS_AUTH_PROTOCOL_PREFIX):
            continue
        encoded = protocol[len(_WS_AUTH_PROTOCOL_PREFIX) :]
        try:
            padding = "=" * (-len(encoded) % 4)
            decoded = base64.urlsafe_b64decode(f"{encoded}{padding}").decode("utf-8")
        except (UnicodeDecodeError, ValueError):
            # A malformed kimo-auth offer must not hide a later valid one.
            continue
        if not decoded:
            # Garbage that filters down to b"" is not a token either: keep
            # looking instead of returning an empty one.
            continue
        return decoded
    return None


def _websocket_user(websocket: WebSocket) -> dict[str, Any] | None:
    """Resolve the logged-in user behind a WebSocket handshake, if any."""
    from kimo_cli.web.user_auth import user_from_connection

    try:
        return user_from_connection(websocket)
    except Exception:
        logger.debug("WebSocket user lookup failed")
        return None


@router.websocket("/{session_id}/stream")
async def session_stream(
    session_id: UUID,
    websocket: WebSocket,
    runner: KimoCLIRunner = Depends(get_runner_ws),
) -> None:
    """WebSocket stream for a session.

    Flow:
    1. Accept the WebSocket connection
    2. If history exists, attach WebSocket in replay mode
    3. Replay history messages from wire.jsonl
    4. Start worker if needed
    5. Flush buffered live messages and send status snapshot
    6. Forward incoming messages to the subprocess
    7. Clean up on disconnect
    """
    expected_token = getattr(websocket.app.state, "session_token", None)
    enforce_origin = getattr(websocket.app.state, "enforce_origin", False)
    allowed_origins = getattr(websocket.app.state, "allowed_origins", [])
    lan_only = getattr(websocket.app.state, "lan_only", False)

    # LAN-only check
    if lan_only:
        client_ip = websocket.client.host if websocket.client else None
        if client_ip and not is_private_ip(client_ip):
            await websocket.close(code=4403, reason="Access denied: LAN only")
            return

    if enforce_origin:
        origin = websocket.headers.get("origin")
        if origin and not is_origin_allowed(origin, allowed_origins):
            await websocket.close(code=4403, reason="Origin not allowed")
            return

    if expected_token:
        # Accept the same credentials the HTTP side does. AuthMiddleware lets a
        # request through on either the session token *or* a valid kimo_session
        # cookie; requiring only the token here meant that on any install with
        # a session token configured, a logged-in browser got 200 on every API
        # call and a rejected handshake on every socket — which the UI could
        # only report as "lost connection to the session". The static token is
        # carried in a WebSocket subprotocol/Bearer header, never in the URL.
        token = _websocket_auth_token(websocket)
        if not verify_token(token, expected_token) and not _websocket_user(websocket):
            await websocket.close(code=4401, reason="Auth required")
            return

    selected_subprotocol = (
        _WS_TOKEN_PROTOCOL
        if expected_token
        and _WS_TOKEN_PROTOCOL in _websocket_offered_protocols(websocket)
        and verify_token(_websocket_auth_token(websocket), expected_token)
        else None
    )
    await websocket.accept(subprotocol=selected_subprotocol)

    # Check if session exists
    session = await asyncio.to_thread(load_session_by_id, session_id)
    if session is None:
        await websocket.close(code=4004, reason="Session not found")
        return

    # And that it is this user's. The handshake above only established that
    # *someone* is logged in; without this, another user's session id was a
    # live stream of their conversation. Same rule as the HTTP routes, from the
    # same function — a socket cannot raise an HTTPException, but it must not
    # answer a different question either.
    if not may_access_session(session, _websocket_user(websocket)):
        await websocket.close(code=4004, reason="Session not found")
        return

    # Check if session has history
    session_dir = session.kimo_cli_session.dir
    wire_file = session_dir / "wire.jsonl"
    has_history = await asyncio.to_thread(wire_file.exists)

    session_process = await runner.get_or_create_session(session_id)
    attached = False
    try:
        # False once the replay aborts: announcing completion would leave the
        # client holding a truncated conversation as its final view.
        replay_ok = True
        if has_history:
            # Attach WebSocket in replay mode before history replay
            await session_process.add_websocket_and_begin_replay(websocket)
            attached = True

            # Replay history
            try:
                # Flush the worker's in-memory wire merge buffer first, so the
                # replay below includes the segment still streaming right now
                # (thinking, text). No live worker or a failed ack just means
                # the replay stops at what is already on disk.
                await session_process.prepare_replay()
                await replay_history(websocket, session_dir)
            except Exception:
                replay_ok = False
                # Skip ``history_complete``: the client cleared its message list
                # when the first replayed frame arrived, so reporting success
                # here freezes the gap in place. Without the marker its 15s
                # fallback reconnects and retries from a clean read.
                logger.exception("Failed to replay history")

        # Check if WebSocket is still connected before continuing
        if not replay_ok or not await send_history_complete(websocket):
            logger.debug("WebSocket disconnected during history replay")
            return

        # Start session environment – if anything fails here, send an error
        # status so the client doesn't hang on "Connecting to environment...".
        try:
            # Ensure work_dir exists
            work_dir = Path(str(session.kimo_cli_session.work_dir))
            await asyncio.to_thread(lambda: work_dir.mkdir(parents=True, exist_ok=True))

            if not attached:
                # No history: attach and start worker
                session_process = await runner.get_or_create_session(session_id)
                await session_process.add_websocket_and_begin_replay(websocket)
                attached = True

            assert session_process is not None
            # End replay and start worker
            await session_process.end_replay(websocket)
            await session_process.start()
            await session_process.send_status_snapshot(websocket)
        except Exception as e:
            logger.warning(f"Failed to start session environment: {e}")
            try:
                error_status = SessionStatus(
                    session_id=session_id,
                    state="error",
                    seq=0,
                    worker_id=None,
                    reason="initialization_failed",
                    detail=str(e),
                    updated_at=datetime.now(UTC),
                )
                await websocket.send_text(
                    new_session_status_message(error_status).model_dump_json()
                )
            except Exception:
                pass
            return

        # Track whether we've updated last_session_id for this connection.
        # We defer the update until the first prompt message is actually forwarded,
        # so that merely opening/viewing a session does not change last_session_id.
        last_session_id_updated = False

        # Forward incoming messages to the subprocess
        while True:
            try:
                message = await websocket.receive_text()
                try:
                    in_message = JSONRPCInMessageAdapter.validate_json(message)
                except ValueError:
                    in_message = None

                if isinstance(in_message, JSONRPCPromptMessage):
                    await _send_session_prompt(session_process, in_message, message)
                    if not last_session_id_updated:
                        await asyncio.to_thread(_update_last_session_id, session)
                        last_session_id_updated = True
                else:
                    logger.debug(f"sending message to session {session_id}")
                    await session_process.send_message(message)
            except WebSocketDisconnect:
                logger.debug("WebSocket disconnected")
                break
            except Exception as e:
                logger.warning(f"WebSocket error: {e.__class__.__name__} {e}")
                break
    finally:
        if attached and session_process:
            await session_process.remove_websocket(websocket)


# Work dirs cache, keyed per caller identity: the list is filtered by each
# user's allowed roots, so one shared entry would leak (or hide) directories
# across users. The lock guards mutation from thread-pool workers.
_work_dirs_cache: dict[str, tuple[list[str], float]] = {}
_work_dirs_cache_lock = threading.Lock()
_WORK_DIRS_CACHE_TTL = 30.0  # seconds
_WORK_DIRS_FULL_ACCESS_KEY = "__full_access__"


def invalidate_work_dirs_cache() -> None:
    """Clear the work dirs cache."""
    with _work_dirs_cache_lock:
        _work_dirs_cache.clear()


def _work_dirs_cache_key(user: dict[str, Any] | None) -> str:
    """The cache partition for one caller, mirroring may_access_work_dir."""
    if user is None or user.get("auth_mode") == "local" or user.get("role") == "admin":
        return _WORK_DIRS_FULL_ACCESS_KEY
    return str(user.get("id"))


def _is_evolution_dir(path: str) -> bool:
    """True for paths under the internal self-evolution data root.

    Evolution artifacts (proposals, verify_runs, etc.) live under
    ``<share>/evolution/``.  They are not user work directories and must
    never surface in the "recent work dirs" picker.
    """
    root = str(get_share_dir() / "evolution")
    return path == root or path.startswith(root + os.sep)


def _is_im_bridge_dir(path: str) -> bool:
    """True for IM-bridge managed workspace directories.

    IM bridge sessions get a per-sender workspace under
    ``<share>/im_bridge/`` (see kimo_cli.web.im.runner.workspace_path).
    These are internal and must not surface in the "recent work dirs"
    picker or be remembered as the startup directory.
    """
    root = str(get_share_dir() / "im_bridge")
    return path == root or path.startswith(root + os.sep)


#: POSIX temp roots, matched only as anchored prefixes. A bare ``/tmp``
#: substring match also filtered ``/home/user/tmp_project`` and
#: ``/data/tmpfiles`` out of the picker — real temp locations are recognised
#: by whole path components, not substrings.
_POSIX_TEMP_ROOTS = (
    "/tmp",
    "/var/tmp",
    "/private/tmp",
    "/private/var/tmp",
    "/var/folders",
    "/private/var/folders",
)


def _is_temp_work_dir(path: str) -> bool:
    """True for throwaway directories that must not surface in the picker.

    Matching is component/anchor based: ``/tmp/abc123`` is temp, but
    ``/home/user/tmp_project``, ``/data/tmpfiles`` and ``C:\\tmp2\repo`` are
    legitimate directories that merely contain a ``tmp`` substring.
    """
    normalized = path.replace("\\", "/")
    for root in _POSIX_TEMP_ROOTS:
        if normalized == root or normalized.startswith(root + "/"):
            return True
    parts = [part for part in normalized.split("/") if part and part != "."]
    # A "C:"-style drive root followed by a ``Temp`` directory
    # (case-insensitive on Windows), e.g. ``C:\Temp\repo``.
    if len(parts) > 1 and len(parts[0]) == 2 and parts[0][1] == ":" and parts[1].lower() == "temp":
        return True
    # Per-user Windows temp: ``.../AppData/Local/Temp[/...]``.
    lowered = [part.lower() for part in parts]
    for idx in range(len(lowered) - 2):
        if lowered[idx : idx + 3] == ["appdata", "local", "temp"]:
            return True
    # Per-user cache directories (``~/.cache/...``).
    return ".cache" in parts


def _get_work_dirs_sync(user: dict[str, Any] | None = None) -> list[str]:
    """Synchronous helper for get_work_dirs (runs in thread pool).

    Filtered by the caller's allowed work-dir roots: in a multi-user
    deployment the picker must not offer one user another user's (or the
    host's) directories.
    """
    import time

    # Check cache
    now = time.time()
    cache_key = _work_dirs_cache_key(user)
    with _work_dirs_cache_lock:
        cached = _work_dirs_cache.get(cache_key)
    if cached is not None and (now - cached[1]) < _WORK_DIRS_CACHE_TTL:
        return cached[0]

    # Build fresh list
    metadata = load_metadata()
    work_dirs: list[str] = []
    for wd in metadata.work_dirs:
        # Filter out temporary directories
        if _is_temp_work_dir(wd.path):
            continue
        # Filter out internal self-evolution artifact directories
        # (verify_runs, proposals, ...) that leaked into metadata.
        if _is_evolution_dir(wd.path):
            continue
        # Filter out IM-bridge managed workspaces (per-sender internal dirs).
        if _is_im_bridge_dir(wd.path):
            continue
        # The computer-use workspace belongs to its own entry, not the picker.
        if _is_computer_workspace(wd.path):
            continue
        # Filter out directories the caller may not select.
        if not may_access_work_dir(wd.path, user):
            continue
        # Verify directory exists
        if Path(wd.path).exists():
            work_dirs.append(wd.path)

    # Update cache
    result = work_dirs[:20]
    with _work_dirs_cache_lock:
        _work_dirs_cache[cache_key] = (result, now)
    return result


@work_dirs_router.get("/", summary="List available work directories")
async def get_work_dirs(request: Request) -> list[str]:
    """Get a list of available work directories from metadata."""
    from kimo_cli.web.user_auth import user_from_connection

    try:
        user = user_from_connection(request)
    except Exception:  # pragma: no cover - defensive
        user = None
    return await asyncio.to_thread(_get_work_dirs_sync, user)


@work_dirs_router.get("/startup", summary="Get the startup directory")
async def get_startup_dir(request: Request) -> str:
    """Get the last selected directory, falling back to the app default."""
    from kimo_cli.web.user_auth import get_current_user as _get_current_user

    # last_work_dir is global metadata: in a multi-user deployment it may name
    # another user's directory, so it is filtered by the caller's work-dir
    # roots exactly like the work-dirs listing, and an unauthorized caller
    # falls back to the app default instead of learning that path.
    user = _get_current_user(request)

    def _startup_dir() -> str:
        # metadata.json read + is_dir() stat: blocking I/O, runs in a worker.
        last_work_dir = load_metadata().last_work_dir
        if (
            last_work_dir
            and not _is_evolution_dir(last_work_dir)
            and not _is_im_bridge_dir(last_work_dir)
            and may_access_work_dir(last_work_dir, user)
            and Path(last_work_dir).is_dir()
        ):
            # A computer-use session makes its reserved workspace the last work
            # dir. The picker must offer its parent instead: the reserved
            # directory itself rejects ordinary sessions. Older builds could nest
            # the workspace inside itself, so walk out of every level; the name
            # rule is the same one the create guard uses.
            base = Path(last_work_dir)
            while _is_computer_workspace(base):
                base = base.parent
            return str(base)
        return cast(str, request.app.state.startup_dir)

    return await asyncio.to_thread(_startup_dir)


class DiscoveredAgent(BaseModel):
    """A discovered agent spec, exposed to the frontend."""

    name: str
    path: str
    source: str


def _discover_agents_sync(work_dir: str | None) -> list[DiscoveredAgent]:
    # No work_dir → only return user-global specs. Pass a non-existent path;
    # discover_user_agent_specs silently skips missing project dirs.
    wd_path = Path(work_dir).expanduser() if work_dir else Path("/nonexistent")
    discovered = discover_user_agent_specs(wd_path)
    # A discovered spec whose name matches a built-in can never run: create
    # resolves built-ins first. Offering it in the picker meant choosing an
    # agent that silently runs as the packaged one.
    return [
        DiscoveredAgent(name=d.name, path=str(d.path), source=d.source)
        for d in discovered
        if builtin_agent_file(d.name) is None
    ]


@agents_router.get("/discovered", summary="List discovered agent specs")
async def get_discovered_agents(
    request: Request, work_dir: str | None = None
) -> list[DiscoveredAgent]:
    """List discovered agent specs from ~/.kimo/agents and optional project dir."""
    from kimo_cli.web.user_auth import user_from_connection

    try:
        user = user_from_connection(request)
    except Exception:  # pragma: no cover - defensive
        user = None
    if work_dir is not None:
        # The scan reads whatever directory the caller names; in a multi-user
        # deployment it must stay inside that caller's allowed roots.
        # Anonymous/static-token, local_owner and admin callers keep the
        # single-user behaviour (may_access_work_dir returns True for them).
        _ensure_work_dir_allowed(Path(work_dir).expanduser(), user)
    return await asyncio.to_thread(_discover_agents_sync, work_dir)


async def _communicate_with_timeout(
    proc: asyncio.subprocess.Process, timeout: float
) -> tuple[bytes, bytes]:
    """Run ``communicate`` with a timeout, killing the child if it expires.

    ``asyncio.wait_for`` cancels the wait but not the process; without this a
    slow git would be left running as an orphan after the timeout.
    """
    try:
        return await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        await proc.wait()
        raise


def _is_app_runtime_path(rel_path: str) -> bool:
    """True if a git-diff path is app-runtime/metadata noise, not user output.

    The git-diff panel is meant to show what a conversation *produced*. Files
    the app maintains on its own (session storage, Office/WPS temp lock files,
    editor/bytecode artifacts) are excluded so the panel does not mix 9 sessions'
    metadata and temp files into the numbers.

    ``git diff --numstat`` quotes paths containing non-ASCII/whitespace (e.g.
    ``"output/.~...pptx"``), so strip surrounding quotes before matching.
    """
    p = rel_path.strip('"')
    if p.startswith("session-data/"):
        return True
    name = p.rsplit("/", 1)[-1]
    if name.startswith(".~"):  # Office/WPS temp lock file
        return True
    if name.endswith((".tmp", ".swp", ".pyc", ".DS_Store")):
        return True
    return "/__pycache__/" in p or p.endswith("/__pycache__")


async def _git_output(work_dir: Path, *args: str) -> bytes:
    """Return stdout from git, or turn a failed command into a visible error."""
    proc = await asyncio.create_subprocess_exec(
        "git",
        *args,
        cwd=str(work_dir),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=get_clean_env(),
    )
    stdout, stderr = await _communicate_with_timeout(proc, 5.0)
    if proc.returncode != 0:
        detail = os.fsdecode(stderr).strip() or f"exit status {proc.returncode}"
        raise RuntimeError(f"git {args[0]} failed: {detail}")
    return stdout


def _parse_name_status_z(output: bytes) -> list[tuple[str, str]]:
    """Parse ``git diff --name-status -z``, including rename/copy pairs."""
    tokens = iter(output.split(b"\0"))
    changes: list[tuple[str, str]] = []
    for raw_status in tokens:
        if not raw_status:
            continue
        try:
            raw_path = next(tokens)
            change = os.fsdecode(raw_status)
            if change.startswith(("R", "C")):
                raw_path = next(tokens)  # display and merge by the destination
            changes.append((os.fsdecode(raw_path), change))
        except StopIteration as e:
            raise ValueError("Malformed git name-status output") from e
    return changes


def _parse_numstat_z(output: bytes) -> dict[str, tuple[int, int]]:
    """Parse numstat NUL records and merge them by the destination path."""
    tokens = iter(output.split(b"\0"))
    stats: dict[str, tuple[int, int]] = {}
    for record in tokens:
        if not record:
            continue
        parts = record.split(b"\t", 2)
        if len(parts) != 3:
            raise ValueError("Malformed git numstat output")
        raw_add, raw_delete, raw_path = parts
        try:
            if not raw_path:  # rename/copy: empty path, then source, destination
                next(tokens)
                raw_path = next(tokens)
            additions = 0 if raw_add == b"-" else int(raw_add)
            deletions = 0 if raw_delete == b"-" else int(raw_delete)
        except (StopIteration, ValueError) as e:
            raise ValueError("Malformed git numstat output") from e
        stats[os.fsdecode(raw_path)] = (additions, deletions)
    return stats


@router.get("/{session_id}/git-diff", summary="Get git diff stats")
async def get_session_git_diff(session_id: UUID, http_request: Request) -> GitDiffStats:
    """Get git diff stats for the session's work directory."""
    session = await asyncio.to_thread(load_session_by_id, session_id)
    if session is None:
        raise HTTPException(status_code=404, detail="Session not found")
    ensure_session_access(session, http_request)

    work_dir = Path(str(session.kimo_cli_session.work_dir))
    if not (work_dir / ".git").exists():
        return GitDiffStats(is_git_repo=False)

    try:
        check_proc = await asyncio.create_subprocess_exec(
            "git",
            "rev-parse",
            "--verify",
            "HEAD",
            cwd=str(work_dir),
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
            env=get_clean_env(),
        )
        await _communicate_with_timeout(check_proc, 5.0)
        has_head = check_proc.returncode == 0

        # An unborn HEAD cannot be a diff base. The index is still meaningful:
        # diff it against the empty tree rather than dropping staged files.
        diff_base = ["HEAD", "--"] if has_head else ["--cached", "--"]
        numstat_output, name_status_output, untracked_output = await asyncio.gather(
            _git_output(work_dir, "diff", "--numstat", "-z", "--find-renames", *diff_base),
            _git_output(work_dir, "diff", "--name-status", "-z", "--find-renames", *diff_base),
            _git_output(work_dir, "ls-files", "--others", "--exclude-standard", "-z"),
        )
        numstat = _parse_numstat_z(numstat_output)
        changes = _parse_name_status_z(name_status_output)

        status_map: dict[str, Literal["added", "modified", "deleted", "renamed"]] = {
            "A": "added",
            "C": "added",
            "D": "deleted",
            "R": "renamed",
        }
        files: list[GitFileDiff] = []
        total_add, total_del = 0, 0
        for path, change in changes:
            if _is_app_runtime_path(path):
                continue
            additions, deletions = numstat.get(path, (0, 0))
            total_add += additions
            total_del += deletions
            files.append(
                GitFileDiff(
                    path=path,
                    additions=additions,
                    deletions=deletions,
                    status=status_map.get(change[:1], "modified"),
                )
            )

        for raw_path in untracked_output.split(b"\0"):
            if not raw_path:
                continue
            path = os.fsdecode(raw_path)
            if _is_app_runtime_path(path):
                continue
            files.append(
                GitFileDiff(
                    path=path,
                    additions=0,
                    deletions=0,
                    status="added",
                )
            )

        return GitDiffStats(
            is_git_repo=True,
            has_changes=len(files) > 0,
            total_additions=total_add,
            total_deletions=total_del,
            files=files,
        )
    except TimeoutError:
        return GitDiffStats(is_git_repo=True, error="Git command timed out")
    except Exception as e:
        return GitDiffStats(is_git_repo=True, error=str(e))
