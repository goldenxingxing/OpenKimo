"""Regression tests for the fourth batch of reviewed backend findings.

Covers: the initial admin password staying out of the logs, the bcrypt
72-byte policy being consistent across create/login/reset, bounded
opportunistic cleanup of expired sessions, and /assets/ error responses
not being cached as immutable.
"""

from __future__ import annotations

import stat
import sys
import time
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from kimo_cli.utils.logging import logger
from kimo_cli.web.api import auth_user
from kimo_cli.web.app import STATIC_DIR, create_app
from kimo_cli.web.db import crud
from kimo_cli.web.db.database import db_session, init_db

_TEST_ADMIN_PASSWORD = "test-admin-password"

_needs_static = pytest.mark.skipif(not STATIC_DIR.exists(), reason="web static assets not built")


@pytest.fixture
def fresh_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KIMO_SHARE_DIR", str(tmp_path))
    monkeypatch.setenv("KIMO_INITIAL_ADMIN_PASSWORD", _TEST_ADMIN_PASSWORD)
    init_db()


def test_initial_admin_password_is_printed_once_and_never_logged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The generated admin credential is a stdout hint, not a log record.

    Log records get shipped to files and aggregators; a password in them is a
    secret at rest in places nobody scrubs. It used to go through
    ``logger.warning`` *and* stdout.
    """
    monkeypatch.setenv("KIMO_SHARE_DIR", str(tmp_path))
    monkeypatch.delenv("KIMO_INITIAL_ADMIN_PASSWORD", raising=False)

    logged: list[str] = []
    sink_id = logger.add(lambda message: logged.append(str(message)), level="WARNING")
    try:
        init_db()
    finally:
        logger.remove(sink_id)

    captured = capsys.readouterr()
    credential_path = tmp_path / "initial-admin-password.txt"
    assert credential_path.exists(), f"expected credential file, got: {captured.err!r}"
    if sys.platform != "win32":
        # Windows reports writable files as 0o666 regardless of os.chmod(0o600).
        assert stat.S_IMODE(credential_path.stat().st_mode) == 0o600
    password = credential_path.read_text(encoding="utf-8").strip()
    assert password, "generated password must not be empty"
    assert password not in captured.out
    assert password not in captured.err
    assert all(password not in record for record in logged), (
        "initial admin password must never reach the logger"
    )


class TestPasswordLengthPolicy:
    """bcrypt reads at most 72 bytes; the policy is the same on every path."""

    def test_hash_rejects_overlong_password(self) -> None:
        with pytest.raises(crud.PasswordTooLongError):
            crud.hash_password("a" * 73)
        # Exactly at the limit is fine.
        crud.hash_password("a" * 72)

    def test_limit_is_utf8_bytes_not_characters(self) -> None:
        # 37 two-byte characters = 74 UTF-8 bytes: over the limit.
        with pytest.raises(crud.PasswordTooLongError):
            crud.hash_password("密" * 37)

    def test_policy_holds_without_passlib(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The PBKDF2 fallback must not silently accept what bcrypt rejects."""
        monkeypatch.setattr(crud, "_pwd_context", None)
        with pytest.raises(crud.PasswordTooLongError):
            crud.hash_password("a" * 73)
        hashed = crud.hash_password("a" * 72)
        assert crud.verify_password("a" * 72, hashed)

    def test_overlong_password_never_verifies(self) -> None:
        """A password we refuse to hash can never match — no backend error."""
        hashed = crud.hash_password("a" * 72)
        assert not crud.verify_password("a" * 73, hashed)
        assert not crud.verify_password("a" * 72 + "密", hashed)

    def test_create_and_reset_reject_overlong_passwords(self, fresh_db: None) -> None:
        with db_session() as db:
            with pytest.raises(crud.PasswordTooLongError):
                crud.create_user(db, "bob", "a" * 73)
            assert crud.get_user_by_username(db, "bob") is None

            admin = crud.get_user_by_username(db, "admin")
            assert admin is not None
            with pytest.raises(crud.PasswordTooLongError):
                crud.update_user(db, admin["id"], password="a" * 73)
            # The failed reset changed nothing: the old password still works.
            assert crud.verify_password(_TEST_ADMIN_PASSWORD, admin["password_hash"])


@pytest.fixture
def auth_client(fresh_db: None) -> Iterator[TestClient]:
    app = FastAPI()
    app.include_router(auth_user.router)
    with TestClient(app, raise_server_exceptions=True) as test_client:
        yield test_client


def test_overlong_password_login_is_a_clean_401(auth_client: TestClient) -> None:
    """Login with an overlong password must not reach the bcrypt backend."""
    response = auth_client.post("/api/auth/login", json={"username": "admin", "password": "a" * 73})
    assert response.status_code == 401, response.text


def test_overlong_password_is_a_400_from_the_app() -> None:
    """create_app turns PasswordTooLongError into a 400, not a 500."""
    app = create_app(session_token="test-token")

    @app.post("/__test/raise-password-too-long")
    async def _raise() -> None:  # pyright: ignore[reportUnusedFunction]
        raise crud.PasswordTooLongError("password must be at most 72 bytes")

    client = TestClient(app, raise_server_exceptions=True)
    client.cookies.set("session_token", "test-token")
    response = client.post("/__test/raise-password-too-long")
    assert response.status_code == 400, response.text
    assert "72" in response.json()["detail"]


def test_expired_sessions_are_pruned_opportunistically_and_boundedly(
    fresh_db: None,
) -> None:
    """Each login sweeps one bounded batch of expired rows, so the table
    drains instead of only ever growing."""
    with db_session() as db:
        admin = crud.get_user_by_username(db, "admin")
        assert admin is not None
        now = time.time()
        for i in range(150):
            db.execute(
                "INSERT INTO user_sessions (token, user_id, created_at, expires_at)"
                " VALUES (?, ?, ?, ?)",
                (f"expired-{i}", admin["id"], now - 2000, now - 1000),
            )
        db.commit()

        crud.create_user_session(db, admin["id"])
        remaining = db.execute(
            "SELECT COUNT(*) FROM user_sessions WHERE expires_at < ?", (now,)
        ).fetchone()[0]
        assert remaining == 50, "one login prunes exactly one bounded batch"

        crud.create_user_session(db, admin["id"])
        remaining = db.execute(
            "SELECT COUNT(*) FROM user_sessions WHERE expires_at < ?", (now,)
        ).fetchone()[0]
        assert remaining == 0, "repeated logins drain the backlog"

        # The sessions just created are live and untouched.
        live = db.execute("SELECT COUNT(*) FROM user_sessions").fetchone()[0]
        assert live == 2


@_needs_static
def test_missing_asset_is_not_cached_as_immutable() -> None:
    """An immutable 404 is cached for a year too — the asset that appears on
    the next deploy would stay unreachable until the entry ages out."""
    app = create_app(session_token="test-token")
    client = TestClient(app)
    client.cookies.set("session_token", "test-token")

    response = client.get("/assets/definitely-not-there-9f8e7d6c.js")
    assert response.status_code == 404, response.status_code
    cache_control = response.headers.get("cache-control", "")
    assert "immutable" not in cache_control, (
        f"non-2xx /assets/ response must not be immutable, got: {cache_control!r}"
    )
