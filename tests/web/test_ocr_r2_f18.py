"""Regression tests for F18 fixes (admin skills/evolution/wiki offloading, memory fallback)."""

from __future__ import annotations

import io
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from kimo_cli.web.api import admin, admin_evolution, admin_wiki, memory
from kimo_cli.web.user_auth import require_admin
from kimo_cli.wiki.manager import WikiRevisionMismatch
from kimo_cli.wiki.models import UnsafeWikiPage, UnsafeWikiPath

# ---------------------------------------------------------------------------
# R212: SkillManager() must be constructed inside the worker thread
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_skill_manager_constructed_off_event_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    loop_thread = threading.get_ident()
    ctor_threads: list[int] = []
    calls: list[str] = []

    class _FakeManager:
        def write_skill_md(self, name: str, content: str) -> dict[str, Any]:
            calls.append("write")
            return {"name": name, "content": content}

        def install_skill_md(self, content: str, replace: bool = False) -> dict[str, Any]:
            calls.append("install_md")
            return {"name": "md"}

        def install_archive(self, data: bytes, replace: bool = False) -> dict[str, Any]:
            calls.append("install_archive")
            return {"name": "zip"}

        def install_dependencies(self, name: str) -> dict[str, Any]:
            calls.append("deps")
            return {"name": name}

        def delete(self, name: str) -> None:
            calls.append("delete")

    def _factory() -> _FakeManager:
        ctor_threads.append(threading.get_ident())
        return _FakeManager()

    monkeypatch.setattr(admin, "_skill_manager", _factory)

    await admin.update_managed_skill("demo", admin.SkillContentUpdate(content="hi"))
    await admin.upload_managed_skill(file=_make_upload("demo.md"), admin={"id": "a"})
    await admin.upload_managed_skill(file=_make_upload("demo.zip"), admin={"id": "a"})
    await admin.install_managed_skill_dependencies("demo", admin={"id": "a"})
    await admin.delete_managed_skill("demo", admin={"id": "a"})

    assert sorted(calls) == sorted(["write", "install_md", "install_archive", "deps", "delete"])
    assert len(ctor_threads) == 5
    assert all(t != loop_thread for t in ctor_threads)


def _make_upload(filename: str) -> Any:
    from fastapi import UploadFile

    return UploadFile(file=io.BytesIO(b"payload"), filename=filename)


# ---------------------------------------------------------------------------
# R214 / R215: propose/verify background jobs offload audit + evidence reads
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_propose_log_action_offloaded_to_thread(monkeypatch: pytest.MonkeyPatch) -> None:
    loop_thread = threading.get_ident()
    log_threads: list[int] = []

    async def _gate_config() -> Any:
        return object()

    async def _fake_propose(config: Any, task_pattern: str | None = None) -> Any:
        return SimpleNamespace(entry=SimpleNamespace(id="prop-1"), rationale="why")

    def _fake_log_action(action: str, actor: str, payload: dict[str, Any]) -> None:
        log_threads.append(threading.get_ident())

    async def _inline_spawner(coro: Any) -> None:
        await coro

    monkeypatch.setattr(admin_evolution, "_gate_config", _gate_config)
    monkeypatch.setattr(admin_evolution.editor, "propose", _fake_propose)
    monkeypatch.setattr(admin_evolution.library, "log_action", _fake_log_action)
    monkeypatch.setattr(admin_evolution, "_job_spawner", _inline_spawner)
    monkeypatch.setattr(admin_evolution, "_job", None)

    await admin_evolution.run_propose(
        admin_evolution.ProposeRequest(task_pattern=None), admin={"id": "admin"}
    )

    assert admin_evolution._job["status"] == "succeeded", admin_evolution._job
    assert log_threads and all(t != loop_thread for t in log_threads)


@pytest.mark.asyncio
async def test_verify_evidence_read_and_log_action_offloaded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    loop_thread = threading.get_ident()
    (tmp_path / "p1").mkdir()
    evidence_file = tmp_path / "evidence.json"
    evidence_file.write_text(
        '{"overall_verdict_suggestion": "pass", "tasks": [1]}', encoding="utf-8"
    )
    read_threads: list[int] = []
    log_threads: list[int] = []

    orig_read_text = Path.read_text

    def _spy_read_text(self: Path, *args: Any, **kwargs: Any) -> str:
        if self == evidence_file:
            read_threads.append(threading.get_ident())
        return orig_read_text(self, *args, **kwargs)

    async def _gate_config() -> Any:
        return object()

    async def _fake_verify(config: Any, proposal_id: str, limit: int = 3) -> Path:
        return evidence_file

    def _fake_log_action(action: str, actor: str, payload: dict[str, Any]) -> None:
        log_threads.append(threading.get_ident())

    async def _inline_spawner(coro: Any) -> None:
        await coro

    monkeypatch.setattr(Path, "read_text", _spy_read_text)
    monkeypatch.setattr(admin_evolution, "_gate_config", _gate_config)
    monkeypatch.setattr(admin_evolution.verify, "verify", _fake_verify)
    monkeypatch.setattr(admin_evolution.library, "proposals_dir", lambda: tmp_path)
    monkeypatch.setattr(admin_evolution.library, "log_action", _fake_log_action)
    monkeypatch.setattr(admin_evolution, "_job_spawner", _inline_spawner)
    monkeypatch.setattr(admin_evolution, "_job", None)

    await admin_evolution.run_verify(
        "p1", admin_evolution.VerifyRequest(limit=1), admin={"id": "admin"}
    )

    assert admin_evolution._job["status"] == "succeeded", admin_evolution._job
    assert read_threads and all(t != loop_thread for t in read_threads)
    assert log_threads and all(t != loop_thread for t in log_threads)


