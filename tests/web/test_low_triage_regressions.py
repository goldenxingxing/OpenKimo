"""Regression tests for historical low-severity functional findings."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast

import pytest
from fastapi import HTTPException
from starlette.websockets import WebSocket, WebSocketState

from kimo_cli.acp.server import _MAX_SESSION_LOCKS, ACPServer
from kimo_cli.web.api import admin, admin_wiki, branding
from kimo_cli.web.api import sessions as sessions_api
from kimo_cli.web.db import crud
from kimo_cli.web.runner import messages
from kimo_cli.web.store import sessions as session_store


def test_acp_session_locks_are_bounded_with_unlocked_lru_eviction() -> None:
    server = ACPServer()
    for index in range(_MAX_SESSION_LOCKS + 20):
        server._lock_for_session(f"session-{index}")

    assert len(server._session_locks) <= _MAX_SESSION_LOCKS
    assert server._lock_for_session("session-new") is server._session_locks["session-new"]


def test_websocket_auth_skips_malformed_protocol_and_uses_a_later_valid_one() -> None:
    token = "the-session-token"
    encoded = "dGhlLXNlc3Npb24tdG9rZW4"
    websocket = SimpleNamespace(
        headers={
            "sec-websocket-protocol": (
                f"kimo-auth.%%%not-base64%%%, {sessions_api._WS_AUTH_PROTOCOL_PREFIX}{encoded}"
            )
        }
    )

    assert sessions_api._websocket_auth_token(cast(WebSocket, websocket)) == token


def test_whitespace_query_uses_the_same_filter_and_title_refresh_decision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entry = SimpleNamespace(
        state=SimpleNamespace(archived=False, owner_id=None),
        title="Untitled",
        work_dir="/tmp/project",
    )
    refreshed: list[Any] = []

    monkeypatch.setattr(session_store, "_load_sessions_index_cached", lambda: [entry])
    monkeypatch.setattr(
        session_store,
        "_ensure_title",
        lambda value, refresh=False: refreshed.append((value, refresh)),
    )
    monkeypatch.setattr(session_store, "_build_joint_session", lambda value: value)

    result = session_store.load_sessions_page(query="   ")

    assert result == [entry]
    assert refreshed == [(entry, True)]


def test_admin_password_policy_rejects_short_password() -> None:
    with pytest.raises(HTTPException) as excinfo:
        admin._validate_password_strength("short")

    assert excinfo.value.status_code == 400


def test_stdlib_password_scheme_keeps_supporting_legacy_overlong_passwords() -> None:
    password = "legacy-" + "x" * 90
    hashed = crud._hash_pbkdf2(password)

    assert crud.verify_password(password, hashed)


def test_branding_logo_url_is_bounded() -> None:
    with pytest.raises(ValueError, match="<= 2048"):
        branding.UpdateBrandingRequest(logo_url="https://example.com/" + "x" * 2048)


async def test_admin_wiki_only_maps_deliberate_page_not_found_to_404(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The wiki root is not configured on every runner (CI lacks
    # OPENKIMO_WIKI_ROOT / OPENKIMO_APP_DATA_DIR, so _wiki_manager() raises
    # 503 before the page function ever runs). Stub the factory so this test
    # exercises the FileNotFoundError mapping rather than environment setup.
    monkeypatch.setattr(admin_wiki, "_wiki_manager", lambda: object())

    def missing_page(manager: Any) -> None:
        raise FileNotFoundError("concepts/missing.md")

    def os_level_missing(manager: Any) -> None:
        raise FileNotFoundError(2, "No such file or directory", "/tmp/page.md")

    with pytest.raises(HTTPException) as excinfo:
        await admin_wiki._call(missing_page)
    assert excinfo.value.status_code == 404

    with pytest.raises(FileNotFoundError):
        await admin_wiki._call(os_level_missing)


async def test_history_complete_uses_application_state_for_send_side() -> None:
    sent: list[str] = []

    class FakeWebSocket:
        client_state = WebSocketState.CONNECTED
        application_state = WebSocketState.DISCONNECTED

        async def send_text(self, text: str) -> None:
            sent.append(text)

    assert not await messages.send_history_complete(cast(WebSocket, FakeWebSocket()))
    assert sent == []
