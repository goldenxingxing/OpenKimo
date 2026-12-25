"""C0761: ACP Terminal keeps runtime.shell_cwd in sync like the local Shell tool."""

from __future__ import annotations

import re
import shlex
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import acp
import pytest

from kimo_cli.acp.tools import Terminal
from kimo_cli.tools.shell import Params as ShellParams
from kimo_cli.tools.shell import Shell

pytestmark = pytest.mark.asyncio


class _Approval:
    async def request(self, *args: object, **kwargs: object) -> Mock:
        return Mock()


def _conn(sentinel_holder: list[str], new_cwd: Path) -> Mock:
    conn = Mock()

    async def create_terminal(**kwargs: object) -> SimpleNamespace:
        command = str(kwargs["command"])
        match = re.search(r"__KIMO_CWD_[0-9a-f]+__", command)
        assert match is not None, command
        sentinel_holder.append(match.group(0))
        return SimpleNamespace(terminal_id="t1")

    async def terminal_output(**kwargs: object) -> acp.schema.TerminalOutputResponse:
        sentinel = sentinel_holder[-1]
        return acp.schema.TerminalOutputResponse(
            output=f"hello\n\n{sentinel}{new_cwd}\n",
            truncated=False,
            exit_status=None,
        )

    conn.create_terminal = AsyncMock(side_effect=create_terminal)
    conn.session_update = AsyncMock()
    conn.wait_for_terminal_exit = AsyncMock(
        return_value=acp.schema.TerminalExitStatus(exit_code=0, signal=None)
    )
    conn.terminal_output = AsyncMock(side_effect=terminal_output)
    conn.kill_terminal = AsyncMock()
    conn.release_terminal = AsyncMock()
    return conn


async def test_acp_terminal_syncs_shell_cwd_with_sentinel(
    runtime, environment, tmp_path: Path
) -> None:
    start_dir = tmp_path / "start"
    new_dir = tmp_path / "nested"
    start_dir.mkdir()
    new_dir.mkdir()
    runtime.shell_cwd = str(start_dir)

    shell = Shell(_Approval(), environment, runtime)  # type: ignore[arg-type]
    sentinels: list[str] = []
    conn = _conn(sentinels, new_dir)

    with patch(
        "kimo_cli.acp.session.get_current_acp_tool_call_id_or_none", return_value="acp-tc-1"
    ):
        result = await Terminal(shell, conn, "sess", _Approval())(  # type: ignore[arg-type]
            ShellParams(command="cd ../nested", description="cd")
        )

    assert not result.is_error
    # Starting cwd is passed to the client and the command is wrapped like the
    # local Shell tool so the EXIT trap reports the shell's final $PWD.
    kwargs = conn.create_terminal.await_args.kwargs
    assert kwargs["cwd"] == str(start_dir)
    assert kwargs["command"].startswith(f"cd {shlex.quote(str(start_dir))} || exit 1\n")
    assert "trap 'printf" in kwargs["command"]
    assert "cd ../nested" in kwargs["command"]
    # The sentinel line is stripped from model-visible output and the new cwd
    # is recorded for the next call.
    assert runtime.shell_cwd == str(new_dir)
    assert sentinels and sentinels[0] not in result.message
