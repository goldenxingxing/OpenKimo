"""Regression tests for G07 open_in and sessions API fixes (V112-V127)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException, Request
from kosong.message import Message

from kimo_cli.session_state import load_session_state
from kimo_cli.web.api import open_in as open_in_api
from kimo_cli.web.api import sessions as sessions_api
from kimo_cli.web.models import Session, SessionStatus, UpdateSessionRequest
from kimo_cli.web.runner.process import KimoCLIRunner


def _request() -> Request:
    return cast("Request", SimpleNamespace(cookies={}, headers={}))


def _session(session_id: UUID, session_dir: Path | None) -> Session:
    return Session(
        session_id=session_id,
        title="t",
        last_updated=datetime.now(UTC),
        session_dir=str(session_dir) if session_dir is not None else None,
    )


# --------------------------------------------------------------------- #
# V112: _resolve_path catches expanduser RuntimeError -> 400
# --------------------------------------------------------------------- #


@pytest.mark.anyio
async def test_v112_resolve_path_expanduser_runtime_error_returns_400(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def boom(self: Path) -> Path:
        raise RuntimeError("Could not determine home directory.")

    monkeypatch.setattr(Path, "expanduser", boom)
    with pytest.raises(HTTPException) as exc_info:
        open_in_api._resolve_path("~")
    assert exc_info.value.status_code == 400


# --------------------------------------------------------------------- #
# V114: resolve_path relative loop survives expanduser RuntimeError
# --------------------------------------------------------------------- #


@pytest.mark.anyio
async def test_v114_resolve_relative_variant_expanduser_failure_degrades(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    work_root = tmp_path / "ws"
    work_root.mkdir()
    real_expanduser = Path.expanduser

    def selective_expanduser(self: Path) -> Path:
        if str(self).startswith("~"):
            raise RuntimeError("Could not determine home directory.")
        return real_expanduser(self)

    monkeypatch.setattr(Path, "expanduser", selective_expanduser)
    monkeypatch.setattr(open_in_api, "_global_by_basename", lambda root, name: None)

    result = await open_in_api.resolve_path(
        open_in_api.ResolvePathRequest(path="~", work_dir=str(work_root))
    )
    assert result.found is False


# V115: NEEDS_SHARED_CHANGE (conflicts with existing ancestor re-anchor test).

# --------------------------------------------------------------------- #
# V119: get_session mirrors list_sessions background status synthesis
# --------------------------------------------------------------------- #


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("has_process", "counts", "expected_state", "expected_bg"),
    [
        (False, (2, 1), "stopped", (2, 1)),
        (False, (0, 0), None, (0, 0)),
        (True, (3, 1), "idle", (3, 1)),
    ],
)
async def test_v119_get_session_surfaces_background_counts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    has_process: bool,
    counts: tuple[int, int],
    expected_state: str | None,
    expected_bg: tuple[int, int],
) -> None:
    sid = uuid4()
    session = _session(sid, tmp_path)
    monkeypatch.setattr(sessions_api, "load_session_by_id", lambda _sid: session)
    monkeypatch.setattr(sessions_api, "ensure_session_access", lambda *a, **k: None)
    monkeypatch.setattr(sessions_api, "background_status_counts", lambda d: counts)

    proc = None
    if has_process:
        proc = SimpleNamespace(
            is_running=False,
            status=SessionStatus(session_id=sid, state="idle", seq=1, updated_at=datetime.now(UTC)),
        )
    runner = SimpleNamespace(get_session=lambda _sid: proc)

    result = await sessions_api.get_session(sid, _request(), runner=cast("KimoCLIRunner", runner))
    assert result is not None
    if expected_state is None:
        assert result.status is None
    else:
        assert result.status is not None
        assert result.status.state == expected_state
        assert (result.status.background_tasks, result.status.background_interrupted) == expected_bg
    if has_process:
        assert result.is_running is False


# --------------------------------------------------------------------- #
# V123 + V125: update_session persist ordering and non-restart lock
# --------------------------------------------------------------------- #


class _FakeProc:
    def __init__(self, *, is_running: bool = False, is_busy: bool = False) -> None:
        self.is_running = is_running
        self.is_busy = is_busy
        self.status = SimpleNamespace(state="busy" if is_busy else "idle")
        self.restart_reasons: list[str | None] = []

    async def restart_worker(self, *, reason: str | None = None) -> None:
        self.restart_reasons.append(reason)
        self.is_running = True


def _patch_update_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, proc: _FakeProc | None
) -> tuple[Path, UUID]:
    sid = uuid4()
    session_dir = tmp_path / "sess"
    session_dir.mkdir()
    session = SimpleNamespace(kimo_cli_session=SimpleNamespace(dir=session_dir))
    monkeypatch.setattr(sessions_api, "load_session_by_id", lambda _sid: session)
    monkeypatch.setattr(sessions_api, "ensure_session_access", lambda *a, **k: None)
    monkeypatch.setattr(sessions_api, "invalidate_sessions_cache", lambda: None)
    monkeypatch.setattr(
        "kimo_cli.web.api.config.get_effective_model_names", lambda: {"model-a", "model-b"}
    )
    return session_dir, sid


@pytest.mark.anyio
async def test_v123_busy_409_persists_neither_title_nor_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proc = _FakeProc(is_running=True, is_busy=True)
    session_dir, sid = _patch_update_env(tmp_path, monkeypatch, proc)
    writes: list[str] = []
    monkeypatch.setattr(sessions_api, "_write_model_override", lambda *a: writes.append("override"))

    from fastapi import HTTPException

    with pytest.raises(HTTPException) as exc_info:
        await sessions_api.update_session(
            sid,
            UpdateSessionRequest(title="New title", archived=True, model="model-b"),
            _request(),
            runner=cast("KimoCLIRunner", SimpleNamespace(get_session=lambda _sid: proc)),
        )
    assert exc_info.value.status_code == 409
    assert writes == []
    state = load_session_state(session_dir)
    assert state.custom_title is None
    assert state.archived is False


@pytest.mark.anyio
async def test_v125_non_restart_model_write_holds_prompt_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proc = _FakeProc(is_running=False)
    session_dir, sid = _patch_update_env(tmp_path, monkeypatch, proc)
    lock = sessions_api._prompt_lock_for(proc)
    orig_write = sessions_api._write_model_override
    observed: list[bool] = []

    def tracking_write(sd: Path, model: str) -> None:
        observed.append(lock.locked())
        orig_write(sd, model)

    monkeypatch.setattr(sessions_api, "_write_model_override", tracking_write)

    await sessions_api.update_session(
        sid,
        UpdateSessionRequest(model="model-b"),
        _request(),
        runner=cast("KimoCLIRunner", SimpleNamespace(get_session=lambda _sid: proc)),
    )
    assert observed == [True]
    assert proc.restart_reasons == []


@pytest.mark.anyio
async def test_v125_process_started_while_waiting_for_lock_restarts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proc = _FakeProc(is_running=False)
    _session_dir, sid = _patch_update_env(tmp_path, monkeypatch, proc)
    lock = sessions_api._prompt_lock_for(proc)

    async with lock:
        task = asyncio.create_task(
            sessions_api.update_session(
                sid,
                UpdateSessionRequest(model="model-b"),
                _request(),
                runner=cast("KimoCLIRunner", SimpleNamespace(get_session=lambda _sid: proc)),
            )
        )
        await asyncio.sleep(0.05)
        proc.is_running = True
    await task
    assert proc.restart_reasons == ["model_update"]


# --------------------------------------------------------------------- #
# V127: generate_session_title keeps explicitly provided partial fields
# --------------------------------------------------------------------- #


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("req_user", "req_asst", "expected_user", "expected_asst"),
    [
        ("Custom prompt", None, "Custom prompt", "wire assistant"),
        (None, "Custom reply", "wire user", "Custom reply"),
    ],
)
async def test_v127_generate_title_fills_only_missing_fields(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    req_user: str | None,
    req_asst: str | None,
    expected_user: str,
    expected_asst: str,
) -> None:
    session_dir = tmp_path / "sess"
    session_dir.mkdir()
    monkeypatch.setattr(
        sessions_api,
        "get_editable_session",
        lambda *a: SimpleNamespace(kimo_cli_session=SimpleNamespace(dir=session_dir)),
    )
    monkeypatch.setattr(
        sessions_api, "extract_first_turn_from_wire", lambda d: ("wire user", "wire assistant")
    )
    monkeypatch.setattr(sessions_api, "invalidate_sessions_cache", lambda: None)
    monkeypatch.setattr(
        "kimo_cli.config.load_config",
        lambda: SimpleNamespace(
            default_model="test-model",
            models={"test-model": SimpleNamespace(provider="test-provider")},
            providers={"test-provider": object()},
        ),
    )
    monkeypatch.setattr(
        "kimo_cli.llm.create_llm",
        lambda provider_config, model_config, oauth=None: SimpleNamespace(chat_provider=object()),
    )

    class _FakeOAuth:
        def __init__(self, config: object) -> None:
            pass

        async def ensure_fresh(self) -> None:
            pass

    monkeypatch.setattr("kimo_cli.auth.oauth.OAuthManager", _FakeOAuth)

    prompts: list[str] = []

    async def fake_generate(*, chat_provider, system_prompt, tools, history):
        prompts.append(history[0].extract_text())
        return SimpleNamespace(message=Message(role="assistant", content="Generated Title"))

    monkeypatch.setattr("kosong.generate", fake_generate)

    response = await sessions_api.generate_session_title(
        uuid4(),
        _request(),
        sessions_api.GenerateTitleRequest(user_message=req_user, assistant_response=req_asst),
        runner=cast("KimoCLIRunner", SimpleNamespace()),
    )
    assert response.title == "Generated Title"
    assert len(prompts) == 1
    assert f"User: {expected_user}\n" in prompts[0]
    assert f"Assistant: {expected_asst}\n" in prompts[0]
