"""Regression tests for the fourth-batch admin/memory findings.

Covers: admin user CRUD and managed-skill actions running off the event
loop, empty username/password rejection, unknown skill actions not touching
state before their 404, the evolution evidence scan offload, the per
owner/session archive in-flight guard, exact-repeat archive completions
reporting the stored record, and the archive request loading session context
off the event loop.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from kimo_cli.evolution import library
from kimo_cli.memory import SessionSummary, append_summary
from kimo_cli.skill.manager import SkillManager
from kimo_cli.web.api import admin, admin_evolution, memory
from kimo_cli.web.db import crud
from kimo_cli.web.db.database import init_db
from kimo_cli.web.user_auth import (
    get_current_user,
    require_admin,
    require_current_user,
)


def _make_builtin_skill(root: Path, name: str = "factory") -> None:
    directory = root / name
    directory.mkdir(parents=True)
    (directory / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: {name}\n---\n", encoding="utf-8"
    )


def _app_with(router: Any, overrides: dict[Any, Any]) -> FastAPI:
    app = FastAPI()
    app.include_router(router)
    for dependency, replacement in overrides.items():
        app.dependency_overrides[dependency] = replacement
    return app


# ---------------------------------------------------------------------------
# admin: user CRUD validation and offload
# ---------------------------------------------------------------------------


@pytest.fixture
def admin_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("KIMO_SHARE_DIR", str(tmp_path / "share"))
    init_db()
    loop_tid: dict[str, int] = {}

    async def fake_admin() -> dict[str, Any]:
        loop_tid["tid"] = threading.get_ident()
        return {"id": "admin-id", "username": "admin", "role": "admin"}

    app = _app_with(admin.router, {require_admin: fake_admin})
    with TestClient(app) as client:
        yield client, loop_tid


def test_create_user_rejects_empty_username_and_password(admin_client) -> None:
    client, _ = admin_client
    for body in (
        {"username": "", "password": "secret12"},
        {"username": "   ", "password": "secret12"},
        {"username": "bob", "password": ""},
    ):
        response = client.post("/api/admin/users", json=body)
        assert response.status_code == 400, body
    # ...while a well-formed request still works.
    created = client.post("/api/admin/users", json={"username": "bob", "password": "secret12"})
    assert created.status_code == 201


def test_password_reset_rejects_empty_password(admin_client) -> None:
    client, _ = admin_client
    created = client.post("/api/admin/users", json={"username": "carol", "password": "secret12"})
    user_id = created.json()["id"]

    rejected = client.patch(f"/api/admin/users/{user_id}", json={"password": ""})
    assert rejected.status_code == 400

    accepted = client.patch(f"/api/admin/users/{user_id}", json={"password": "secret22"})
    assert accepted.status_code == 200


def test_create_user_runs_sqlite_and_kdf_off_the_event_loop(
    admin_client, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, loop_tid = admin_client
    worker_tid: dict[str, int] = {}
    real_create = crud.create_user

    def recording_create(*args: Any, **kwargs: Any) -> Any:
        worker_tid["tid"] = threading.get_ident()
        return real_create(*args, **kwargs)

    monkeypatch.setattr(admin, "create_user", recording_create)

    response = client.post("/api/admin/users", json={"username": "dave", "password": "secret12"})
    assert response.status_code == 201
    assert worker_tid["tid"] != loop_tid["tid"]


# ---------------------------------------------------------------------------
# admin: managed skills
# ---------------------------------------------------------------------------


@pytest.fixture
def skill_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    builtin = tmp_path / "builtin"
    writable = tmp_path / "skill"
    _make_builtin_skill(builtin)
    monkeypatch.setattr(admin, "_skill_manager", lambda: SkillManager(builtin, writable))
    loop_tid: dict[str, int] = {}

    async def fake_admin() -> dict[str, Any]:
        loop_tid["tid"] = threading.get_ident()
        return {"id": "admin-id", "role": "admin"}

    app = _app_with(admin.router, {require_admin: fake_admin})
    with TestClient(app) as client:
        yield client, SkillManager(builtin, writable), loop_tid


def test_unknown_skill_action_404s_before_touching_state(skill_client) -> None:
    client, manager, _ = skill_client

    for action in ("enable", "disable", "restore"):
        response = client.post(f"/api/admin/skills/ghost/{action}")
        assert response.status_code == 404, action

    state = manager._load_state()
    for key in ("enabled", "disabled", "deleted"):
        assert "ghost" not in state.get(key, []), key

    # A real skill is still switchable.
    enabled = client.post("/api/admin/skills/factory/enable")
    assert enabled.status_code == 200
    assert "factory" in manager._load_state().get("enabled", [])


def test_skill_action_runs_off_the_event_loop(
    skill_client, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, _, loop_tid = skill_client
    worker_tid: dict[str, int] = {}
    real_enable = SkillManager.enable

    def recording_enable(self: SkillManager, name: str) -> None:
        worker_tid["tid"] = threading.get_ident()
        return real_enable(self, name)

    monkeypatch.setattr(SkillManager, "enable", recording_enable)

    response = client.post("/api/admin/skills/factory/enable")
    assert response.status_code == 200
    assert worker_tid["tid"] != loop_tid["tid"]


# ---------------------------------------------------------------------------
# admin_evolution: evidence scan offload
# ---------------------------------------------------------------------------


def test_evidence_and_proposals_run_off_the_event_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loop_tid: dict[str, int] = {}
    worker_tids: dict[str, int] = {}

    def recording_records() -> list[Any]:
        worker_tids["records"] = threading.get_ident()
        return []

    def recording_groups(records: list[Any], pattern: str | None = None) -> list[Any]:
        worker_tids["groups"] = threading.get_ident()
        return []

    def recording_proposals() -> list[Any]:
        worker_tids["proposals"] = threading.get_ident()
        return []

    monkeypatch.setattr(library, "iter_all_session_records", recording_records)
    monkeypatch.setattr(library, "task_groups", recording_groups)
    monkeypatch.setattr(library, "list_proposals", recording_proposals)
    monkeypatch.setattr(library, "disabled_ids", lambda: [])

    async def fake_admin() -> dict[str, Any]:
        loop_tid["tid"] = threading.get_ident()
        return {"id": "admin-id", "role": "admin"}

    app = _app_with(admin_evolution.router, {require_admin: fake_admin})
    with TestClient(app) as client:
        assert client.get("/api/admin/evolution/evidence").status_code == 200
        assert client.get("/api/admin/evolution/proposals").status_code == 200

    for key in ("records", "groups", "proposals"):
        assert worker_tids[key] != loop_tid["tid"], key


# ---------------------------------------------------------------------------
# memory: archive in-flight guard, exact-repeat completion, context offload
# ---------------------------------------------------------------------------


def _fake_session(tmp_path: Path) -> Any:
    return SimpleNamespace(
        # Owned by the fixture's logged-in user: archive now uses the same
        # access policy as /api/sessions, where ownerless sessions are denied.
        owner_id="u1",
        kimo_cli_session=SimpleNamespace(
            context_file=tmp_path / "context.jsonl",
            work_dir=tmp_path,
        ),
    )


@pytest.fixture
def memory_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    loop_tid: dict[str, int] = {}
    monkeypatch.setattr(memory, "load_session_by_id", lambda _id: _fake_session(tmp_path))
    monkeypatch.setattr(memory, "_load_context_messages", lambda _p: [None, None])
    monkeypatch.setattr(memory, "get_user_memory_dir", lambda _owner: tmp_path)

    async def fake_user() -> dict[str, Any]:
        loop_tid["tid"] = threading.get_ident()
        return {"id": "u1", "role": "user"}

    app = _app_with(memory.router, {require_current_user: fake_user})
    with TestClient(app) as client:
        yield client, loop_tid


def test_archive_rejects_a_second_in_flight_archive(
    memory_client, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, _ = memory_client
    gate = threading.Event()

    async def fake_archive(*args: Any, **kwargs: Any) -> None:
        await asyncio.to_thread(gate.wait, 5)

    monkeypatch.setattr(memory, "_run_archive_in_background", fake_archive)
    session_id = uuid4()

    first = client.post(f"/api/memory/sessions/{session_id}/archive")
    assert first.status_code == 202

    second = client.post(f"/api/memory/sessions/{session_id}/archive")
    assert second.status_code == 409

    # Once the earlier archive finishes, the session can be archived again.
    gate.set()
    for _ in range(50):
        if client.post(f"/api/memory/sessions/{session_id}/archive").status_code == 202:
            break
        time.sleep(0.05)
    else:  # pragma: no cover - the guard must release
        pytest.fail("in-flight guard did not release after the archive finished")


def test_archive_loads_session_and_context_off_the_event_loop(
    memory_client, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    client, loop_tid = memory_client
    worker_tids: dict[str, int] = {}

    def recording_load_session(_id: Any) -> Any:
        worker_tids["session"] = threading.get_ident()
        return _fake_session(tmp_path)

    def recording_loader(_path: Any) -> list[Any]:
        worker_tids["loader"] = threading.get_ident()
        return [None, None]

    async def fake_archive(*args: Any, **kwargs: Any) -> None:
        return None

    monkeypatch.setattr(memory, "load_session_by_id", recording_load_session)
    monkeypatch.setattr(memory, "_load_context_messages", recording_loader)
    monkeypatch.setattr(memory, "_run_archive_in_background", fake_archive)

    response = client.post(f"/api/memory/sessions/{uuid4()}/archive")
    assert response.status_code == 202
    assert worker_tids["session"] != loop_tid["tid"]
    assert worker_tids["loader"] != loop_tid["tid"]


def test_exact_repeat_completion_reports_the_stored_summary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(memory, "get_user_memory_dir", lambda _owner: tmp_path)

    session_id = uuid4()
    existing = SessionSummary(
        session_id=str(session_id),
        trigger="manual",
        summary="The user prefers tea.",
    )
    recent_path = tmp_path / "recent.jsonl"
    append_summary(recent_path, existing)

    async def fake_llm(_history: Any) -> str:
        return "The user prefers tea."

    monkeypatch.setattr(memory, "_summarize_via_llm", fake_llm)
    published: list[dict[str, Any]] = []
    monkeypatch.setattr(memory._BUS, "publish", lambda _o, event: published.append(event))

    asyncio.run(memory._run_archive_in_background(session_id, "u1", [], None))

    assert len(published) == 1
    event = published[0]
    assert event["type"] == "archive.completed"
    assert event["deduplicated"] is True
    # The reported row is the record on disk — not the dropped new object,
    # which had a fresh id and was never written.
    assert event["summary"]["id"] == existing.id
    stored_ids = [s.id for s in memory.read_recent_summaries(recent_path)]
    assert event["summary"]["id"] in stored_ids
    assert json.loads(recent_path.read_text())  # one record, valid JSONL


def test_persistent_list_reads_off_the_event_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    loop_tid: dict[str, int] = {}
    worker_tid: dict[str, int] = {}
    monkeypatch.setattr(memory, "get_persistent_memory_file", lambda _o: tmp_path / "p.jsonl")

    def recording_read(_path: Any) -> list[Any]:
        worker_tid["tid"] = threading.get_ident()
        return []

    monkeypatch.setattr(memory, "read_entries", recording_read)

    async def fake_user() -> dict[str, Any]:
        loop_tid["tid"] = threading.get_ident()
        return {"id": "u1", "role": "user"}

    app = _app_with(memory.router, {get_current_user: fake_user})
    with TestClient(app) as client:
        assert client.get("/api/memory/persistent").status_code == 200
    assert worker_tid["tid"] != loop_tid["tid"]
