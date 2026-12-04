"""Regression tests for the eighth batch of reviewed backend findings.

Covers: the admin-evolution gate loading config off the event loop, the
/overview endpoint offloading load_config and disabled_ids, LLM_PROVIDERS
entries with non-string api_key/base_url being coerced or skipped instead of
500ing every config read, the session PATCH model override persisting nothing
when the in-lock busy re-check answers 409, /work-dirs/startup filtering the
global last_work_dir by the caller's work-dir access, the open-in basename
fallback surviving a match whose resolve() raises, and admin
install-dependencies turning ValueError/OSError into 400.
"""

from __future__ import annotations

import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

# --------------------------------------------------------------------- #
# 1: admin-evolution gate config load runs off the event loop
# --------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_gate_config_loads_off_the_event_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    import kimo_cli.config as config_mod
    from kimo_cli.evolution import library
    from kimo_cli.web.api import admin_evolution

    loop_thread = threading.get_ident()
    seen: dict[str, int] = {}
    cfg = SimpleNamespace(default_self_evolve=True)

    def fake_load() -> Any:
        seen["load"] = threading.get_ident()
        return cfg

    monkeypatch.setattr(config_mod, "load_config", fake_load)
    monkeypatch.setattr(library, "require_enabled", lambda c: None)

    result = await admin_evolution._gate_config()  # noqa: SLF001

    assert result is cfg
    assert seen["load"] != loop_thread


@pytest.mark.asyncio
async def test_gate_config_still_maps_gate_error_to_403(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import kimo_cli.config as config_mod
    from kimo_cli.evolution import library
    from kimo_cli.web.api import admin_evolution

    monkeypatch.setattr(config_mod, "load_config", lambda: SimpleNamespace())

    def closed_gate(_config: Any) -> None:
        raise library.EvolutionGateError("Self-evolution is disabled.")

    monkeypatch.setattr(library, "require_enabled", closed_gate)

    with pytest.raises(HTTPException) as exc_info:
        await admin_evolution._gate_config()  # noqa: SLF001
    assert exc_info.value.status_code == 403


# --------------------------------------------------------------------- #
# 2: /overview offloads load_config and library.disabled_ids
# --------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_overview_config_and_disabled_ids_offloaded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import kimo_cli.config as config_mod
    from kimo_cli.evolution import library
    from kimo_cli.web.api import admin_evolution

    loop_thread = threading.get_ident()
    threads: dict[str, int] = {}
    monkeypatch.setattr(library, "iter_all_session_records", lambda: [])
    monkeypatch.setattr(library, "task_groups", lambda records: [])
    monkeypatch.setattr(library, "load_generations", lambda: {"current": 0, "generations": []})
    monkeypatch.setattr(library, "list_proposals", lambda: [])
    monkeypatch.setattr(library, "list_adopted", lambda: [])

    def fake_load() -> Any:
        threads["load"] = threading.get_ident()
        return SimpleNamespace(default_self_evolve=True)

    def fake_disabled() -> list[str]:
        threads["disabled"] = threading.get_ident()
        return ["abc123"]

    monkeypatch.setattr(config_mod, "load_config", fake_load)
    monkeypatch.setattr(library, "disabled_ids", fake_disabled)

    result = await admin_evolution.get_overview(admin={})

    assert result.enabled is True
    assert result.disabled_ids == ["abc123"]
    assert threads["load"] != loop_thread
    assert threads["disabled"] != loop_thread


# --------------------------------------------------------------------- #
# 3: LLM_PROVIDERS api_key/base_url type validation / normalization
# --------------------------------------------------------------------- #


def test_llm_providers_non_string_api_key_and_base_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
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
            # YAML parses unquoted scalars into int: coerce, don't 500.
            {
                "name": "numeric",
                "type": "openai_legacy",
                "model": "m1",
                "api_key": 12345,
                "base_url": 8080,
            },
            # A mapping api_key is never valid: skip the entry, don't 500.
            {"name": "mapping-key", "type": "openai_legacy", "model": "m2", "api_key": {"x": 1}},
            # A sequence base_url likewise.
            {"name": "list-url", "type": "openai_legacy", "model": "m3", "base_url": ["x"]},
            {
                "name": "good",
                "type": "openai_legacy",
                "model": "m4",
                "api_key": "sk",
                "base_url": "u",
            },
        ],
    )
    monkeypatch.setattr(config_module, "load_config", lambda: cfg)
    monkeypatch.setattr(config_module, "save_config", lambda c: None)
    monkeypatch.delenv("LLM_DEFAULT_PROVIDER", raising=False)

    # Must not raise a pydantic ValidationError on the int/dict/list values.
    gc = config_module._build_global_config()  # noqa: SLF001

    assert {m.name for m in gc.models} == {"numeric", "good"}
    assert set(cfg.providers) == {"numeric", "good"}
    # Scalars were coerced to str before reaching LLMProvider.
    assert cfg.providers["numeric"].api_key.get_secret_value() == "12345"
    assert cfg.providers["numeric"].base_url == "8080"


