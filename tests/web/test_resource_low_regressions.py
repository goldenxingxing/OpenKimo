"""Direct regressions for the third batch of resource-safety fixes."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from fastapi import Request, Response, WebSocket
from starlette.websockets import WebSocketState

from kimo_cli.web.api import auth_user, mcp
from kimo_cli.web.api import sessions as sessions_api
from kimo_cli.web.runner import process as runner_process
from kimo_cli.web.store import sessions as session_store


def test_login_kdf_does_not_hold_a_database_session(monkeypatch: pytest.MonkeyPatch) -> None:
    active_sessions = 0
    opened_sessions = 0

    @contextmanager
    def tracked_db_session() -> Iterator[object]:
        nonlocal active_sessions, opened_sessions
        active_sessions += 1
        opened_sessions += 1
        try:
            yield object()
        finally:
            active_sessions -= 1

    user = {
        "id": "user-1",
        "username": "admin",
        "role": "admin",
        "password_hash": "stored-hash",
        "is_active": True,
    }
    monkeypatch.setattr(auth_user, "db_session", tracked_db_session)
    monkeypatch.setattr(auth_user, "get_user_by_username", lambda _db, _username: user)

    def verify_outside_db(password: str, password_hash: str) -> bool:
        assert (password, password_hash) == ("secret", "stored-hash")
        assert active_sessions == 0
        return True

    def create_in_new_db_session(_db: object, user_id: str, *, expires_in_seconds: int) -> str:
        assert user_id == "user-1"
        assert expires_in_seconds > 0
        assert active_sessions == 1
        assert opened_sessions == 2
        return "new-session-token"

    monkeypatch.setattr(auth_user, "verify_password", verify_outside_db)
    monkeypatch.setattr(auth_user, "create_user_session", create_in_new_db_session)

    response = Response()
    result = auth_user.login(auth_user.LoginRequest(username="admin", password="secret"), response)

    assert result.user_id == "user-1"
    assert opened_sessions == 2
    assert active_sessions == 0
    assert "new-session-token" in response.headers["set-cookie"]


class _MCPRunner:
    async def restart_running_workers(self, *, reason: str, force: bool) -> SimpleNamespace:
        assert (reason, force) == ("mcp_update", False)
        return SimpleNamespace(restarted_session_ids=[], skipped_busy_session_ids=[])


@pytest.mark.anyio
async def test_mcp_file_io_runs_off_the_event_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("KIMO_SHARE_DIR", str(tmp_path / "share"))
    monkeypatch.setenv(mcp.ENV_ALLOW_STDIO_MCP, "0")
    operations: list[tuple[str, threading.Thread]] = []
    original_load = mcp.load_mcp_document
    original_save_document = mcp.save_mcp_document
    original_save_text = mcp.save_mcp_text
    original_read_text = Path.read_text

    def record_load() -> dict[str, Any]:
        operations.append(("load", threading.current_thread()))
        return original_load()

    def record_save_document(document: dict[str, Any]) -> None:
        operations.append(("save-document", threading.current_thread()))
        original_save_document(document)

    def record_save_text(content: str) -> None:
        operations.append(("save-text", threading.current_thread()))
        original_save_text(content)

    def record_read_text(path: Path, *args: Any, **kwargs: Any) -> str:
        if path == tmp_path / "share" / "mcp.json":
            operations.append(("read-text", threading.current_thread()))
        return original_read_text(path, *args, **kwargs)

    monkeypatch.setattr(mcp, "load_mcp_document", record_load)
    monkeypatch.setattr(mcp, "save_mcp_document", record_save_document)
    monkeypatch.setattr(mcp, "save_mcp_text", record_save_text)
    monkeypatch.setattr(Path, "read_text", record_read_text)
    request = cast(
        "Request",
        SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(restrict_sensitive_apis=False))),
    )
    runner = cast(Any, _MCPRunner())

    await mcp.list_mcp_servers(request, {})
    await mcp.create_mcp_server(
        mcp.CreateMCPServerRequest(name="a", config={"url": "https://a.example/mcp"}),
        request,
        runner,
        {},
    )
    raw = await mcp.get_raw_mcp_config(request, {})
    await mcp.put_raw_mcp_config(
        mcp.WriteRawMCPConfigRequest(content=raw.content), request, runner, {}
    )

    assert {name for name, _thread in operations} == {
        "load",
        "save-document",
        "save-text",
        "read-text",
    }
    main_thread_operations = [
        name for name, thread in operations if thread is threading.main_thread()
    ]
    assert not main_thread_operations, main_thread_operations


@pytest.mark.anyio
async def test_generate_title_extracts_wire_off_the_event_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = SimpleNamespace(kimo_cli_session=SimpleNamespace(dir=tmp_path))
    monkeypatch.setattr(sessions_api, "get_editable_session", lambda *_args: session)
    monkeypatch.setattr(
        "kimo_cli.session_state.load_session_state",
        lambda _session_dir: SimpleNamespace(title_generated=False),
    )
    extraction_threads: list[threading.Thread] = []

    def extract(session_dir: Path) -> None:
        assert session_dir == tmp_path
        extraction_threads.append(threading.current_thread())
        return None

    monkeypatch.setattr(sessions_api, "extract_first_turn_from_wire", extract)

    response = await sessions_api.generate_session_title(
        sessions_api.uuid4(),
        cast("Request", SimpleNamespace()),
        None,
        cast(Any, SimpleNamespace()),
    )

    assert response.title == "Untitled"
    assert extraction_threads and extraction_threads[0] is not threading.main_thread()


class _SendingWebSocket:
    client_state = WebSocketState.CONNECTED

    def __init__(self) -> None:
        self.sent = asyncio.Event()
        self.messages: list[str] = []

    async def send_text(self, message: str) -> None:
        self.messages.append(message)
        self.sent.set()


@pytest.mark.anyio
async def test_websocket_queue_counts_utf8_bytes_on_enqueue_and_dequeue() -> None:
    ws = _SendingWebSocket()
    channel = runner_process._WebSocketChannel(cast("WebSocket", ws))
    message = "你好"

    assert channel.enqueue(message)
    assert channel._queued_bytes == len(message.encode("utf-8"))

    async def on_dead(_ws: WebSocket) -> None:
        return None

    channel.start_writing(on_dead)
    try:
        await asyncio.wait_for(ws.sent.wait(), timeout=1)
        assert ws.messages == [message]
        assert channel._queued_bytes == 0
    finally:
        await channel.shutdown()


def test_auto_archive_failure_is_recorded_and_retried_next_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A single unwritable session must not abort the pass or 500 the list.

    Batch 6 changed the contract pinned here: the failure is recorded, the
    pass completes, and the throttle timestamp advances — retrying the failed
    session is the next throttled run's job, not every session-list GET's.
    """
    now = [1000.0]
    monkeypatch.setattr(session_store, "_last_auto_archive_time", 0.0)
    monkeypatch.setattr(session_store, "AUTO_ARCHIVE_INTERVAL", 300.0)
    monkeypatch.setattr(session_store.time, "time", lambda: now[0])
    monkeypatch.setattr(session_store, "_should_auto_archive", lambda *_args: True)
    builds = 0
    saves = 0

    def build_index() -> list[SimpleNamespace]:
        nonlocal builds
        builds += 1
        context = tmp_path / "context.jsonl"
        context.write_text("{}\n", encoding="utf-8")
        return [
            SimpleNamespace(
                session_id="s1",
                session_dir=tmp_path,
                context_file=context,
                last_updated=None,
                state=SimpleNamespace(archived=False, archived_at=None),
            )
        ]

    def save_state(_state: object, _session_dir: Path) -> None:
        nonlocal saves
        saves += 1
        if saves == 1:
            raise OSError("disk busy")

    monkeypatch.setattr(session_store, "_build_sessions_index", build_index)
    monkeypatch.setattr(session_store, "save_session_state", save_state)
    monkeypatch.setattr(session_store, "invalidate_sessions_cache", lambda: None)

    # No raise: the failure is logged, the pass completes, throttle advances.
    assert session_store.run_auto_archive() == 0
    assert session_store._last_auto_archive_time == 1000.0

    # Within the interval the failed session is not rescanned on every call.
    assert session_store.run_auto_archive() == 0
    assert builds == 1

    # The next throttled run retries it and archives it.
    now[0] = 1400.0
    assert session_store.run_auto_archive() == 1
    assert session_store._last_auto_archive_time == 1400.0
    assert builds == 2
    assert saves == 2


