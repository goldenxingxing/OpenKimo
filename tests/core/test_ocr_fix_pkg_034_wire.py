"""Regression tests for OCR fix package pkg_034 (wire server items).

Covers: C0195, C1341, C1342, C1343, C1344.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from kosong.tooling.empty import EmptyToolset

from kimo_cli.hooks.engine import HookEngine, WireHookHandle
from kimo_cli.soul.agent import Agent, Runtime
from kimo_cli.soul.context import Context
from kimo_cli.soul.kimosoul import KimoSoul
from kimo_cli.soul.toolset import KimoToolset
from kimo_cli.wire import server as server_mod
from kimo_cli.wire.jsonrpc import (
    ClientInfo,
    ErrorCodes,
    JSONRPCErrorResponse,
    JSONRPCInitializeMessage,
    JSONRPCPromptMessage,
    JSONRPCSteerMessage,
    JSONRPCSuccessResponse,
)
from kimo_cli.wire.server import WireServer
from kimo_cli.wire.types import QuestionItem, QuestionOption, QuestionRequest


def _make_soul(runtime: Runtime, tmp_path: Path) -> KimoSoul:
    agent = Agent(
        name="Pkg034 Agent",
        system_prompt="Test prompt.",
        toolset=EmptyToolset(),
        runtime=runtime,
    )
    return KimoSoul(agent, context=Context(file_backend=tmp_path / "history.jsonl"))


def _init_msg(
    external_tools: list[dict] | None = None,
    hooks: list[dict] | None = None,
) -> JSONRPCInitializeMessage:
    return JSONRPCInitializeMessage(
        id="init-1",
        params=JSONRPCInitializeMessage.Params(
            protocol_version="1.0",
            client=ClientInfo(name="test-client", version="1"),
            external_tools=external_tools,  # type: ignore[arg-type]
            hooks=hooks,  # type: ignore[arg-type]
        ),
    )


def _question_request(request_id: str) -> QuestionRequest:
    return QuestionRequest(
        id=request_id,
        tool_call_id="call-1",
        questions=[
            QuestionItem(
                question="Proceed?",
                options=[
                    QuestionOption(label="Yes", description=""),
                    QuestionOption(label="No", description=""),
                ],
            )
        ],
    )


# ---------------------------------------------------------------------------
# C0195: steer during replay is refused instead of silently dropped
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_c0195_steer_during_replay_is_invalid_state() -> None:
    server = WireServer(MagicMock(spec=KimoSoul))
    server._cancel_event = asyncio.Event()  # replay installs one
    server._replaying = True

    response = await server._handle_steer(
        JSONRPCSteerMessage(id="s1", params=JSONRPCSteerMessage.Params(user_input="hello"))
    )

    assert isinstance(response, JSONRPCErrorResponse)
    assert response.error.code == ErrorCodes.INVALID_STATE


# ---------------------------------------------------------------------------
# C1341: a concurrent prompt that installed its own turn wins -> PROMPT_NOT_NOW
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_c1341_replaced_cancel_event_yields_prompt_not_now(
    runtime: Runtime, tmp_path: Path
) -> None:
    soul = _make_soul(runtime, tmp_path)
    server = WireServer(soul)
    cleared: list[bool] = []
    soul.mark_user_takeover = lambda: None  # type: ignore[method-assign]
    soul.clear_user_takeover = lambda: cleared.append(True)  # type: ignore[method-assign]

    class RacingEvent(asyncio.Event):
        def set(self) -> None:
            super().set()
            # Another prompt installed its own turn's event while this one
            # was unwinding.
            server._cancel_event = asyncio.Event()

    server._cancel_event = RacingEvent()
    server._waiting_on_background = lambda: True  # type: ignore[method-assign]

    response = await server._handle_prompt(
        JSONRPCPromptMessage(id="p1", params=JSONRPCPromptMessage.Params(user_input="hello"))
    )

    assert isinstance(response, JSONRPCErrorResponse)
    assert response.error.code == ErrorCodes.PROMPT_NOT_NOW
    assert cleared == [], "must not clear the other interrupt's takeover mark"


# ---------------------------------------------------------------------------
# C1342: cancelled pending requests are popped when the turn (or follow-up) ends
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_c1342_cleanup_pops_resolved_but_leaked_requests() -> None:
    server = WireServer(MagicMock(spec=KimoSoul))
    request = _question_request("q1")
    request._future = asyncio.get_running_loop().create_future()
    request._future.cancel()
    # A cancelled future is *not* resolved (C2130: only a real answer counts), but
    # stale-request cleanup still drops it once the turn is over.
    assert request.resolved is False
    server._pending_requests["q1"] = request

    server._cleanup_stale_pending_requests()

    assert "q1" not in server._pending_requests


@pytest.mark.asyncio
async def test_c1342_followup_turn_cleans_pending_requests(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = WireServer(MagicMock(spec=KimoSoul))
    request = _question_request("q2")
    request._future = asyncio.get_running_loop().create_future()
    request._future.cancel()
    server._pending_requests["q2"] = request

    async def noop(*args, **kwargs) -> None:
        return None

    monkeypatch.setattr(server_mod, "run_soul", noop)
    await server._run_followup_turn()

    assert "q2" not in server._pending_requests


# ---------------------------------------------------------------------------
# C1343: a cancelled wire hook drops its pending request entry
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_c1343_cancelled_wire_hook_is_popped() -> None:
    soul = MagicMock()
    engine = HookEngine()
    captured: dict[str, object] = {}

    def fake_set_callbacks(**kwargs) -> None:
        captured.update(kwargs)

    engine.set_callbacks = fake_set_callbacks  # type: ignore[method-assign]
    soul.hook_engine = engine
    soul.available_slash_commands = []
    server = WireServer(soul)

    response = await server._handle_initialize(_init_msg())
    assert isinstance(response, JSONRPCSuccessResponse)
    on_wire_hook = captured["on_wire_hook"]

    handle = WireHookHandle(
        id="h1",
        subscription_id="s1",
        event="PreToolUse",
        target="Bash",
        input_data={"command": "ls"},
    )
    task = asyncio.create_task(on_wire_hook(handle))  # type: ignore[operator]
    await asyncio.sleep(0)
    assert "h1" in server._pending_requests

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert "h1" not in server._pending_requests


# ---------------------------------------------------------------------------
# C1344: a reconnect drops wire external tools no longer declared
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_c1344_reinitialize_drops_removed_external_tools() -> None:
    soul = MagicMock(spec=KimoSoul)
    soul.hook_engine = HookEngine()
    soul.available_slash_commands = []
    toolset = KimoToolset()
    soul.agent.toolset = toolset
    server = WireServer(soul)

    tool = {
        "name": "ide_only_tool",
        "description": "Client-side tool",
        "parameters": {"type": "object", "properties": {}},
    }
    first = await server._handle_initialize(_init_msg(external_tools=[tool]))
    assert isinstance(first, JSONRPCSuccessResponse)
    assert any(t.name == "ide_only_tool" for t in toolset.tools)

    second = await server._handle_initialize(_init_msg(external_tools=None))
    assert isinstance(second, JSONRPCSuccessResponse)
    assert not any(t.name == "ide_only_tool" for t in toolset.tools)
