"""Regression tests for W05 OCR fixes: M062, M064, SEC4-OAUTH-DEVICEID, low memory summary."""

from __future__ import annotations

import hashlib
import os
import sqlite3
import stat
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from kosong.message import Message

from kimo_cli.auth import oauth
from kimo_cli.web.api import auth_user
from kimo_cli.web.api import memory as memory_api
from kimo_cli.web.db import crud
from kimo_cli.web.db.database import init_db
from kimo_cli.wire.types import TextPart

# ---------------------------------------------------------------------------
# M062: login timing equalization matches real KDF backend and >72B pre-check
# ---------------------------------------------------------------------------


class _SimulatedBcryptContext:
    """Stand-in for passlib's CryptContext when passlib is not installed.

    Performs real CPU-bound hashing work per verify so timing measurements
    exercise an actual KDF, and records calls to prove KDF invocation counts.
    """

    def __init__(self, rounds: int = 30_000) -> None:
        self.rounds = rounds
        self.verify_calls: list[tuple[str, str]] = []

    def verify(self, plain: str, hashed: str) -> bool:
        self.verify_calls.append((plain, hashed))
        salt = hashlib.sha256(hashed.encode("ascii")).digest()[:16]
        hashlib.pbkdf2_hmac("sha256", plain.encode("utf-8"), salt, self.rounds)
        return False


