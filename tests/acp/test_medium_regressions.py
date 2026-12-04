from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import acp
import pytest
from kosong.message import ToolCall
from kosong.tooling import ToolError, ToolResult

from kimo_cli.acp.kaos import ACPKaos
from kimo_cli.acp.server import ACPServer, _ModelIDConv
from kimo_cli.acp.session import ACPSession
from kimo_cli.config import LLMModel
from kimo_cli.tools.display import TodoDisplayBlock
from kimo_cli.wire.types import StepBegin, TurnBegin, TurnEnd

pytestmark = pytest.mark.asyncio


def _text_kaos() -> tuple[ACPKaos, SimpleNamespace, SimpleNamespace]:
    client = SimpleNamespace(
        read_text_file=AsyncMock(return_value=SimpleNamespace(content="remote")),
        write_text_file=AsyncMock(),
    )
    fallback = SimpleNamespace(
        readtext=AsyncMock(return_value="local"),
        writetext=AsyncMock(return_value=7),
    )
    capabilities = SimpleNamespace(fs=SimpleNamespace(read_text_file=True, write_text_file=True))
    return ACPKaos(client, "session", capabilities, fallback), client, fallback  # type: ignore[arg-type]


@pytest.mark.parametrize(("encoding", "errors"), [("utf-8", "replace"), ("utf-16", "strict")])
async def test_non_acp_text_options_use_fallback(encoding: str, errors: str) -> None:
    kaos, client, fallback = _text_kaos()

    assert await kaos.readtext("file.txt", encoding=encoding, errors=errors) == "local"  # type: ignore[arg-type]
    assert await kaos.writetext("file.txt", "content", encoding=encoding, errors=errors) == 7  # type: ignore[arg-type]

    assert fallback.readtext.await_args.kwargs["encoding"] == encoding
    assert fallback.readtext.await_args.kwargs["errors"] == errors
    assert fallback.writetext.await_args.kwargs["encoding"] == encoding
    assert fallback.writetext.await_args.kwargs["errors"] == errors
    client.read_text_file.assert_not_awaited()
    client.write_text_file.assert_not_awaited()


async def test_utf8_strict_text_io_still_uses_acp() -> None:
    kaos, client, fallback = _text_kaos()

    assert await kaos.readtext("file.txt") == "remote"
    await kaos.writetext("file.txt", "content")

    client.read_text_file.assert_awaited_once()
    client.write_text_file.assert_awaited_once()
    fallback.readtext.assert_not_awaited()
    fallback.writetext.assert_not_awaited()


async def test_setup_cleanup_failure_preserves_original_error(tmp_path: Path) -> None:
    class _Toolset:
        pass

    cli = SimpleNamespace(
        soul=SimpleNamespace(
            runtime=SimpleNamespace(
                config=SimpleNamespace(default_model="model", default_thinking=False, models={}),
            ),
            agent=SimpleNamespace(toolset=_Toolset()),
        ),
        close=AsyncMock(),
    )
    server = ACPServer()
    server.conn = Mock()
    server.client_capabilities = acp.schema.ClientCapabilities()

    with (
        patch.object(ACPServer, "_check_token_usable", return_value=None),
        patch(
            "kimo_cli.acp.server.Session.find",
            AsyncMock(return_value=SimpleNamespace(id="session")),
        ),
        patch("kimo_cli.acp.server.KimoCLI.create", AsyncMock(return_value=cli)),
        patch("kimo_cli.acp.server.KimoToolset", _Toolset),
        patch("kimo_cli.acp.server.replace_tools", side_effect=RuntimeError("setup broke")),
        patch.object(ACPSession, "close", AsyncMock(side_effect=RuntimeError("close broke"))),
        pytest.raises(RuntimeError, match="setup broke"),
    ):
        await server.resume_session(str(tmp_path), "session")

    assert server.sessions == {}


@pytest.mark.parametrize(
    ("model_name", "model_id"),
    [("plain", "new,thinking"), ("always-thinking", "new")],
)
async def test_unadvertised_thinking_variant_changes_no_state(
    model_name: str, model_id: str
) -> None:
    old_model = LLMModel(provider="provider", model="old", max_context_size=1000)
    new_model = LLMModel(provider="provider", model=model_name, max_context_size=1000)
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
    old_llm = runtime.llm

    with (
        patch("kimo_cli.acp.server.create_llm") as create,
        patch("kimo_cli.acp.server.load_config") as load,
        patch("kimo_cli.acp.server.save_config") as save,
        pytest.raises(acp.RequestError),
    ):
        await server.set_session_model(model_id, "session")

    assert runtime.llm is old_llm
    assert server.sessions["session"][1] == _ModelIDConv("old", False)
    assert (config.default_model, config.default_thinking) == ("old", False)
    create.assert_not_called()
    load.assert_not_called()
    save.assert_not_called()


def _tool_call() -> ToolCall:
    return ToolCall(id="call", function=ToolCall.FunctionBody(name="Shell", arguments="{}"))


def _tool_result() -> ToolResult:
    return ToolResult(
        tool_call_id="call",
        return_value=ToolError(message="failed", brief="failed"),
    )


class _WireFile:
    path = Path("wire.jsonl")

    def __init__(self, messages: list[object]) -> None:
        self.messages = messages

    async def iter_records(self):
        for message in self.messages:
            yield SimpleNamespace(to_wire_message=lambda message=message: message)


def _updates(conn: Mock) -> list[object]:
    return [call.kwargs["update"] for call in conn.session_update.await_args_list]


async def test_reused_llm_tool_id_has_unique_acp_occurrences_and_results() -> None:
    wire_file = _WireFile(
        [
            TurnBegin(user_input="run"),
            StepBegin(n=1),
            _tool_call(),
            _tool_result(),
            StepBegin(n=2),
            _tool_call(),
            _tool_result(),
            TurnEnd(),
        ]
    )
    conn = Mock()
    conn.session_update = AsyncMock()
    session = ACPSession("session", SimpleNamespace(close=AsyncMock()), conn)  # type: ignore[arg-type]

    await session.replay_history(wire_file)  # type: ignore[arg-type]

    updates = _updates(conn)
    starts = [update for update in updates if isinstance(update, acp.schema.ToolCallStart)]
    results = [
        update
        for update in updates
        if isinstance(update, acp.schema.ToolCallProgress) and update.status == "failed"
    ]
    assert len(starts) == 2
    assert len(results) == 2
    assert starts[0].tool_call_id != starts[1].tool_call_id
    assert [result.tool_call_id for result in results] == [start.tool_call_id for start in starts]


async def test_empty_todo_sends_empty_agent_plan() -> None:
    conn = Mock()
    conn.session_update = AsyncMock()
    session = ACPSession("session", SimpleNamespace(close=AsyncMock()), conn)  # type: ignore[arg-type]

    await session._send_plan_update(TodoDisplayBlock(items=[]))

    update = conn.session_update.await_args.kwargs["update"]
    assert isinstance(update, acp.schema.AgentPlanUpdate)
    assert update.entries == []
