"""Phase 2 batch 4c: users.provenance stops the ``local`` username being hijacked (C2096)."""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from kimo_cli.web.api import admin
from kimo_cli.web.db.crud import (
    PROVENANCE_BOOTSTRAP,
    PROVENANCE_CREATED,
    PROVENANCE_LEGACY,
    PROVENANCE_LOCAL_OWNER,
    create_user,
    get_user_by_username,
)
from kimo_cli.web.db.database import db_session, ensure_local_owner, init_db
from kimo_cli.web.user_auth import require_admin

_OLD_USERS_TABLE = """
CREATE TABLE users (
    id TEXT PRIMARY KEY,
    username TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'user',
    is_active INTEGER NOT NULL DEFAULT 1,
    created_at REAL NOT NULL
)
"""


def _legacy_db(share: Path, rows: list[tuple[str, str, str]]) -> None:
    share.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(share / "users.db")
    try:
        conn.execute(_OLD_USERS_TABLE)
        for user_id, username, role in rows:
            conn.execute(
                "INSERT INTO users (id, username, password_hash, role, is_active, created_at) "
                "VALUES (?, ?, ?, ?, 1, ?)",
                (user_id, username, "x", role, time.time()),
            )
        conn.commit()
    finally:
        conn.close()


def _provenance(share: Path, username: str) -> str | None:
    conn = sqlite3.connect(share / "users.db")
    try:
        row = conn.execute(
            "SELECT provenance FROM users WHERE username = ?", (username,)
        ).fetchone()
    finally:
        conn.close()
    return str(row[0]) if row is not None else None


@pytest.fixture
def share(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "share"
    monkeypatch.setenv("KIMO_SHARE_DIR", str(path))
    return path


def test_init_db_records_bootstrap_provenance(share: Path) -> None:
    init_db()
    assert _provenance(share, "admin") == PROVENANCE_BOOTSTRAP


def test_ensure_local_owner_creates_and_reuses_a_local_owner_row(share: Path) -> None:
    init_db()
    first = ensure_local_owner()
    assert first is not None
    assert first["username"] == "local"
    assert first["role"] == "admin"
    assert first["provenance"] == PROVENANCE_LOCAL_OWNER

    second = ensure_local_owner()
    assert second is not None
    assert second["id"] == first["id"]

    with db_session() as db:
        db.execute("UPDATE users SET role = 'user', is_active = 0 WHERE username = 'local'")
        db.commit()
    repaired = ensure_local_owner()
    assert repaired is not None
    assert repaired["role"] == "admin" and repaired["is_active"] == 1


def test_create_user_refuses_the_reserved_local_username(share: Path) -> None:
    init_db()
    with db_session() as db:
        with pytest.raises(ValueError, match="reserved"):
            create_user(db, "local", "secret12")
        assert get_user_by_username(db, "local") is None
    # Case/whitespace variants that still normalise to the reserved name.
    with db_session() as db, pytest.raises(ValueError, match="reserved"):
        create_user(db, " Local ", "secret12")


def test_admin_api_refuses_to_create_local(share: Path) -> None:
    init_db()
    app = FastAPI()
    app.include_router(admin.router)
    app.dependency_overrides[require_admin] = lambda: {"id": "admin", "role": "admin"}
    with TestClient(app) as client:
        response = client.post(
            "/api/admin/users",
            json={"username": "local", "password": "Str0ngPassw0rd!", "role": "admin"},
        )
    assert response.status_code == 400
    assert ensure_local_owner() is not None
    assert _provenance(share, "local") == PROVENANCE_LOCAL_OWNER


def test_legacy_migration_marks_existing_rows_and_keeps_local_admin_owner(share: Path) -> None:
    _legacy_db(
        share,
        [
            ("u-admin", "admin", "admin"),
            ("u-bob", "bob", "user"),
            ("u-local", "local", "admin"),
        ],
    )
    init_db()
    assert _provenance(share, "admin") == PROVENANCE_LEGACY
    assert _provenance(share, "bob") == PROVENANCE_LEGACY
    assert _provenance(share, "local") == PROVENANCE_LOCAL_OWNER
    owner = ensure_local_owner()
    assert owner is not None and owner["id"] == "u-local"


def test_legacy_non_admin_local_row_is_not_elevated(share: Path) -> None:
    """An old ordinary account called ``local`` must not become the owner."""
    _legacy_db(share, [("u-admin", "admin", "admin"), ("u-evil", "local", "user")])
    init_db()
    assert _provenance(share, "local") == PROVENANCE_LEGACY
    assert ensure_local_owner() is None
    conn = sqlite3.connect(share / "users.db")
    try:
        role = conn.execute("SELECT role FROM users WHERE username = 'local'").fetchone()[0]
    finally:
        conn.close()
    assert role == "user"


def test_created_user_rows_carry_created_provenance(share: Path) -> None:
    init_db()
    with db_session() as db:
        user = create_user(db, "alice", "secret12")
    assert user["provenance"] == PROVENANCE_CREATED
    assert isinstance(user, dict) and "provenance" in user
