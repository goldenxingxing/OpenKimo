"""A prompt that cannot interrupt the running turn is answered PROMPT_NOT_NOW.

Not INVALID_STATE: that code means "this request is wrong for the current
state", and the client turns it into a user-visible error and a local requeue.
PROMPT_NOT_NOW means "hold it and run it after this turn" — the runner keeps
the line and re-dispatches it on the idle edge, so nothing depends on the
browser tab staying open.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from kosong.tooling.empty import EmptyToolset

from kimo_cli.soul.agent import Agent, Runtime
from kimo_cli.soul.context import Context
from kimo_cli.soul.kimosoul import KimoSoul
from kimo_cli.wire.jsonrpc import (
    ErrorCodes,
    JSONRPCErrorResponse,
    JSONRPCPromptMessage,
)
from kimo_cli.wire.server import WireServer


def _make_soul(runtime: Runtime, tmp_path: Path) -> KimoSoul:
    agent = Agent(
        name="Prompt Not Now Agent",
        system_prompt="Test prompt.",
        toolset=EmptyToolset(),
        runtime=runtime,
    )
    return KimoSoul(agent, context=Context(file_backend=tmp_path / "history.jsonl"))


@pytest.mark.asyncio
async def test_a_prompt_that_cannot_interrupt_is_not_now(runtime: Runtime, tmp_path: Path) -> None:
    server = WireServer(_make_soul(runtime, tmp_path))
    server._cancel_event = asyncio.Event()  # i.e. a turn is running
    server._waiting_on_background = lambda: False  # type: ignore[method-assign]

    response = await server._handle_prompt(
        JSONRPCPromptMessage(id="p1", params=JSONRPCPromptMessage.Params(user_input="hello"))
    )

    assert isinstance(response, JSONRPCErrorResponse)
    assert response.error.code == ErrorCodes.PROMPT_NOT_NOW
    assert response.error.code != ErrorCodes.INVALID_STATE
    assert "busy" in response.error.message.lower()
