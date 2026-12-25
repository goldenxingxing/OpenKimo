"""Regressions for the ACP server fixes (OCR fix package pkg_007).

C0073 bad session id is invalid params, C0074 provider construction stays off the
event loop, C0753 a cwd-less list_sessions lists every directory, C0755 an unset
default names an advertised model, C1977 the busy check is repeated after the
awaits and the persisted defaults are rolled back when it rejects.
"""

from __future__ import annotations

import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import acp
import pytest
from kaos.path import KaosPath

from kimo_cli.acp import server as acp_server
from kimo_cli.acp.server import (
    ACPServer,
    _expand_llm_models,
    _ModelIDConv,
    _normalize_model_id_conv,
)
from kimo_cli.config import LLMModel

pytestmark = pytest.mark.asyncio


def _model_server(is_from_default_location: bool = True) -> tuple[ACPServer, Any, Any, Any]:
    server = ACPServer()
    old_model = LLMModel(provider="provider", model="old", max_context_size=1000)
    new_model = LLMModel(provider="provider", model="new", max_context_size=1000)
    config = SimpleNamespace(
        models={"old": old_model, "new": new_model},
        providers={"provider": object()},
        default_model="old",
        default_thinking=False,
        is_from_default_location=is_from_default_location,
    )
    runtime = SimpleNamespace(config=config, llm=object(), oauth=None)
    cli = SimpleNamespace(soul=SimpleNamespace(runtime=runtime))
    acp_session = SimpleNamespace(id="session", cli=cli, _turn_state=None)
    server.sessions["session"] = (acp_session, _ModelIDConv("old", False))  # type: ignore[assignment]
    return server, runtime, config, acp_session


# ---- C0073: an unusable session id is a bad parameter ----------------------


async def test_invalid_session_id_is_invalid_params(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    server = ACPServer()
    server.conn = SimpleNamespace()
    server.client_capabilities = SimpleNamespace()

    async def fake_find(work_dir: KaosPath, session_id: str) -> None:
        raise ValueError(f"Invalid session id: {session_id!r}")

    monkeypatch.setattr(acp_server.Session, "find", staticmethod(fake_find))

    with pytest.raises(acp.RequestError) as exc_info:
        await server._setup_session(str(tmp_path), "../evil")

    assert "Invalid session id" in str(exc_info.value.data)


# ---- C0074: create_llm does not block the event loop -----------------------


async def test_create_llm_runs_off_the_event_loop() -> None:
    server, runtime, _config, _acp_session = _model_server()
    new_llm = object()
    main_thread = threading.get_ident()
    create_threads: list[int] = []

    def create(*args: object, **kwargs: object) -> object:
        create_threads.append(threading.get_ident())
        return new_llm

    with (
        patch("kimo_cli.acp.server.create_llm", side_effect=create),
        # Do not persist this fake config to the shared test config.toml.
        patch("kimo_cli.acp.server.save_config"),
    ):
        await server.set_session_model("new", "session")

    assert create_threads and all(tid != main_thread for tid in create_threads)
    assert runtime.llm is new_llm


# ---- C1977: late busy check + rollback of persisted defaults --------------


async def test_turn_started_during_awaits_rejects_and_restores_disk_defaults() -> None:
    server, runtime, config, acp_session = _model_server(is_from_default_location=True)
    old_llm = runtime.llm
    saved: list[Any] = []

    def create(*args: object, **kwargs: object) -> object:
        # A prompt begins while the provider is being built off the loop.
        acp_session._turn_state = object()
        return object()

    def load_config() -> Any:
        return SimpleNamespace(default_model="old", default_thinking=False)

    def save_config(cfg: Any) -> None:
        saved.append(SimpleNamespace(**cfg.__dict__))

    with (
        patch("kimo_cli.acp.server.create_llm", side_effect=create),
        patch("kimo_cli.acp.server.load_config", side_effect=load_config),
        patch("kimo_cli.acp.server.save_config", side_effect=save_config),
        pytest.raises(acp.RequestError) as exc_info,
    ):
        await server.set_session_model("new", "session")

    assert "in progress" in str(exc_info.value.data)
    assert runtime.llm is old_llm, "the runtime is not swapped mid-turn"
    assert config.default_model == "old"
    assert server.sessions["session"][1] == _ModelIDConv("old", False)
    assert [(c.default_model, c.default_thinking) for c in saved] == [
        ("new", False),
        ("old", False),
    ], "the persisted default is rolled back to what it was"


async def test_late_check_passes_when_no_turn_started() -> None:
    server, runtime, config, _acp_session = _model_server(is_from_default_location=True)
    new_llm = object()
    saved: list[Any] = []

    def load_config() -> Any:
        return SimpleNamespace(default_model="old", default_thinking=False)

    def save_config(cfg: Any) -> None:
        saved.append(SimpleNamespace(**cfg.__dict__))

    with (
        patch("kimo_cli.acp.server.create_llm", return_value=new_llm),
        patch("kimo_cli.acp.server.load_config", side_effect=load_config),
        patch("kimo_cli.acp.server.save_config", side_effect=save_config),
    ):
        await server.set_session_model("new", "session")

    assert runtime.llm is new_llm
    assert [(c.default_model, c.default_thinking) for c in saved] == [("new", False)]
    assert config.default_model == "new"


# ---- C0753: a cwd-less listing is not an empty listing ---------------------


async def test_list_sessions_without_cwd_lists_every_directory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    server = ACPServer()
    work_dir = KaosPath.unsafe_from_local_path(tmp_path)

    def make_session(session_id: str, updated_at: float) -> SimpleNamespace:
        session = SimpleNamespace(
            id=session_id,
            title=f"title-{session_id}",
            updated_at=updated_at,
            work_dir=work_dir,
        )

        async def refresh() -> None:
            return None

        session.refresh = refresh
        return session

    stored = [make_session("s1", 1.0), make_session("s2", 2.0)]

    async def fake_list_all(cls: type) -> list[Any]:
        return list(stored)

    monkeypatch.setattr(acp_server.Session, "list_all", classmethod(fake_list_all))
    active = make_session("live", 3.0)
    server.sessions["live"] = (  # type: ignore[assignment]
        SimpleNamespace(cli=SimpleNamespace(session=active)),
        _ModelIDConv("m", False),
    )

    resp = await server.list_sessions(cwd=None)

    assert [s.session_id for s in resp.sessions] == ["live", "s2", "s1"]
    assert all(Path(s.cwd).is_absolute() for s in resp.sessions)


# ---- C0755: an unset default model names an advertised variant -------------


@pytest.mark.parametrize("key", ["", "missing"])
def test_unset_or_unknown_default_names_a_selectable_model(key: str) -> None:
    models = {
        "first": LLMModel(provider="p", model="m-first", max_context_size=1000),
        "second": LLMModel(provider="p", model="m-second", max_context_size=1000),
    }

    normalized = _normalize_model_id_conv(models, _ModelIDConv(key, True))

    if key:
        assert normalized == _ModelIDConv(key, False), "an unknown key keeps the bare fallback"
        return
    assert normalized == _ModelIDConv("first", False)
    advertised = {str(info.model_id) for info in _expand_llm_models(models)}
    assert normalized.to_acp_model_id() in advertised


def test_empty_default_with_no_models_stays_empty() -> None:
    assert _normalize_model_id_conv({}, _ModelIDConv("", False)) == _ModelIDConv("", False)
