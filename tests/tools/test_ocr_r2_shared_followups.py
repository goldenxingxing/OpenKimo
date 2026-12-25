"""Regression tests for cross-file follow-ups of R136 / R232."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest
from kosong.tooling import ToolReturnValue

from kimo_cli.tools.agent import AgentTool
from kimo_cli.tools.agent import Params as AgentParams
from kimo_cli.tools.computer.app import ComputerApp
from kimo_cli.tools.computer.app import Params as AppParams


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_id", ["foo/bar", "foo\\bar", "..", ".", "a..b", "   "])
async def test_agent_call_rejects_invalid_resume_ids_as_tool_error(
    runtime: Any, bad_id: str
) -> None:
    tool = AgentTool(runtime)
    params = AgentParams(description="resume", prompt="continue", resume=bad_id)
    res = await tool(params)
    assert isinstance(res, ToolReturnValue)
    assert res.is_error
    assert "Invalid agent id" in str(res.message or res.output)


def test_display_remove_without_id_returns_error_args() -> None:
    tool = ComputerApp.__new__(ComputerApp)
    params = AppParams(action="display", display_action="remove")
    args = tool._args(params)
    assert isinstance(args, ToolReturnValue)
    assert args.is_error


@pytest.mark.asyncio
async def test_drop_session_unloads_drop_binding(monkeypatch: pytest.MonkeyPatch) -> None:
    from kimo_cli.web.im.runner import ImTurnRunner

    called: list[tuple[int, str]] = []
    thread_calls = 0

    class _FakeLock:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    fake_db = SimpleNamespace(drop_binding=lambda c, e: called.append((c, e)))
    monkeypatch.setattr("kimo_cli.web.im.runner.db", fake_db)

    orig_to_thread = asyncio.to_thread

    async def spy_to_thread(fn, /, *args, **kwargs):
        nonlocal thread_calls
        thread_calls += 1
        return await orig_to_thread(fn, *args, **kwargs)

    monkeypatch.setattr(asyncio, "to_thread", spy_to_thread)
    fake_self = SimpleNamespace(_lock_for=lambda c, e: _FakeLock())
    await ImTurnRunner.drop_session(fake_self, 7, "ext-1")  # type: ignore[arg-type]
    assert called == [(7, "ext-1")]
    assert thread_calls == 1
