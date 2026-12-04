"""Regression tests for the third batch of reviewed backend findings."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from kimo_cli.acp.kaos import ACPProcess
from kimo_cli.acp.server import ACPServer, _ModelIDConv
from kimo_cli.config import LLMModel

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("failure", ["cancelled", "exception"])
async def test_exit_waiter_failure_completes_process_and_releases_terminal(failure: str) -> None:
    release_terminal = AsyncMock()

    class _Client:
        async def terminal_output(self, session_id: str, terminal_id: str) -> object:
            return SimpleNamespace(output="", truncated=False, exit_status=None)

        async def wait_for_terminal_exit(self, session_id: str, terminal_id: str) -> object:
            if failure == "cancelled":
                raise asyncio.CancelledError
            raise RuntimeError("exit wait broke")

        async def release_terminal(self, session_id: str, terminal_id: str) -> None:
            await release_terminal(session_id=session_id, terminal_id=terminal_id)

    process = ACPProcess(_Client(), "session", "terminal", poll_interval=0)  # type: ignore[arg-type]

    assert await asyncio.wait_for(process.wait(), timeout=1) == 1
    await process._poll_task

    assert not process._poll_task.cancelled()
    note = await process._stdout.read()
    assert b"acp terminal error" in note
    assert (b"cancelled" if failure == "cancelled" else b"exit wait broke") in note
    assert process._stdout.at_eof()
    assert process._stderr.at_eof()
    release_terminal.assert_awaited_once_with(session_id="session", terminal_id="terminal")


async def test_set_session_model_shares_the_load_resume_session_lock() -> None:
    old_model = LLMModel(provider="provider", model="old", max_context_size=1000)
    new_model = LLMModel(provider="provider", model="new", max_context_size=1000)
    config = SimpleNamespace(
        models={"old": old_model, "new": new_model},
        providers={"provider": object()},
        default_model="old",
        default_thinking=False,
        is_from_default_location=False,
    )
    runtime = SimpleNamespace(config=config, llm=object(), oauth=None)
    cli = SimpleNamespace(soul=SimpleNamespace(runtime=runtime))
    acp_session = SimpleNamespace(id="session", cli=cli)
    server = ACPServer()
    server.sessions["session"] = (acp_session, _ModelIDConv("old", False))  # type: ignore[assignment]

    lock = server._session_locks.setdefault("session", asyncio.Lock())
    await lock.acquire()
    new_llm = object()

    def create_llm(*args: object, **kwargs: object) -> object:
        assert lock.locked()
        return new_llm

    with patch("kimo_cli.acp.server.create_llm", side_effect=create_llm) as create:
        task = asyncio.create_task(server.set_session_model("new", "session"))
        await asyncio.sleep(0)
        assert not task.done()
        create.assert_not_called()

        lock.release()
        await asyncio.wait_for(task, timeout=1)

    assert runtime.llm is new_llm
    assert server.sessions["session"] == (acp_session, _ModelIDConv("new", False))
    assert (config.default_model, config.default_thinking) == ("new", False)
