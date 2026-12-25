"""Regression tests for the seventh batch of reviewed backend findings.

Covers: container cleanup acting on the torn-down generation's captured
container name (stop_worker and the read loop) instead of re-reading shared
state after the lock-release window, the admin-evolution master switch running
its config load/save and audit append off the event loop, LLM_PROVIDERS
entries with non-string name/type/model being skipped instead of 500ing every
config read, the config reload applying the env snapshot inline (atomically
with respect to the event loop), the per-session model override restart
sharing the prompt path's per-session lock with a busy re-check inside it,
uploaded HTML/SVG/XHTML being served as attachments instead of inline active
content, open-in variant resolution surviving a RuntimeError (symlink loop),
the memory background archive's append and stored-summary read running off the
event loop, and IM workspace directory names being injective via a digest of
the raw external_id (with legacy directories kept for already-bound senders).
"""

from __future__ import annotations

import asyncio
import threading
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

# --------------------------------------------------------------------- #
# 1: container cleanup is bound to the torn-down generation's name
# --------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_stop_worker_cleans_the_torn_down_generation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A start() landing in stop_worker's lock-release window swaps in the
    replacement's container name; cleanup must still target the old one."""
    from kimo_cli.web.runner.container import ContainerSessionProcess
    from kimo_cli.web.runner.process import SessionProcess

    proc = ContainerSessionProcess(uuid4())
    proc._container_name = "kimo-session-old"  # noqa: SLF001
    docker_process = AsyncMock()
    docker_process.wait = AsyncMock(return_value=0)
    create_exec = AsyncMock(return_value=docker_process)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", create_exec)

    async def fake_super_stop(
        self: Any, *, reason: str | None = None, emit_status: bool = True
    ) -> None:
        # The replacement generation starts while the lock is released.
        self._container_name = "kimo-session-new"

    monkeypatch.setattr(SessionProcess, "stop_worker", fake_super_stop)

    await proc.stop_worker()

    commands = [call.args for call in create_exec.await_args_list]
    assert commands == [
        ("docker", "stop", "--time", "5", "kimo-session-old"),
        ("docker", "rm", "--force", "kimo-session-old"),
    ]


@pytest.mark.asyncio
async def test_read_loop_cleans_its_own_generation(monkeypatch: pytest.MonkeyPatch) -> None:
    """A dying read loop is not cancelled by start(); when it finally exits it
    must clean up its own generation's container, not the replacement's."""
    from kimo_cli.web.runner.container import ContainerSessionProcess
    from kimo_cli.web.runner.process import SessionProcess

    proc = ContainerSessionProcess(uuid4())
    proc._container_name = "kimo-session-new"  # noqa: SLF001 - replacement already running
    docker_process = AsyncMock()
    docker_process.wait = AsyncMock(return_value=0)
    create_exec = AsyncMock(return_value=docker_process)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", create_exec)

    async def finish_read_loop(_self: Any) -> None:
        return

    monkeypatch.setattr(SessionProcess, "_read_loop", finish_read_loop)

    await proc._read_loop("kimo-session-old")  # noqa: SLF001

    commands = [call.args for call in create_exec.await_args_list]
    assert commands == [
        ("docker", "stop", "--time", "5", "kimo-session-old"),
        ("docker", "rm", "--force", "kimo-session-old"),
    ]


# --------------------------------------------------------------------- #
# 2: admin-evolution master switch config load/save + audit off the loop
# --------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_master_switch_config_and_audit_run_off_the_event_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import kimo_cli.config as config_mod
    from kimo_cli.evolution import library
    from kimo_cli.web.api import admin_evolution

    cfg = SimpleNamespace(default_self_evolve=False)
    loop_thread = threading.get_ident()
    threads: dict[str, int] = {}
    load_threads: list[int] = []

    def fake_load() -> Any:
        load_threads.append(threading.get_ident())
        return cfg

    def fake_save(_c: Any) -> None:
        threads["save"] = threading.get_ident()

    def fake_log(action: str, actor: str, detail: object = None) -> None:
        threads["audit"] = threading.get_ident()

    monkeypatch.setattr(config_mod, "load_config", fake_load)
    monkeypatch.setattr(config_mod, "save_config", fake_save)
    monkeypatch.setattr(library, "log_action", fake_log)

    # Keep the get_overview() tail cheap; it is not under test here.
    monkeypatch.setattr(library, "iter_all_session_records", lambda: [])
    monkeypatch.setattr(library, "task_groups", lambda records: [])
    monkeypatch.setattr(library, "load_generations", lambda: {"current": 0, "generations": []})
    monkeypatch.setattr(library, "list_proposals", lambda: [])
    monkeypatch.setattr(library, "list_adopted", lambda: [])
    monkeypatch.setattr(library, "disabled_ids", lambda: [])

    result = await admin_evolution.set_switch(
        admin_evolution.SwitchRequest(enabled=True),
        admin={"username": "root"},
        runner=None,
    )

    assert cfg.default_self_evolve is True
    assert result.enabled is True
    assert threads["save"] != loop_thread
    assert threads["audit"] != loop_thread
    # The switch's own load ran off the loop (in the same offload as the
    # save/audit above); the get_overview tail's load is offloaded too.
    assert load_threads[0] != loop_thread


