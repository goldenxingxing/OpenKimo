"""Regression tests for the fourth batch: ACP config I/O off the event loop.

``load_config``/``save_config`` (and the token reads behind them) do disk
I/O. Called inline from the JSON-RPC handlers they stall the event loop
every session shares.
"""

from __future__ import annotations

import threading
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from kimo_cli.acp.server import ACPServer, _ModelIDConv
from kimo_cli.config import LLMModel

pytestmark = pytest.mark.asyncio


async def test_check_auth_reads_config_off_the_event_loop() -> None:
    main_thread = threading.get_ident()
    io_threads: list[int] = []

    def load_config() -> object:
        io_threads.append(threading.get_ident())
        return SimpleNamespace(providers={})

    server = ACPServer()
    with patch("kimo_cli.acp.server.load_config", side_effect=load_config):
        # No OAuth-backed providers -> no auth required, no exception.
        await server._check_auth()

    assert io_threads, "load_config was never called"
    assert all(tid != main_thread for tid in io_threads), "load_config ran on the event-loop thread"


async def test_authenticate_checks_tokens_off_the_event_loop() -> None:
    main_thread = threading.get_ident()
    io_threads: list[int] = []

    def load_config() -> object:
        io_threads.append(threading.get_ident())
        return SimpleNamespace(providers={})

    server = ACPServer()
    with patch("kimo_cli.acp.server.load_config", side_effect=load_config):
        result = await server.authenticate("login")

    assert result is not None
    assert io_threads and all(tid != main_thread for tid in io_threads)


async def test_set_session_model_persists_config_off_the_event_loop() -> None:
    old_model = LLMModel(provider="provider", model="old", max_context_size=1000)
    new_model = LLMModel(provider="provider", model="new", max_context_size=1000)
    config = SimpleNamespace(
        models={"old": old_model, "new": new_model},
        providers={"provider": object()},
        default_model="old",
        default_thinking=False,
        is_from_default_location=True,
    )
    runtime = SimpleNamespace(config=config, llm=object(), oauth=None)
    cli = SimpleNamespace(soul=SimpleNamespace(runtime=runtime))
    acp_session = SimpleNamespace(id="session", cli=cli)
    server = ACPServer()
    server.sessions["session"] = (acp_session, _ModelIDConv("old", False))  # type: ignore[assignment]

    main_thread = threading.get_ident()
    io_threads: list[int] = []
    saved: list[object] = []

    def load_config() -> object:
        io_threads.append(threading.get_ident())
        return SimpleNamespace(default_model="old", default_thinking=False)

    def save_config(cfg: object) -> None:
        io_threads.append(threading.get_ident())
        saved.append(cfg)

    with (
        patch("kimo_cli.acp.server.create_llm", return_value=object()),
        patch("kimo_cli.acp.server.load_config", side_effect=load_config),
        patch("kimo_cli.acp.server.save_config", side_effect=save_config),
    ):
        await server.set_session_model("new", "session")

    assert len(saved) == 1
    assert saved[0].default_model == "new"  # type: ignore[attr-defined]
    assert len(io_threads) == 2, "expected exactly one load and one save"
    assert all(tid != main_thread for tid in io_threads), (
        "config load/save ran on the event-loop thread"
    )
