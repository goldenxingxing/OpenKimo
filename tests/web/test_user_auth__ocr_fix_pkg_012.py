"""OCR fix pkg_012: ?token= user sessions resolve on the SSE/download allowlist."""

from __future__ import annotations

from typing import Any

import pytest

from kimo_cli.web import user_auth


class _Conn:
    """Minimal HTTPConnection stand-in (scope + cookies/headers/query)."""

    def __init__(self, path: str, query: dict[str, str] | None = None, method: str = "GET"):
        self.cookies: dict[str, str] = {}
        self.headers: dict[str, str] = {}
        self.scope = {"method": method, "path": path}
        self.query_params = query or {}


class _Db:
    def close(self) -> None:
        pass


@pytest.fixture(autouse=True)
def _fake_session(monkeypatch):
    def get_user_session(db: Any, token: str) -> dict[str, Any] | None:
        return {"id": "u1", "role": "user"} if token == "tok" else None

    monkeypatch.setattr(user_auth, "get_user_session", get_user_session)
    monkeypatch.setattr(user_auth, "get_db", lambda: _Db())


def test_query_token_resolves_on_sse_paths() -> None:
    conn = _Conn("/api/sessions/s1/events", {"token": "tok"})
    assert user_auth.user_from_connection(conn) == {"id": "u1", "role": "user"}  # type: ignore[arg-type]


def test_query_token_rejected_off_the_allowlist() -> None:
    conn = _Conn("/api/sessions/s1/messages", {"token": "tok"})
    assert user_auth.user_from_connection(conn) is None  # type: ignore[arg-type]


def test_query_token_requires_get() -> None:
    conn = _Conn("/api/sessions/s1/events", {"token": "tok"}, method="POST")
    assert user_auth.user_from_connection(conn) is None  # type: ignore[arg-type]


def test_download_path_accepts_query_token() -> None:
    conn = _Conn("/api/sessions/s1/files/a.png", {"token": "tok"})
    assert user_auth.user_from_connection(conn) is not None  # type: ignore[arg-type]