# --------------------------------------------------------------------- #
# 4: PATCH model override is atomic — a 409 persists nothing
# --------------------------------------------------------------------- #


class _FakeSessionProcess:
    """Weak-referenceable stand-in for SessionProcess (the prompt locks live
    in a WeakKeyDictionary, which SimpleNamespace cannot be a key of)."""

    def __init__(self) -> None:
        self.is_running = True
        self.is_busy = False
        self.status = SimpleNamespace(state="idle")
        self.restart_worker: Any = AsyncMock(return_value=True)


def _patch_update_session_io(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    import kimo_cli.session_state as session_state_mod
    from kimo_cli.web.api import config as config_module
    from kimo_cli.web.api import sessions as api_sessions

    session_dir = tmp_path / "sess"
    session_dir.mkdir(exist_ok=True)
    session = SimpleNamespace(kimo_cli_session=SimpleNamespace(dir=session_dir))
    monkeypatch.setattr(api_sessions, "load_session_by_id", lambda sid: session)
    monkeypatch.setattr(api_sessions, "ensure_session_access", lambda s, r: None)
    monkeypatch.setattr(config_module, "get_effective_model_names", lambda: {"m1"})
    monkeypatch.setattr(api_sessions, "invalidate_sessions_cache", lambda: None)
    return api_sessions, session_state_mod


@pytest.mark.asyncio
async def test_model_switch_409_persists_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A prompt slipping in after the early idle check turns the PATCH into a
    409 — and title/archive/model override must not be on disk afterwards."""
    api_sessions, session_state_mod = _patch_update_session_io(tmp_path, monkeypatch)

    proc = _FakeSessionProcess()
    saved: list[Any] = []
    overrides: list[Any] = []

    def busy_load(directory: Any) -> Any:
        # A prompt started a turn in the window between the early idle check
        # and the prompt-lock acquisition.
        proc.is_busy = True
        proc.status.state = "running"
        return SimpleNamespace()

    monkeypatch.setattr(session_state_mod, "load_session_state", busy_load)
    monkeypatch.setattr(session_state_mod, "save_session_state", lambda s, d: saved.append(s))
    monkeypatch.setattr(api_sessions, "_write_model_override", lambda d, m: overrides.append(m))
    runner = SimpleNamespace(get_session=lambda sid: proc)

    with pytest.raises(HTTPException) as exc_info:
        await api_sessions.update_session(
            uuid4(),
            api_sessions.UpdateSessionRequest(title="renamed", archived=True, model="m1"),
            SimpleNamespace(),  # type: ignore[arg-type]
            runner=runner,  # type: ignore[arg-type]
        )

    assert exc_info.value.status_code == 409
    assert saved == []
    assert overrides == []
    proc.restart_worker.assert_not_called()


@pytest.mark.asyncio
async def test_model_switch_persists_under_the_lock_before_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The allowed path persists everything inside the prompt lock, before the
    restart, so the restarted worker already sees the new override."""
    api_sessions, session_state_mod = _patch_update_session_io(tmp_path, monkeypatch)

    proc = _FakeSessionProcess()
    events: list[str] = []

    monkeypatch.setattr(session_state_mod, "load_session_state", lambda d: SimpleNamespace())
    monkeypatch.setattr(
        session_state_mod, "save_session_state", lambda s, d: events.append("save_state")
    )
    monkeypatch.setattr(
        api_sessions, "_write_model_override", lambda d, m: events.append("override")
    )

    async def fake_restart(*, reason: str | None = None, **kw: Any) -> bool:
        events.append("restart")
        assert api_sessions._prompt_lock_for(proc).locked()  # noqa: SLF001
        return True

    proc.restart_worker = fake_restart
    runner = SimpleNamespace(get_session=lambda sid: proc)

    await api_sessions.update_session(
        uuid4(),
        api_sessions.UpdateSessionRequest(title="renamed", model="m1"),
        SimpleNamespace(),  # type: ignore[arg-type]
        runner=runner,  # type: ignore[arg-type]
    )

    assert events == ["save_state", "override", "restart"]


# --------------------------------------------------------------------- #
# 5: /work-dirs/startup filters last_work_dir by the caller's access
# --------------------------------------------------------------------- #


def _startup_request(startup_dir: Path) -> Any:
    return SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(startup_dir=str(startup_dir))))


