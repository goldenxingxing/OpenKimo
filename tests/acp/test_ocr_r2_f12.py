"""Regression tests for F12 ACP fixes (R40, R41, R42, R43, R44)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

import acp
import pytest
from kosong.tooling import ToolReturnValue

from kimo_cli.acp.server import ACPServer, _ModelIDConv
from kimo_cli.acp.session import ACPSession, _TurnState
from kimo_cli.acp.tools import Terminal
from kimo_cli.config import LLMModel
from kimo_cli.tools.shell import Params as ShellParams
from kimo_cli.tools.utils import ToolResultBuilder
from kimo_cli.wire.types import ToolCall, ToolCallPart

pytestmark = pytest.mark.asyncio


def _fake_cli_for_setup() -> SimpleNamespace:
    config = SimpleNamespace(default_model="m", default_thinking=False, models={}, providers={})
    return SimpleNamespace(
        soul=SimpleNamespace(
            runtime=SimpleNamespace(
                config=config,
                session=SimpleNamespace(wire_file=Path("wire.jsonl")),
            ),
            agent=SimpleNamespace(toolset=object()),
        ),
        close=AsyncMock(),
    )


@pytest.mark.parametrize("mode", ["load", "resume"])
async def test_session_not_visible_until_replay_completes(tmp_path: Path, mode: str) -> None:
    """R40: prompt/cancel must not reach a session while replay_history is still running."""
    server = ACPServer()
    server.conn = Mock()
    server.client_capabilities = acp.schema.ClientCapabilities()

    replay_started = asyncio.Event()
    release_replay = asyncio.Event()

    async def slow_replay(self: ACPSession, wire_file: object) -> None:
        self._turn_state = _TurnState()
        replay_started.set()
        await release_replay.wait()
        self._turn_state = None

    with (
        patch.object(ACPServer, "_check_token_usable", return_value=None),
        patch(
            "kimo_cli.acp.server.Session.find",
            AsyncMock(return_value=SimpleNamespace(id="sess")),
        ),
        patch("kimo_cli.acp.server.KimoCLI.create", AsyncMock(return_value=_fake_cli_for_setup())),
        patch.object(ACPSession, "replay_history", slow_replay),
    ):
        if mode == "load":
            task = asyncio.create_task(server.load_session(str(tmp_path), "sess"))
        else:
            task = asyncio.create_task(server.resume_session(str(tmp_path), "sess"))

        await asyncio.wait_for(replay_started.wait(), timeout=2)
        assert "sess" not in server.sessions

        with pytest.raises(acp.RequestError):
            await server.prompt([], session_id="sess")
        with pytest.raises(acp.RequestError):
            await server.cancel(session_id="sess")

        release_replay.set()
        await asyncio.wait_for(task, timeout=2)

    assert "sess" in server.sessions
    await server.sessions["sess"][0].close()


@pytest.mark.parametrize("mode", ["load", "resume"])
async def test_failed_replay_never_registers_session(tmp_path: Path, mode: str) -> None:
    """R40: a replay failure closes the session and leaves no registry entry."""
    server = ACPServer()
    server.conn = Mock()
    server.client_capabilities = acp.schema.ClientCapabilities()

    async def bad_replay(self: ACPSession, wire_file: object) -> None:
        raise RuntimeError("replay failed")

    with (
        patch.object(ACPServer, "_check_token_usable", return_value=None),
        patch(
            "kimo_cli.acp.server.Session.find",
            AsyncMock(return_value=SimpleNamespace(id="sess")),
        ),
        patch("kimo_cli.acp.server.KimoCLI.create", AsyncMock(return_value=_fake_cli_for_setup())),
        patch.object(ACPSession, "replay_history", bad_replay),
    ):
        if mode == "load":
            with pytest.raises(RuntimeError, match="replay failed"):
                await server.load_session(str(tmp_path), "sess")
        else:
            with pytest.raises(RuntimeError, match="replay failed"):
                await server.resume_session(str(tmp_path), "sess")

    assert "sess" not in server.sessions


def _model_server() -> tuple[ACPServer, SimpleNamespace, SimpleNamespace]:
    server = ACPServer()
    old_model = LLMModel(provider="provider", model="old", max_context_size=1000)
    new_model = LLMModel(provider="provider", model="new", max_context_size=1000)
    config = SimpleNamespace(
        models={"old": old_model, "new": new_model},
        providers={"provider": object()},
        default_model="old",
        default_thinking=False,
        is_from_default_location=True,
    )
    old_llm = object()
    runtime = SimpleNamespace(config=config, llm=old_llm, oauth=None)
    cli = SimpleNamespace(soul=SimpleNamespace(runtime=runtime))
    acp_session = SimpleNamespace(id="session", cli=cli, _turn_state=None)
    server.sessions["session"] = (acp_session, _ModelIDConv("old", False))  # type: ignore[assignment]
    return server, runtime, config


async def test_save_config_failure_keeps_old_model_and_allows_retry() -> None:
    """R41: failed persistence must not commit the in-memory switch or block retry."""
    server, runtime, config = _model_server()
    old_llm = runtime.llm
    new_llm = object()
    fresh = SimpleNamespace(default_model="old", default_thinking=False)
    attempts = 0

    def flaky_save(cfg: object) -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise OSError("disk full")

    with (
        patch("kimo_cli.acp.server.create_llm", return_value=new_llm),
        patch("kimo_cli.acp.server.load_config", return_value=fresh),
        patch("kimo_cli.acp.server.save_config", side_effect=flaky_save),
    ):
        with pytest.raises(OSError, match="disk full"):
            await server.set_session_model("new", "session")

        assert runtime.llm is old_llm
        assert server.sessions["session"][1] == _ModelIDConv("old", False)
        assert (config.default_model, config.default_thinking) == ("old", False)

        # Retrying the exact same model_id must not hit the no-op early return.
        await server.set_session_model("new", "session")

    assert attempts == 2
    assert runtime.llm is new_llm
    assert (config.default_model, config.default_thinking) == ("new", False)


def _bare_session(conn: Any) -> ACPSession:
    session = object.__new__(ACPSession)
    session._id = "sess"
    session._conn = conn
    session._turn_state = _TurnState()
    return session


def _tool_call(call_id: str) -> ToolCall:
    return ToolCall(id=call_id, function=ToolCall.FunctionBody(name="Shell", arguments=""))


async def test_tool_call_parts_route_by_tool_call_id_for_parallel_calls() -> None:
    """R42: interleaved ToolCallPart deltas must go to the matching tool call."""
    conn = Mock()
    conn.session_update = AsyncMock()
    session = _bare_session(conn)

    await session._send_tool_call(_tool_call("c1"))
    await session._send_tool_call(_tool_call("c2"))

    state1 = session._turn_state.tool_calls["c1"]  # type: ignore[union-attr]
    state2 = session._turn_state.tool_calls["c2"]  # type: ignore[union-attr]

    await session._send_tool_call_part(ToolCallPart(arguments_part='{"cmd":"', tool_call_id="c1"))
    await session._send_tool_call_part(ToolCallPart(arguments_part='{"path":"', tool_call_id="c2"))
    await session._send_tool_call_part(ToolCallPart(arguments_part='ls"}', tool_call_id="c1"))

    assert state1.args == '{"cmd":"ls"}'
    assert state2.args == '{"path":"'

    updates = [
        call.kwargs["update"]
        for call in conn.session_update.await_args_list
        if isinstance(call.kwargs["update"], acp.schema.ToolCallProgress)
    ]
    assert [u.tool_call_id for u in updates] == [
        state1.acp_tool_call_id,
        state2.acp_tool_call_id,
        state1.acp_tool_call_id,
    ]

    # Missing tool_call_id still falls back to last_tool_call (c2).
    await session._send_tool_call_part(ToolCallPart(arguments_part="x", tool_call_id=None))
    assert state2.args == '{"path":"x'


class _TerminalShell:
    name = "Shell"
    description = "Run commands"
    params = ShellParams

    def preprocess_command(self, command: str) -> str:
        return command

    async def __call__(self, params: ShellParams) -> ToolReturnValue:  # pragma: no cover
        raise AssertionError("foreground path only")


def _terminal_conn() -> Mock:
    conn = Mock()
    conn.create_terminal = AsyncMock(return_value=SimpleNamespace(terminal_id="t1"))
    conn.session_update = AsyncMock()
    conn.wait_for_terminal_exit = AsyncMock(
        return_value=acp.schema.TerminalExitStatus(exit_code=0, signal=None)
    )
    conn.terminal_output = AsyncMock(
        return_value=acp.schema.TerminalOutputResponse(
            output="你好", truncated=False, exit_status=None
        )
    )
    conn.kill_terminal = AsyncMock()
    conn.release_terminal = AsyncMock()
    return conn


async def test_create_terminal_byte_limit_covers_full_char_budget() -> None:
    """R43: output_byte_limit is bytes, so budget max_chars * 4 UTF-8 bytes."""
    conn = _terminal_conn()
    approval = Mock()
    approval.request = AsyncMock(return_value=Mock())

    with patch(
        "kimo_cli.acp.session.get_current_acp_tool_call_id_or_none", return_value="acp-tc-1"
    ):
        result = await Terminal(_TerminalShell(), conn, "sess", approval)(  # type: ignore[arg-type]
            ShellParams(command="echo 你好", description="echo")
        )

    assert not result.is_error
    expected_limit = ToolResultBuilder().max_chars * 4
    assert conn.create_terminal.await_args.kwargs["output_byte_limit"] == expected_limit


async def test_stalled_kill_and_output_do_not_hang_timeout_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R44: post-timeout kill_terminal and terminal_output are bounded by a timeout."""
    import kimo_cli.acp.tools as acp_tools

    monkeypatch.setattr(acp_tools, "_POST_TIMEOUT_RPC_SECONDS", 0.05)
    never = asyncio.Event()

    async def hang_forever(**kwargs: Any) -> Any:
        await never.wait()
        raise AssertionError("unreachable")

    conn = _terminal_conn()
    conn.wait_for_terminal_exit = AsyncMock(side_effect=hang_forever)
    conn.kill_terminal = AsyncMock(side_effect=hang_forever)
    conn.terminal_output = AsyncMock(side_effect=hang_forever)

    approval = Mock()
    approval.request = AsyncMock(return_value=Mock())

    with patch(
        "kimo_cli.acp.session.get_current_acp_tool_call_id_or_none", return_value="acp-tc-1"
    ):
        result = await asyncio.wait_for(
            Terminal(_TerminalShell(), conn, "sess", approval)(  # type: ignore[arg-type]
                ShellParams(command="sleep 100", timeout=1, description="sleep")
            ),
            timeout=5,
        )

    assert result.is_error
    assert "timeout" in result.message.lower()
    conn.release_terminal.assert_awaited_once()