def test_search_only_derives_titles_for_candidates_not_already_matched(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def entry(title: str, work_dir: str) -> SimpleNamespace:
        return SimpleNamespace(
            title=title,
            work_dir=work_dir,
            state=SimpleNamespace(archived=False, owner_id=None),
        )

    title_match = entry("Needle already present", "/work/a")
    work_dir_match = entry("Untitled", "/work/NEEDLE-project")
    derived_match = entry("Untitled", "/work/b")
    no_match = entry("Untitled", "/work/c")
    entries = [title_match, work_dir_match, derived_match, no_match]
    refreshed: list[SimpleNamespace] = []

    def ensure_title(candidate: SimpleNamespace, *, refresh: bool) -> None:
        assert refresh is True
        refreshed.append(candidate)
        candidate.title = "Derived NEEDLE" if candidate is derived_match else "Unrelated"

    monkeypatch.setattr(session_store, "_load_sessions_index_cached", lambda: entries)
    monkeypatch.setattr(session_store, "_ensure_title", ensure_title)
    monkeypatch.setattr(session_store, "_build_joint_session", lambda candidate: candidate)

    result = session_store.load_sessions_page(query="nEeDlE")

    assert result == [title_match, work_dir_match, derived_match]
    assert refreshed == [derived_match, no_match]