# ---------------------------------------------------------------------------
# R216 / R217: Wiki 422 narrowing and search limit cap
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_wiki_call_only_maps_client_value_errors_to_422() -> None:
    import unittest.mock

    # _call resolves the manager before invoking fn, so this test must not
    # depend on a process-wide wiki root being configured (CI has no
    # OPENKIMO_WIKI_ROOT).
    with unittest.mock.patch.object(admin_wiki, "_wiki_manager", return_value=SimpleNamespace()):
        factories = [
            lambda: UnsafeWikiPath("bad path"),
            lambda: UnsafeWikiPage("bad page"),
            lambda: WikiRevisionMismatch("concepts/a.md", 1, 2),
        ]
        for make_exc in factories:

            def _raise_client(_m: Any, make_exc: Any = make_exc) -> Any:
                raise make_exc()

            with pytest.raises(HTTPException) as info:
                await admin_wiki._call(_raise_client)
            assert info.value.status_code == 422

        def _raise_plain(_m: Any) -> Any:
            raise ValueError("Wiki revision must be a non-negative integer")

        with pytest.raises(ValueError, match="non-negative integer"):
            await admin_wiki._call(_raise_plain)

        app = FastAPI()
        app.include_router(admin_wiki.router)
        app.dependency_overrides[require_admin] = lambda: {"id": "admin", "role": "admin"}
        bad_manager = SimpleNamespace(
            list_pages=lambda: (_ for _ in ()).throw(
                ValueError("Wiki revision must be a non-negative integer")
            )
        )
        with unittest.mock.patch.object(admin_wiki, "_wiki_manager", return_value=bad_manager):
            client = TestClient(app, raise_server_exceptions=False)
            assert client.get("/api/admin/wiki").status_code == 500


def test_wiki_search_limit_cap_matches_manager(monkeypatch: pytest.MonkeyPatch) -> None:
    app = FastAPI()
    app.include_router(admin_wiki.router)
    app.dependency_overrides[require_admin] = lambda: {"id": "admin", "role": "admin"}

    fake_manager = SimpleNamespace(search=lambda q, limit: [])
    monkeypatch.setattr(admin_wiki, "_wiki_manager", lambda: fake_manager)
    client = TestClient(app)
    assert client.get("/api/admin/wiki/search", params={"q": "x", "limit": 20}).status_code == 200
    assert client.get("/api/admin/wiki/search", params={"q": "x", "limit": 21}).status_code == 422
    assert client.get("/api/admin/wiki/search", params={"q": "x", "limit": 50}).status_code == 422


# ---------------------------------------------------------------------------
# R221: create_llm / load_config failures return "" and trigger raw fallback
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("fail_where", ["create_llm", "load_config"])
async def test_summarize_via_llm_failure_falls_back_to_raw_summary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fail_where: str
) -> None:
    from kosong.message import Message

    from kimo_cli.wire.types import TextPart

    fake_config = SimpleNamespace(
        default_model="model-a",
        models={"model-a": SimpleNamespace(provider="prov-a")},
        providers={"prov-a": object()},
    )

    def _load_config() -> Any:
        if fail_where == "load_config":
            raise RuntimeError("config unreadable")
        return fake_config

    def _create_llm(*args: Any, **kwargs: Any) -> Any:
        if fail_where == "create_llm":
            raise ValueError("missing api key after oauth refresh failure")
        return SimpleNamespace(max_context_size=100_000)

    class _OAuth:
        def __init__(self, _config: Any) -> None:
            pass

        async def ensure_fresh(self) -> None:
            raise RuntimeError("oauth refresh failed")

    monkeypatch.setattr("kimo_cli.config.load_config", _load_config)
    monkeypatch.setattr("kimo_cli.llm.create_llm", _create_llm)
    monkeypatch.setattr("kimo_cli.auth.oauth.OAuthManager", _OAuth)
    monkeypatch.setattr(memory, "get_user_memory_dir", lambda _o: tmp_path)
    published: list[dict[str, Any]] = []
    monkeypatch.setattr(memory._BUS, "publish", lambda _o, event: published.append(event))

    history = [
        Message(role="user", content=[TextPart(text="first user request detail alpha")]),
        Message(role="assistant", content=[TextPart(text="assistant answer detail beta")]),
    ]

    assert await memory._summarize_via_llm(history) == ""

    await memory._run_archive_in_background(uuid4(), "owner-1", history, None)
    assert published and published[0]["type"] == "archive.completed", published
    summary = published[0]["summary"]["summary"]
    assert "first user request detail alpha" in summary