# --------------------------------------------------------------------- #
# 3: LLM_PROVIDERS entries with non-string name/type/model are skipped
# --------------------------------------------------------------------- #


def test_llm_providers_skips_non_string_required_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    from kimo_cli.web.api import config as config_module

    cfg = SimpleNamespace(
        providers={},
        models={},
        default_model="",
        default_thinking=False,
        loop_control=SimpleNamespace(compaction_trigger_ratio=0.7),
    )
    monkeypatch.setattr(
        config_module,
        "parse_llm_providers_env",
        lambda: [
            {"name": ["not", "a", "string"], "type": "openai_legacy", "model": "m"},
            {"name": "dict-type", "type": {"bad": 1}, "model": "m"},
            {"name": 42, "type": "openai_legacy", "model": "m"},
            {"name": "list-type", "type": ["openai_legacy"], "model": "m"},
            {"name": "good", "type": "openai_legacy", "model": "gm"},
        ],
    )
    monkeypatch.setattr(config_module, "load_config", lambda: cfg)
    monkeypatch.setattr(config_module, "save_config", lambda c: None)
    monkeypatch.delenv("LLM_DEFAULT_PROVIDER", raising=False)

    # Must not raise TypeError on the unhashable membership tests.
    gc = config_module._build_global_config()  # noqa: SLF001

    assert {m.name for m in gc.models} == {"good"}
    assert set(cfg.providers) == {"good"}
    assert gc.default_model == "good"


# --------------------------------------------------------------------- #
# 4: config reload applies the snapshot inline (atomic vs the event loop)
# --------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_reload_applies_snapshot_inline_on_the_event_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from kimo_cli.web import config_reload

    snapshot = {"LLM_THINKING": "true"}
    loop_thread = threading.get_ident()
    seen: dict[str, Any] = {}
    monkeypatch.setattr(config_reload, "_read_env_values", lambda: snapshot)

    def fake_refresh(values: dict[str, str]) -> set[str]:
        seen["refresh_thread"] = threading.get_ident()
        seen["refresh_values"] = values
        return {"LLM_THINKING"}

    def fake_state(app: Any, values: dict[str, str] | None = None) -> None:
        seen["state_thread"] = threading.get_ident()
        seen["state_values"] = values

    monkeypatch.setattr(config_reload, "refresh_environment", fake_refresh)
    monkeypatch.setattr(config_reload, "_refresh_app_state", fake_state)

    class _Runner:
        async def restart_running_workers(self, *, reason: str, force: bool) -> Any:
            return SimpleNamespace(restarted_session_ids=[], skipped_busy_session_ids=[])

    app = SimpleNamespace(state=SimpleNamespace())
    await config_reload.apply_reload(app, _Runner())

    # Pure in-memory steps stay on the event loop thread, and both see the
    # exact same snapshot (no torn environment between them).
    assert seen["refresh_thread"] == loop_thread
    assert seen["state_thread"] == loop_thread
    assert seen["refresh_values"] is snapshot
    assert seen["state_values"] is snapshot


# --------------------------------------------------------------------- #
# 5: model-override restart shares the prompt path's per-session lock
# --------------------------------------------------------------------- #


class _FakeSessionProcess:
    """Weak-referenceable stand-in for SessionProcess (the prompt locks live
    in a WeakKeyDictionary, which SimpleNamespace cannot be a key of)."""

    def __init__(self) -> None:
        self.is_running = True
        self.is_busy = False
        self.status = SimpleNamespace(state="idle")
        self.restart_worker: Any = AsyncMock(return_value=True)


