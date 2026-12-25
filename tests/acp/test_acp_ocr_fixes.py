"""OCR regression tests for ACP server model switching and terminal errors."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import acp
import pytest

from kimo_cli.acp.convert import tool_result_to_acp_content
from kimo_cli.acp.server import ACPServer, _ModelIDConv
from kimo_cli.acp.session import _TurnState
from kimo_cli.acp.tools import HideOutputDisplayBlock, Terminal
from kimo_cli.config import LLMModel
from kimo_cli.tools.shell import Params as ShellParams
from kimo_cli.tools.shell import Shell

pytestmark = pytest.mark.asyncio


def _model_server() -> tuple[ACPServer, SimpleNamespace, SimpleNamespace]:
    server = ACPServer()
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
    acp_session = SimpleNamespace(id="session", cli=cli, _turn_state=None)
    server.sessions["session"] = (acp_session, _ModelIDConv("old", False))  # type: ignore[assignment]
    return server, runtime, config


async def test_set_session_model_rejected_while_turn_in_progress() -> None:
    server, runtime, config = _model_server()
    old_llm = runtime.llm
    acp_session = server.sessions["session"][0]
    acp_session._turn_state = _TurnState()  # type: ignore[attr-defined]

    with (
        patch("kimo_cli.acp.server.create_llm") as create_llm,
        pytest.raises(acp.RequestError) as exc_info,
    ):
        await server.set_session_model("new", "session")

    assert "in progress" in str(exc_info.value.data)
    create_llm.assert_not_called()
    assert runtime.llm is old_llm
    assert server.sessions["session"][1] == _ModelIDConv("old", False)
    assert config.default_model == "old"


async def test_set_session_model_allowed_after_turn_finishes() -> None:
    server, runtime, _ = _model_server()
    new_llm = object()

    with (
        patch("kimo_cli.acp.server.create_llm", return_value=new_llm),
        patch("kimo_cli.acp.server.load_config"),
        patch("kimo_cli.acp.server.save_config"),
    ):
        await server.set_session_model("new", "session")

    assert runtime.llm is new_llm
    assert server.sessions["session"][1] == _ModelIDConv("new", False)


async def test_terminal_empty_command_error_is_visible_in_acp_content() -> None:
    shell = Mock(spec=Shell)
    shell.name = "Shell"
    shell.description = "Run commands"
    shell.params = ShellParams
    conn = Mock()
    approval = Mock()
    approval.request = AsyncMock()
    terminal = Terminal(shell, conn, "session", approval)  # type: ignore[arg-type]

    result = await terminal(ShellParams(command="", run_in_background=False, description=""))

    assert result.is_error is True
    assert not any(isinstance(b, HideOutputDisplayBlock) for b in result.display)
    contents = tool_result_to_acp_content(result)
    assert contents, "empty-command failure must not be hidden from ACP clients"
    texts = [getattr(c.content, "text", "") for c in contents]
    assert any("Empty command" in t or "empty" in t.lower() for t in texts)
    approval.request.assert_not_called()
