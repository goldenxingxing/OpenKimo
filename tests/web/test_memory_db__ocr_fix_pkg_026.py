"""OCR fix regressions for web memory API and users.db bootstrap (pkg_026)."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException
from kosong.message import Message

from kimo_cli.memory import SessionSummary, append_summary
from kimo_cli.web.api import memory as memory_api
from kimo_cli.web.db import crud
from kimo_cli.web.db import database as database_module
from kimo_cli.web.db.database import ensure_local_owner, init_db
from kimo_cli.wire.types import TextPart


def _msg(role: str, text: str) -> Message:
    return Message(role=role, content=[TextPart(text=text)])


# ---------------------------------------------------------------------------
# C1226 — the stored record reported for a deduplicated archive
# ---------------------------------------------------------------------------


def _recent_file(tmp_path: Path) -> Path:
    path = tmp_path / "recent.jsonl"
    append_summary(path, SessionSummary(session_id="sess-A", trigger="manual", summary="alpha"))
    append_summary(path, SessionSummary(session_id="sess-B", trigger="manual", summary="beta"))
    return path


def test_stored_summary_prefers_exact_text_over_own_history(tmp_path: Path) -> None:
    path = _recent_file(tmp_path)
    stored = memory_api._stored_summary_for(path, "sess-A", "beta")
    assert stored is not None
    assert stored.session_id == "sess-B"


def test_stored_summary_prefers_own_record_with_same_text(tmp_path: Path) -> None:
    path = _recent_file(tmp_path)
    append_summary(path, SessionSummary(session_id="sess-A", trigger="manual", summary="alpha two"))
    stored = memory_api._stored_summary_for(path, "sess-A", "alpha two")
    assert stored is not None
    assert stored.session_id == "sess-A"
    assert stored.summary == "alpha two"


def test_stored_summary_falls_back_to_own_latest_without_exact_match(tmp_path: Path) -> None:
    path = _recent_file(tmp_path)
    stored = memory_api._stored_summary_for(path, "sess-A", "no such text")
    assert stored is not None
    assert stored.session_id == "sess-A"
    assert stored.summary == "alpha"


# ---------------------------------------------------------------------------
# C1227 — a non-string role in context.jsonl
# ---------------------------------------------------------------------------


def test_non_string_role_is_skipped(tmp_path: Path) -> None:
    path = tmp_path / "context.jsonl"
    valid_user = _msg("user", "hello").model_dump(mode="json")
    valid_assistant = _msg("assistant", "hi").model_dump(mode="json")
    bad_role = {"role": ["not", "a", "string"], "content": []}
    path.write_text(
        "\n".join(json.dumps(line) for line in (valid_user, bad_role, valid_assistant)),
        encoding="utf-8",
    )

    messages = memory_api._load_context_messages(path)

    assert [message.role for message in messages] == ["user", "assistant"]


# ---------------------------------------------------------------------------
# C1228 — OAuthManager construction failure
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_oauth_construction_failure_returns_empty_summary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_config = SimpleNamespace(
        default_model="model-a",
        models={"model-a": SimpleNamespace(provider="prov-a")},
        providers={"prov-a": object()},
    )
    monkeypatch.setattr("kimo_cli.config.load_config", lambda: fake_config)

    class _BrokenOAuth:
        def __init__(self, _config: Any) -> None:
            raise OSError("cannot read token store")

    monkeypatch.setattr("kimo_cli.auth.oauth.OAuthManager", _BrokenOAuth)

    assert await memory_api._summarize_via_llm([_msg("user", "hello")]) == ""


# ---------------------------------------------------------------------------
# C2091 — archive access uses the shared session access policy
# ---------------------------------------------------------------------------


def _session(owner_id: str | None, work_dir: str | None = None) -> Any:
    return SimpleNamespace(owner_id=owner_id, work_dir=work_dir)


def test_ownerless_session_is_closed_to_logged_in_user() -> None:
    user = {"id": "u1", "role": "user"}
    session = _session(None)
    with pytest.raises(HTTPException) as excinfo:
        memory_api._check_session_owner(SimpleNamespace(), user, session)  # type: ignore[arg-type]
    assert excinfo.value.status_code == 404


def test_ownerless_session_allowed_for_anonymous_caller() -> None:
    memory_api._check_session_owner(SimpleNamespace(), None, _session(None))  # type: ignore[arg-type]


def test_other_users_session_is_refused() -> None:
    user = {"id": "u1", "role": "user"}
    with pytest.raises(HTTPException) as excinfo:
        memory_api._check_session_owner(SimpleNamespace(), user, _session("u2"))  # type: ignore[arg-type]
    assert excinfo.value.status_code == 404


def test_own_session_and_admin_are_allowed() -> None:
    owner = {"id": "u1", "role": "user"}
    memory_api._check_session_owner(SimpleNamespace(), owner, _session("u1"))  # type: ignore[arg-type]
    admin = {"id": "u9", "role": "admin"}
    memory_api._check_session_owner(SimpleNamespace(), admin, _session("u2"))  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# users.db bootstrap (C1250, C1251, C1252)
# ---------------------------------------------------------------------------


def _row_count(db_path: Path) -> int:
    conn = sqlite3.connect(db_path)
    try:
        return int(conn.execute("SELECT COUNT(*) FROM users").fetchone()[0])
    finally:
        conn.close()


def test_failed_insert_leaves_no_credential_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("KIMO_SHARE_DIR", str(tmp_path))
    monkeypatch.delenv("KIMO_INITIAL_ADMIN_PASSWORD", raising=False)

    def broken_hash(_password: str) -> str:
        raise RuntimeError("hash failed")

    monkeypatch.setattr(database_module, "_hash_password", broken_hash)

    with pytest.raises(RuntimeError, match="hash failed"):
        init_db()

    assert not (tmp_path / "initial-admin-password.txt").exists()
    assert list(tmp_path.glob(".initial-admin-password.txt.*.tmp")) == []
    assert _row_count(tmp_path / "users.db") == 0


def test_env_password_removes_stale_credential_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("KIMO_SHARE_DIR", str(tmp_path))
    monkeypatch.setenv("KIMO_INITIAL_ADMIN_PASSWORD", "chosen-admin-password")
    credential_path = tmp_path / "initial-admin-password.txt"
    credential_path.write_text("stale-password\n", encoding="utf-8")

    init_db()

    assert not credential_path.exists()
    conn = sqlite3.connect(tmp_path / "users.db")
    try:
        row = conn.execute("SELECT password_hash FROM users WHERE username = 'admin'").fetchone()
    finally:
        conn.close()
    assert row is not None
    assert crud.verify_password("chosen-admin-password", row[0])


def test_init_db_waits_for_concurrent_admin_insert(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("KIMO_SHARE_DIR", str(tmp_path))
    monkeypatch.setenv("KIMO_INITIAL_ADMIN_PASSWORD", "pw-for-test")
    init_db()
    db_path = tmp_path / "users.db"
    conn = sqlite3.connect(db_path)
    conn.execute("DELETE FROM users")
    conn.commit()
    conn.close()

    holder = sqlite3.connect(db_path, isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    holder.execute(
        "INSERT INTO users (id, username, password_hash, role, is_active, created_at) "
        "VALUES ('peer-id', 'admin', 'x', 'admin', 1, 0.0)"
    )
    errors: list[BaseException] = []

    def bootstrap() -> None:
        try:
            init_db()
        except BaseException as exc:  # noqa: BLE001 - recorded for the assertion
            errors.append(exc)

    thread = threading.Thread(target=bootstrap)
    thread.start()
    time.sleep(0.2)
    holder.execute("COMMIT")
    holder.close()
    thread.join(timeout=5)

    assert errors == []
    assert _row_count(db_path) == 1


def test_ensure_local_owner_waits_for_concurrent_insert(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("KIMO_SHARE_DIR", str(tmp_path))
    monkeypatch.setenv("KIMO_INITIAL_ADMIN_PASSWORD", "pw-for-test")
    init_db()
    db_path = tmp_path / "users.db"

    holder = sqlite3.connect(db_path, isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    holder.execute(
        "INSERT INTO users (id, username, password_hash, role, is_active, created_at, provenance) "
        "VALUES ('peer-local', 'local', 'x', 'admin', 1, 0.0, 'local_owner')"
    )
    results: list[Any] = []
    errors: list[BaseException] = []

    def provision() -> None:
        try:
            results.append(ensure_local_owner())
        except BaseException as exc:  # noqa: BLE001 - recorded for the assertion
            errors.append(exc)

    thread = threading.Thread(target=provision)
    thread.start()
    time.sleep(0.2)
    holder.execute("COMMIT")
    holder.close()
    thread.join(timeout=5)

    assert errors == []
    assert results and results[0] is not None
    assert results[0]["id"] == "peer-local"
    # The bootstrapped admin plus the peer's local owner, and no second local row.
    conn = sqlite3.connect(db_path)
    try:
        locals_count = conn.execute(
            "SELECT COUNT(*) FROM users WHERE username = 'local'"
        ).fetchone()[0]
    finally:
        conn.close()
    assert locals_count == 1