def _patch_update_session_io(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Any, Any]:
    import kimo_cli.session_state as session_state_mod
    from kimo_cli.web.api import config as config_module
    from kimo_cli.web.api import sessions as api_sessions

    session_dir = tmp_path / "sess"
    session_dir.mkdir(exist_ok=True)
    session = SimpleNamespace(kimo_cli_session=SimpleNamespace(dir=session_dir))
    monkeypatch.setattr(api_sessions, "load_session_by_id", lambda sid: session)
    monkeypatch.setattr(api_sessions, "ensure_session_access", lambda s, r: None)
    monkeypatch.setattr(config_module, "get_effective_model_names", lambda: {"m1"})
    monkeypatch.setattr(session_state_mod, "load_session_state", lambda d: SimpleNamespace())
    monkeypatch.setattr(session_state_mod, "save_session_state", lambda s, d: None)
    monkeypatch.setattr(api_sessions, "_write_model_override", lambda d, m: None)
    monkeypatch.setattr(api_sessions, "invalidate_sessions_cache", lambda: None)
    return api_sessions, session


@pytest.mark.asyncio
async def test_model_override_restart_holds_the_prompt_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    api_sessions, _session = _patch_update_session_io(tmp_path, monkeypatch)

    seen: dict[str, Any] = {}
    proc = _FakeSessionProcess()

    async def fake_restart(*, reason: str | None = None, **kw: Any) -> bool:
        seen["reason"] = reason
        # The same lock _send_session_prompt serializes its busy check under.
        seen["locked"] = api_sessions._prompt_lock_for(proc).locked()  # noqa: SLF001
        return True

    proc.restart_worker = fake_restart
    runner = SimpleNamespace(get_session=lambda sid: proc)

    await api_sessions.update_session(
        uuid4(),
        api_sessions.UpdateSessionRequest(model="m1"),
        SimpleNamespace(),  # type: ignore[arg-type]
        runner=runner,  # type: ignore[arg-type]
    )

    assert seen["reason"] == "model_update"
    assert seen["locked"] is True


