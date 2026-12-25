"""Regression tests for OCR fix package pkg_008 (ACP session lifecycle)."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import acp
import pytest
from kosong.message import ToolCall
from kosong.tooling import ToolOk, ToolResult

from kimo_cli.acp.session import ACPSession, _TurnState
from kimo_cli.wire.types import TextPart, ToolCallPart

pytestmark = pytest.mark.asyncio


def _tool_call(tool_id: str = "c1", name: str = "Shell") -> ToolCall:
    return ToolCall(id=tool_id, function=ToolCall.FunctionBody(name=name, arguments="{}"))


def _tool_result(tool_id: str) -> ToolResult:
    return ToolResult(
        tool_call_id=tool_id,
        return_value=ToolOk(output="ok", brief="ok"),
    )


def _conn() -> Mock:
    conn = Mock()
    conn.session_update = AsyncMock()
    return conn


def _session(conn: Mock, cli_run=None, close: AsyncMock | None = None) -> ACPSession:
    cli = SimpleNamespace(
        soul=None,
        run=cli_run or (lambda *_args, **_kwargs: _empty_async_gen()),
        close=close or AsyncMock(),
    )
    return ACPSession("session", cli, conn)  # type: ignore[arg-type]


async def _empty_async_gen() -> AsyncGenerator[object, None]:
    if False:
        yield None


def _updates(conn: Mock) -> list[object]:
    return [call.kwargs["update"] for call in conn.session_update.await_args_list]


# C0756: streamed arguments for an unknown tool_call_id must be dropped, not
# attributed to the most recent (unrelated) call.
async def test_unknown_tool_call_id_does_not_fall_back_to_last_call() -> None:
    conn = _conn()
    session = _session(conn)
    session._turn_state = _TurnState()
    await session._send_tool_call(_tool_call("known"))
    conn.session_update.reset_mock()

    await session._send_tool_call_part(ToolCallPart(tool_call_id="other", arguments_part='{"a":1}'))

    assert _updates(conn) == []
    state = session._turn_state.tool_calls["known"]
    assert state.args == "{}"


async def test_missing_tool_call_id_still_appends_to_last_call() -> None:
    conn = _conn()
    session = _session(conn)
    session._turn_state = _TurnState()
    await session._send_tool_call(_tool_call("known"))
    conn.session_update.reset_mock()

    await session._send_tool_call_part(ToolCallPart(tool_call_id="", arguments_part=""))

    updates = _updates(conn)
    assert updates == []


# C0757: an LLM tool call ID reused before the first result returns must not
# overwrite the first call's state; results resolve FIFO onto distinct ACP IDs.
async def test_reused_tool_call_id_keeps_both_states_until_results() -> None:
    conn = _conn()
    session = _session(conn)
    session._turn_state = _TurnState()
    await session._send_tool_call(_tool_call("dup"))
    await session._send_tool_call(_tool_call("dup"))

    starts = [u for u in _updates(conn) if isinstance(u, acp.schema.ToolCallStart)]
    assert len(starts) == 2
    assert starts[0].tool_call_id != starts[1].tool_call_id
    assert len(session._turn_state._active_tool_calls["dup"]) == 2

    conn.session_update.reset_mock()
    await session._send_tool_result(_tool_result("dup"))
    await session._send_tool_result(_tool_result("dup"))

    updates = _updates(conn)
    result_ids = [
        u.tool_call_id
        for u in updates
        if isinstance(u, acp.schema.ToolCallProgress) and u.status == "completed"
    ]
    assert result_ids == [starts[0].tool_call_id, starts[1].tool_call_id]


async def test_result_clears_last_tool_call_pointer() -> None:
    conn = _conn()
    session = _session(conn)
    session._turn_state = _TurnState()
    await session._send_tool_call(_tool_call("c1"))
    assert session._turn_state.last_tool_call is not None

    await session._send_tool_result(_tool_result("c1"))

    assert session._turn_state.last_tool_call is None
    assert session._turn_state.tool_calls == {}


# C0758: approvals raised by a background agent have no local tool-call state;
# they still have to be shown to the user instead of silently rejected.
async def test_background_agent_approval_is_prompted() -> None:
    conn = _conn()
    conn.request_permission = AsyncMock(
        return_value=acp.schema.RequestPermissionResponse(
            outcome=acp.schema.AllowedOutcome(outcome="selected", option_id="approve")
        )
    )
    session = _session(conn)
    session._turn_state = _TurnState()

    from kimo_cli.wire.types import ApprovalRequest

    request = ApprovalRequest(
        id="r1",
        tool_call_id="bg-tool-1",
        sender="agent",
        action="Shell",
        description="run rm -rf",
        source_kind="background_agent",
        source_id="task-1",
        subagent_type="coder",
    )
    await session._handle_approval_request(request)

    conn.request_permission.assert_awaited_once()
    assert request.resolved
    assert await request.wait() == "approve"


async def test_foreground_approval_without_state_still_rejects() -> None:
    conn = _conn()
    conn.request_permission = AsyncMock()
    session = _session(conn)
    session._turn_state = _TurnState()

    from kimo_cli.wire.types import ApprovalRequest

    request = ApprovalRequest(
        id="r2",
        tool_call_id="missing",
        sender="agent",
        action="Shell",
        description="run",
        source_kind="foreground_turn",
    )
    await session._handle_approval_request(request)

    conn.request_permission.assert_not_awaited()
    assert request.resolved
    assert await request.wait() == "reject"


# C0759: the cli.run generator must be closed even when the consumer is cancelled.
async def test_cancelled_prompt_closes_the_run_generator() -> None:
    closed = asyncio.Event()
    started = asyncio.Event()
    conn = _conn()

    async def _run(_user_input, _cancel_event) -> AsyncGenerator[object, None]:
        try:
            started.set()
            yield TextPart(text="hello")
            await asyncio.Event().wait()
        finally:
            closed.set()

    session = _session(conn, cli_run=_run)
    task = asyncio.create_task(session.prompt([]))  # type: ignore[arg-type]
    await asyncio.wait_for(started.wait(), timeout=2)
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    await asyncio.wait_for(closed.wait(), timeout=2)


# C1979: cancelling the turn while the user is deciding must resolve the request.
async def test_cancel_resolves_pending_permission_request() -> None:
    conn = _conn()
    pending: asyncio.Future[object] = asyncio.get_running_loop().create_future()

    async def _never_resolves(*_args, **_kwargs):
        return await pending

    conn.request_permission = AsyncMock(side_effect=_never_resolves)
    session = _session(conn)
    session._turn_state = _TurnState()
    await session._send_tool_call(_tool_call("c1"))

    from kimo_cli.wire.types import ApprovalRequest

    request = ApprovalRequest(
        id="r3",
        tool_call_id="c1",
        sender="agent",
        action="Shell",
        description="run",
        source_kind="foreground_turn",
    )
    handler = asyncio.create_task(session._handle_approval_request(request))
    await asyncio.sleep(0.05)
    session._turn_state.cancel_event.set()

    await asyncio.wait_for(handler, timeout=2)
    assert request.resolved
    assert await request.wait() == "reject"


# C1980: close() stops an in-flight prompt and only then releases the CLI.
async def test_close_cancels_inflight_prompt_before_closing_cli() -> None:
    order: list[str] = []
    started = asyncio.Event()
    conn = _conn()

    async def _run(_user_input, _cancel_event) -> AsyncGenerator[object, None]:
        try:
            started.set()
            yield TextPart(text="hello")
            await asyncio.Event().wait()
        finally:
            order.append("run_closed")

    async def _close() -> None:
        order.append("cli_closed")

    session = _session(conn, cli_run=_run, close=AsyncMock(side_effect=_close))
    task = asyncio.create_task(session.prompt([]))  # type: ignore[arg-type]
    await asyncio.wait_for(started.wait(), timeout=2)
    await asyncio.sleep(0)

    await asyncio.wait_for(session.close(), timeout=2)

    assert task.cancelled() or task.done()
    assert order == ["run_closed", "cli_closed"]

    with pytest.raises(acp.RequestError):
        await session.prompt([])  # type: ignore[arg-type]