def _median(values: list[float]) -> float:
    ordered = sorted(values)
    return ordered[len(ordered) // 2]


def _time_login(client: TestClient, username: str, password: str, samples: int = 7) -> float:
    client.post("/api/auth/login", json={"username": username, "password": password})
    durations = []
    for _ in range(samples):
        start = time.perf_counter()
        resp = client.post("/api/auth/login", json={"username": username, "password": password})
        durations.append(time.perf_counter() - start)
        assert resp.status_code == 401
    return _median(durations)


def test_dummy_hash_scheme_tracks_password_context_backend(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_ctx = _SimulatedBcryptContext()
    monkeypatch.setattr(crud, "_pwd_context", fake_ctx)
    assert auth_user._dummy_password_hash().startswith("$2")
    assert len(auth_user._dummy_password_hash()) == 60

    monkeypatch.setattr(crud, "_pwd_context", None)
    assert auth_user._dummy_password_hash().startswith("pbkdf2_sha256$600000$")


def test_login_calls_same_verify_function_with_matching_hash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("KIMO_SHARE_DIR", str(tmp_path))
    monkeypatch.setenv("KIMO_INITIAL_ADMIN_PASSWORD", "admin-real-password")
    monkeypatch.delenv("KIMO_WEB_SESSION_TOKEN", raising=False)
    init_db()

    real_verify = crud.verify_password
    calls: list[tuple[str, str]] = []

    def spy(plain: str, hashed: str) -> bool:
        calls.append((plain, hashed))
        return real_verify(plain, hashed)

    monkeypatch.setattr(auth_user, "verify_password", spy)
    fake_ctx = _SimulatedBcryptContext()
    monkeypatch.setattr(crud, "_pwd_context", fake_ctx)  # simulate passlib active
    dummy = auth_user._dummy_password_hash()
    assert dummy.startswith("$2")

    admin_hash = _read_admin_hash(tmp_path / "users.db")
    app = FastAPI()
    app.include_router(auth_user.router)
    with TestClient(app) as client:
        r_unknown = client.post("/api/auth/login", json={"username": "nobody", "password": "x"})
        r_known = client.post("/api/auth/login", json={"username": "admin", "password": "wrong"})
        assert r_unknown.status_code == r_known.status_code == 401

    assert calls == [("x", dummy), ("wrong", admin_hash)]


def test_bcrypt_backend_overlong_and_normal_password_timing_parity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("KIMO_SHARE_DIR", str(tmp_path))
    monkeypatch.delenv("KIMO_INITIAL_ADMIN_PASSWORD", raising=False)
    monkeypatch.delenv("KIMO_WEB_SESSION_TOKEN", raising=False)
    init_db()

    fake_ctx = _SimulatedBcryptContext(rounds=30_000)
    monkeypatch.setattr(crud, "_pwd_context", fake_ctx)

    conn = sqlite3.connect(tmp_path / "users.db")
    with conn:
        conn.execute(
            "UPDATE users SET password_hash = ? WHERE username = 'admin'",
            (auth_user._dummy_password_hash(),),
        )
    conn.close()

    app = FastAPI()
    app.include_router(auth_user.router)
    with TestClient(app) as client:
        # Short (<=72B) passwords: both paths run one real KDF of equal cost.
        before = len(fake_ctx.verify_calls)
        known_short = _time_login(client, "admin", "wrong-password")
        unknown_short = _time_login(client, "ghost-user", "wrong-password")
        assert len(fake_ctx.verify_calls) - before == 2 * (1 + 7)
        ratio_short = known_short / unknown_short
        assert 0.5 <= ratio_short <= 2.0, (known_short, unknown_short)

        # >72B passwords: both paths take the same early return with no KDF.
        before = len(fake_ctx.verify_calls)
        long_pw = "a" * 73
        known_long = _time_login(client, "admin", long_pw, samples=9)
        unknown_long = _time_login(client, "ghost-user", long_pw, samples=9)
        assert len(fake_ctx.verify_calls) == before  # neither path ran a KDF
        assert max(known_long, unknown_long) < 0.05
        assert 0.2 <= known_long / unknown_long <= 5.0


def test_pbkdf2_backend_timing_parity(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KIMO_SHARE_DIR", str(tmp_path))
    monkeypatch.setenv("KIMO_INITIAL_ADMIN_PASSWORD", "admin-real-password")
    monkeypatch.delenv("KIMO_WEB_SESSION_TOKEN", raising=False)
    init_db()
    monkeypatch.setattr(crud, "_pwd_context", None)
    assert auth_user._dummy_password_hash().startswith("pbkdf2_sha256$")

    app = FastAPI()
    app.include_router(auth_user.router)
    with TestClient(app) as client:
        known = _time_login(client, "admin", "wrong-password", samples=5)
        unknown = _time_login(client, "ghost-user", "wrong-password", samples=5)
        assert 0.5 <= known / unknown <= 2.0, (known, unknown)


# ---------------------------------------------------------------------------
# M064: rebuilding admin on empty users table overwrites leftover credential file
# ---------------------------------------------------------------------------


def _read_admin_hash(db_path: Path) -> str:
    conn = sqlite3.connect(db_path)
    try:
        row = conn.execute("SELECT password_hash FROM users WHERE username = 'admin'").fetchone()
        assert row is not None
        return row[0]
    finally:
        conn.close()


def test_init_db_recovers_when_credential_file_leftover(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("KIMO_SHARE_DIR", str(tmp_path))
    monkeypatch.delenv("KIMO_INITIAL_ADMIN_PASSWORD", raising=False)

    credential_path = tmp_path / "initial-admin-password.txt"
    credential_path.write_text("stale-password-from-deleted-db\n", encoding="utf-8")
    credential_path.chmod(0o644)

    init_db()

    password = credential_path.read_text(encoding="utf-8").strip()
    assert password != "stale-password-from-deleted-db"
    assert crud.verify_password(password, _read_admin_hash(tmp_path / "users.db"))
    if os.name != "nt":
        assert stat.S_IMODE(credential_path.stat().st_mode) == 0o600


def test_tutorial_recovery_flow_delete_users_db_and_reinit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("KIMO_SHARE_DIR", str(tmp_path))
    monkeypatch.delenv("KIMO_INITIAL_ADMIN_PASSWORD", raising=False)

    init_db()
    credential_path = tmp_path / "initial-admin-password.txt"
    first_password = credential_path.read_text(encoding="utf-8").strip()
    assert crud.verify_password(first_password, _read_admin_hash(tmp_path / "users.db"))

    # TUTORIAL recovery: delete users.db and restart -> fresh random admin password.
    (tmp_path / "users.db").unlink()
    init_db()

    second_password = credential_path.read_text(encoding="utf-8").strip()
    assert second_password != first_password
    assert crud.verify_password(second_password, _read_admin_hash(tmp_path / "users.db"))
    assert not crud.verify_password(first_password, _read_admin_hash(tmp_path / "users.db"))

    # Non-empty users table must not clobber the credential file afterwards.
    before = credential_path.read_text(encoding="utf-8")
    init_db()
    assert credential_path.read_text(encoding="utf-8") == before


# ---------------------------------------------------------------------------
# SEC4-OAUTH-DEVICEID: atomic exclusive device_id creation + race-safe reads
# ---------------------------------------------------------------------------


@pytest.fixture
def share_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("KIMO_SHARE_DIR", str(tmp_path))
    monkeypatch.setattr("kimo_cli.telemetry.track", lambda *a, **k: None)
    return tmp_path


def test_device_id_first_create_and_reuse(share_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tracks: list[str] = []
    monkeypatch.setattr("kimo_cli.telemetry.track", lambda name, *a, **k: tracks.append(name))

    value = oauth.get_device_id()
    path = share_dir / "device_id"
    assert len(value) == 32
    assert path.read_text(encoding="utf-8").strip() == value
    assert tracks == ["first_launch"]
    assert oauth.get_device_id() == value
    assert tracks == ["first_launch"]


def test_device_id_existing_value_stripped(share_dir: Path) -> None:
    (share_dir / "device_id").write_text("  existing-id-123  \n", encoding="utf-8")
    assert oauth.get_device_id() == "existing-id-123"


def test_device_id_concurrent_threads_all_agree_with_disk(share_dir: Path) -> None:
    n_threads = 16
    barrier = threading.Barrier(n_threads)
    results: list[str] = []
    lock = threading.Lock()

    def worker() -> None:
        barrier.wait()
        value = oauth.get_device_id()
        with lock:
            results.append(value)

    threads = [threading.Thread(target=worker) for _ in range(n_threads)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5)

    assert len(results) == n_threads
    on_disk = (share_dir / "device_id").read_text(encoding="utf-8").strip()
    assert set(results) == {on_disk}


def test_device_id_waits_for_inflight_writer_instead_of_overwriting(
    share_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = share_dir / "device_id"
    # Simulate another process that won open("x") but has not written yet.
    path.write_text("", encoding="utf-8")
    tracks: list[str] = []
    monkeypatch.setattr("kimo_cli.telemetry.track", lambda name, *a, **k: tracks.append(name))

    def delayed_writer() -> None:
        time.sleep(0.015)
        with path.open("r+", encoding="utf-8") as handle:
            handle.write("peer-device-id-abc")

    writer = threading.Thread(target=delayed_writer)
    writer.start()
    try:
        value = oauth.get_device_id()
    finally:
        writer.join(timeout=2)

    assert value == "peer-device-id-abc"
    assert path.read_text(encoding="utf-8") == "peer-device-id-abc"
    assert tracks == []


def test_device_id_stale_empty_file_replaced_consistently(share_dir: Path) -> None:
    path = share_dir / "device_id"
    path.write_text("   \n", encoding="utf-8")

    start = time.perf_counter()
    value = oauth.get_device_id()
    elapsed = time.perf_counter() - start

    assert value
    assert path.read_text(encoding="utf-8").strip() == value
    assert elapsed < 0.5  # bounded retry budget, not an unbounded spin


# ---------------------------------------------------------------------------
# LOW memory summary: no-op compaction must fall back to raw_tail_summary
# ---------------------------------------------------------------------------


def _patch_llm_pipeline(monkeypatch: pytest.MonkeyPatch, max_context_size: int = 100_000) -> None:
    fake_config = SimpleNamespace(
        default_model="model-a",
        models={"model-a": SimpleNamespace(provider="prov-a")},
        providers={"prov-a": object()},
    )
    monkeypatch.setattr("kimo_cli.config.load_config", lambda: fake_config)

    class _OAuth:
        def __init__(self, _config: Any) -> None:
            pass

        async def ensure_fresh(self) -> None:
            return None

    monkeypatch.setattr("kimo_cli.auth.oauth.OAuthManager", _OAuth)
    monkeypatch.setattr(
        "kimo_cli.llm.create_llm",
        lambda *a, **k: SimpleNamespace(max_context_size=max_context_size, chat_provider=object()),
    )


def _msg(role: str, text: str) -> Message:
    return Message(role=role, content=[TextPart(text=text)])


@pytest.mark.asyncio
async def test_noop_compaction_falls_back_to_raw_tail_summary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_llm_pipeline(monkeypatch)
    monkeypatch.setattr(memory_api, "get_user_memory_dir", lambda _o: tmp_path)
    published: list[dict[str, Any]] = []
    monkeypatch.setattr(memory_api._BUS, "publish", lambda _o, event: published.append(event))

    history = [
        _msg("user", "first user request detail alpha"),
        _msg("assistant", "assistant answer detail beta"),
    ]

    # Sanity-check the real SimpleCompaction contract: 2 messages is a no-op
    # whose CompactionResult.messages[0] is the first original message.
    from kimo_cli.soul.compaction import SimpleCompaction

    raw = await SimpleCompaction().compact(history, SimpleNamespace(max_context_size=100_000))
    assert raw.usage is None
    assert list(raw.messages) == history
    assert memory_api._summary_from_compaction_result(raw) == ""

    sid = uuid4()
    await memory_api._run_archive_in_background(sid, "owner-1", history, None)

    assert published and published[0]["type"] == "archive.completed", published
    stored_summary = published[0]["summary"]["summary"]
    assert "first user request detail alpha" in stored_summary
    assert "assistant answer detail beta" in stored_summary


@pytest.mark.asyncio
async def test_real_compaction_still_extracts_llm_summary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_llm_pipeline(monkeypatch)

    async def fake_step(**kwargs: Any) -> Any:
        return SimpleNamespace(
            usage=None,
            message=Message(role="assistant", content=[TextPart(text="LLM GENERATED SUMMARY")]),
            trace_id="trace-1",
        )

    monkeypatch.setattr("kimo_cli.soul.compaction.kosong.step", fake_step)

    history = [
        _msg("user", "u1"),
        _msg("assistant", "a1"),
        _msg("user", "u2"),
        _msg("assistant", "a2"),
        _msg("user", "u3"),
        _msg("assistant", "a3"),
    ]
    summary = await memory_api._summarize_via_llm(history)
    assert "LLM GENERATED SUMMARY" in summary