@pytest.mark.asyncio
async def test_model_override_rechecks_busy_under_the_prompt_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A prompt that slips in after the early idle check must be caught by the
    in-lock re-check, not killed mid-turn by the restart."""
    api_sessions, _session = _patch_update_session_io(tmp_path, monkeypatch)

    proc = _FakeSessionProcess()
    restart = proc.restart_worker

    def busy_load(dir: Any) -> Any:
        # A prompt started a turn in the window between the early idle check
        # and the prompt-lock acquisition.
        proc.is_busy = True
        proc.status.state = "running"
        return SimpleNamespace()

    import kimo_cli.session_state as session_state_mod

    monkeypatch.setattr(session_state_mod, "load_session_state", busy_load)
    runner = SimpleNamespace(get_session=lambda sid: proc)

    with pytest.raises(HTTPException) as exc_info:
        await api_sessions.update_session(
            uuid4(),
            api_sessions.UpdateSessionRequest(model="m1"),
            SimpleNamespace(),  # type: ignore[arg-type]
            runner=runner,  # type: ignore[arg-type]
        )

    assert exc_info.value.status_code == 409
    restart.assert_not_called()


# --------------------------------------------------------------------- #
# 6: uploaded HTML/SVG/XHTML is served as an attachment, never inline
# --------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_uploads_serve_active_content_as_attachment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kimo_cli.web.api import sessions as api_sessions

    uploads = tmp_path / "uploads"
    uploads.mkdir()
    (uploads / "page.html").write_text("<script>alert(1)</script>", encoding="utf-8")
    (uploads / "img.svg").write_text("<svg/>", encoding="utf-8")
    (uploads / "doc.xhtml").write_text("<html/>", encoding="utf-8")
    (uploads / "notes.txt").write_text("hello", encoding="utf-8")
    (uploads / "data.json").write_text("{}", encoding="utf-8")
    session = SimpleNamespace(kimo_cli_session=SimpleNamespace(dir=tmp_path))
    monkeypatch.setattr(api_sessions, "load_session_by_id", lambda sid: session)
    monkeypatch.setattr(api_sessions, "ensure_session_access", lambda s, r: None)

    for name in ("page.html", "img.svg", "doc.xhtml"):
        resp = await api_sessions.get_session_upload_file(
            uuid4(),
            name,
            SimpleNamespace(),  # type: ignore[arg-type]
        )
        assert resp.headers["content-disposition"].startswith("attachment"), name

    for name in ("notes.txt", "data.json"):
        resp = await api_sessions.get_session_upload_file(
            uuid4(),
            name,
            SimpleNamespace(),  # type: ignore[arg-type]
        )
        assert resp.headers["content-disposition"].startswith("inline"), name


# --------------------------------------------------------------------- #
# 7: open-in variant resolve survives RuntimeError (symlink loop)
# --------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_resolve_work_relative_variant_runtime_error_degrades(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kimo_cli.web.api import open_in as open_in_api

    monkeypatch.setattr(open_in_api, "_find_by_basename", lambda root, name: None)
    monkeypatch.setattr(open_in_api, "_global_by_basename", lambda root, name: None)
    target = Path("/definitely-not-under-the-work-dir/report.docx")
    original_resolve = Path.resolve

    def flaky_resolve(self: Path, strict: bool = False) -> Path:
        if self == target:
            raise RuntimeError("symlink loop")
        return original_resolve(self, strict)

    monkeypatch.setattr(Path, "resolve", flaky_resolve)

    response = await open_in_api.resolve_path(
        open_in_api.ResolvePathRequest(path=str(target), work_dir=str(tmp_path))
    )

    # Degrades to "not found"; the RuntimeError must not escape as a 500.
    assert response.found is False
    assert response.resolved is None


# --------------------------------------------------------------------- #
# 8 & 9: memory background archive file I/O runs off the event loop
# --------------------------------------------------------------------- #


def _patch_archive_llm(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    from kimo_cli.web.api import memory as memory_api

    monkeypatch.setattr(memory_api, "get_user_memory_dir", lambda _o: tmp_path)

    async def fake_llm(_history: Any) -> str:
        return "summary text"

    monkeypatch.setattr(memory_api, "_summarize_via_llm", fake_llm)
    published: list[dict[str, Any]] = []
    monkeypatch.setattr(memory_api._BUS, "publish", lambda _o, e: published.append(e))  # noqa: SLF001
    return memory_api, published


@pytest.mark.asyncio
async def test_archive_append_runs_off_the_event_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    memory_api, published = _patch_archive_llm(monkeypatch, tmp_path)
    loop_thread = threading.get_ident()
    seen: dict[str, int] = {}
    stored = memory_api.SessionSummary(session_id="s", trigger="manual", summary="summary text")

    def fake_append(path: Any, summary: Any) -> Any:
        seen["append"] = threading.get_ident()
        return SimpleNamespace(stored=stored)

    monkeypatch.setattr(memory_api, "append_summary", fake_append)

    await memory_api._run_archive_in_background(uuid4(), "u1", [], None)  # noqa: SLF001

    assert seen["append"] != loop_thread
    assert published[0]["type"] == "archive.completed"


@pytest.mark.asyncio
async def test_archive_stored_summary_read_runs_off_the_event_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    memory_api, published = _patch_archive_llm(monkeypatch, tmp_path)
    loop_thread = threading.get_ident()
    seen: dict[str, int] = {}
    stored = memory_api.SessionSummary(session_id="s", trigger="manual", summary="summary text")
    monkeypatch.setattr(memory_api, "append_summary", lambda p, s: SimpleNamespace(stored=None))

    def fake_stored(path: Any, session_id: str, text: str) -> Any:
        seen["stored"] = threading.get_ident()
        return stored

    monkeypatch.setattr(memory_api, "_stored_summary_for", fake_stored)

    await memory_api._run_archive_in_background(uuid4(), "u1", [], None)  # noqa: SLF001

    assert seen["stored"] != loop_thread
    assert published[0]["type"] == "archive.completed"
    assert published[0]["deduplicated"] is True


# --------------------------------------------------------------------- #
# 10: IM workspace directories are injective; legacy dirs kept for bound
# --------------------------------------------------------------------- #


def test_im_workspace_names_are_injective(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from kimo_cli.web.im import runner as im_runner

    monkeypatch.setattr(im_runner.share, "get_share_dir", lambda: tmp_path)

    base = tmp_path / "im_bridge" / "workspaces"
    # Sanitization collisions: stripped characters and the 48-char truncation.
    assert im_runner.workspace_path(1, "user@a.com") != im_runner.workspace_path(1, "user#a.com")
    prefix = "u" * 48
    assert im_runner.workspace_path(1, prefix + "x") != im_runner.workspace_path(1, prefix + "y")
    assert im_runner.workspace_path(1, "@@") != im_runner.workspace_path(1, "##")
    # Channels remain separated; names stay under the workspaces root.
    assert im_runner.workspace_path(1, "same") != im_runner.workspace_path(2, "same")
    assert im_runner.workspace_path(1, "user@a.com").parent == base


def test_im_workspace_legacy_dir_kept_only_for_bound_senders(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kimo_cli.web.im import runner as im_runner

    monkeypatch.setattr(im_runner.share, "get_share_dir", lambda: tmp_path)
    base = tmp_path / "im_bridge" / "workspaces"
    base.mkdir(parents=True)
    legacy = base / "ch1_user_a.com"
    legacy.mkdir()

    # An already-bound sender keeps its pre-digest directory, so existing IM
    # sessions stay loadable.
    assert im_runner.workspace_path(1, "user@a.com", bound=True) == legacy
    # A new sender whose sanitized name collides must not inherit it.
    newcomer = im_runner.workspace_path(1, "user#a.com", bound=False)
    assert newcomer != legacy
    assert newcomer.parent == base
    # A bound sender whose legacy directory vanished gets the injective name.
    ghost = im_runner.workspace_path(1, "ghost@x", bound=True)
    assert ghost != base / "ch1_ghost_x"
    assert ghost.parent == base


def test_im_load_or_create_passes_binding_state_to_workspace_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The session loader must tell workspace_path whether a binding exists,
    or every sender would be treated as new and legacy dirs would be lost."""
    from kimo_cli.web.im import runner as im_runner

    seen: dict[str, Any] = {}

    def fake_workspace_path(channel_id: int, external_id: str, *, bound: bool = False) -> Path:
        seen["bound"] = bound
        return tmp_path / "ws"

    monkeypatch.setattr(im_runner, "workspace_path", fake_workspace_path)
    monkeypatch.setattr(im_runner.db, "get_binding", lambda c, e: "bound-session-id")

    candidate = object()
    find = AsyncMock(return_value=candidate)
    monkeypatch.setattr(im_runner.KimoCLISession, "find", find)

    session, created = asyncio.run(  # noqa: SLF001
        im_runner._load_or_create_session(1, "ext", "name", "label")
    )

    assert session is candidate
    assert created is False
    assert seen["bound"] is True