@pytest.mark.asyncio
async def test_startup_dir_hides_another_users_last_work_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kimo_cli.web import user_auth
    from kimo_cli.web.api import sessions as api_sessions

    other_dir = tmp_path / "other-users-dir"
    other_dir.mkdir()
    fallback = tmp_path / "startup"
    fallback.mkdir()
    allowed_root = tmp_path / "allowed"
    allowed_root.mkdir()

    monkeypatch.setattr(
        api_sessions, "load_metadata", lambda: SimpleNamespace(last_work_dir=str(other_dir))
    )
    monkeypatch.setattr(
        user_auth,
        "get_current_user",
        lambda req: {"id": "u1", "role": "user", "auth_mode": "password"},
    )
    monkeypatch.setenv("KIMO_WEB_ALLOWED_WORK_DIRS", str(allowed_root))

    result = await api_sessions.get_startup_dir(_startup_request(fallback))

    # No access to the remembered directory: fall back to the app default
    # instead of leaking another user's path.
    assert result == str(fallback)


@pytest.mark.asyncio
async def test_startup_dir_returned_when_caller_may_access(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kimo_cli.web import user_auth
    from kimo_cli.web.api import sessions as api_sessions

    allowed_root = tmp_path / "allowed"
    mine = allowed_root / "mine"
    mine.mkdir(parents=True)
    fallback = tmp_path / "startup"
    fallback.mkdir()

    monkeypatch.setattr(
        api_sessions, "load_metadata", lambda: SimpleNamespace(last_work_dir=str(mine))
    )
    monkeypatch.setattr(
        user_auth,
        "get_current_user",
        lambda req: {"id": "u1", "role": "user", "auth_mode": "password"},
    )
    monkeypatch.setenv("KIMO_WEB_ALLOWED_WORK_DIRS", str(allowed_root))

    result = await api_sessions.get_startup_dir(_startup_request(fallback))

    assert result == str(mine)


# --------------------------------------------------------------------- #
# 6: open-in basename fallback survives a match that cannot resolve
# --------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_basename_match_resolve_failure_degrades(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kimo_cli.web.api import open_in as open_in_api

    loop_match = tmp_path / "report.docx"
    monkeypatch.setattr(open_in_api, "_find_by_basename", lambda root, name: loop_match)
    original_resolve = Path.resolve

    def flaky_resolve(self: Path, strict: bool = False) -> Path:
        if self == loop_match:
            raise RuntimeError("symlink loop")
        return original_resolve(self, strict)

    monkeypatch.setattr(Path, "resolve", flaky_resolve)

    response = await open_in_api.resolve_path(
        open_in_api.ResolvePathRequest(path="report.docx", work_dir=str(tmp_path))
    )

    # The unresolved match is returned; the RuntimeError must not 500.
    assert response.found is True
    assert response.resolved == str(loop_match)


# --------------------------------------------------------------------- #
# 7: admin install-dependencies turns ValueError/OSError into 400
# --------------------------------------------------------------------- #


def _install_deps_client(monkeypatch: pytest.MonkeyPatch, exc: Exception) -> TestClient:
    from kimo_cli.web.api import admin
    from kimo_cli.web.user_auth import require_admin

    class _Manager:
        def install_dependencies(self, name: str) -> Any:
            raise exc

    monkeypatch.setattr(admin, "_skill_manager", lambda: _Manager())

    app = FastAPI()
    app.include_router(admin.router)
    app.dependency_overrides[require_admin] = lambda: {"id": "admin", "role": "admin"}
    return TestClient(app)


def test_install_dependencies_value_error_returns_400(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _install_deps_client(monkeypatch, ValueError("invalid skill name"))
    response = client.post("/api/admin/skills/bad-name/install-dependencies")
    assert response.status_code == 400
    assert "invalid skill name" in response.json()["detail"]


def test_install_dependencies_os_error_returns_400(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _install_deps_client(monkeypatch, OSError("npm: permission denied"))
    response = client.post("/api/admin/skills/demo/install-dependencies")
    assert response.status_code == 400
    assert "permission denied" in response.json()["detail"]