# --------------------------------------------------------------------- #
# 15: admin user create turns overlong bcrypt passwords into 400
# --------------------------------------------------------------------- #


def test_admin_create_user_returns_400_for_overlong_password(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from kimo_cli.web.api import admin
    from kimo_cli.web.db.crud import PasswordTooLongError
    from kimo_cli.web.user_auth import require_admin

    @contextmanager
    def fake_db_session() -> Any:
        yield SimpleNamespace()

    def too_long(*_args: Any, **_kwargs: Any) -> None:
        raise PasswordTooLongError("password must be at most 72 bytes when encoded as UTF-8")

    monkeypatch.setattr(admin, "db_session", fake_db_session)
    monkeypatch.setattr(admin, "create_user", too_long)

    app = FastAPI()
    app.include_router(admin.router)
    app.dependency_overrides[require_admin] = lambda: {"id": "admin", "role": "admin"}

    response = TestClient(app).post(
        "/api/admin/users",
        json={"username": "alice", "password": "x" * 73, "role": "user"},
    )

    assert response.status_code == 400
    assert "at most 72 bytes" in response.json()["detail"]


# --------------------------------------------------------------------- #
# 16: admin password reset turns overlong bcrypt passwords into 400
# --------------------------------------------------------------------- #


def test_admin_password_reset_returns_400_for_overlong_password(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from kimo_cli.web.api import admin
    from kimo_cli.web.db.crud import PasswordTooLongError
    from kimo_cli.web.user_auth import require_admin

    @contextmanager
    def fake_db_session() -> Any:
        yield SimpleNamespace()

    def too_long(*_args: Any, **_kwargs: Any) -> None:
        raise PasswordTooLongError("password must be at most 72 bytes when encoded as UTF-8")

    monkeypatch.setattr(admin, "db_session", fake_db_session)
    monkeypatch.setattr(admin, "update_user", too_long)

    app = FastAPI()
    app.include_router(admin.router)
    app.dependency_overrides[require_admin] = lambda: {"id": "admin", "role": "admin"}

    response = TestClient(app).patch(
        "/api/admin/users/user-1",
        json={"password": "x" * 73},
    )

    assert response.status_code == 400
    assert "at most 72 bytes" in response.json()["detail"]
