"""Regression tests for OCR fix package pkg_024: ACP terminal, skill usage, worker."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import acp
import pytest

from kimo_cli.acp.tools import Terminal
from kimo_cli.analytics import skill_usage as su
from kimo_cli.background import worker
from kimo_cli.tools.shell import Params as ShellParams


class _Shell:
    name = "Shell"
    description = "Run commands"
    params = ShellParams

    def preprocess_command(self, command: str) -> str:
        return command

    async def __call__(self, params: ShellParams) -> object:  # pragma: no cover
        raise AssertionError("foreground path only")


def _approval() -> Mock:
    approval = Mock()
    approval.request = AsyncMock(return_value=Mock())
    return approval


def _conn() -> Mock:
    conn = Mock()
    conn.create_terminal = AsyncMock(return_value=SimpleNamespace(terminal_id="t1"))
    conn.session_update = AsyncMock()
    conn.wait_for_terminal_exit = AsyncMock(
        return_value=acp.schema.TerminalExitStatus(exit_code=0, signal=None)
    )
    conn.terminal_output = AsyncMock(
        return_value=acp.schema.TerminalOutputResponse(output="", truncated=False, exit_status=None)
    )
    conn.kill_terminal = AsyncMock()
    conn.release_terminal = AsyncMock()
    return conn


async def _call(conn: Mock, **kwargs: object) -> object:
    with patch(
        "kimo_cli.acp.session.get_current_acp_tool_call_id_or_none", return_value="acp-tc-1"
    ):
        return await Terminal(_Shell(), conn, "sess", _approval())(  # type: ignore[arg-type]
            ShellParams(command="echo hi", description="echo", **kwargs)  # type: ignore[arg-type]
        )


async def test_c0760_failed_kill_is_not_reported_as_killed() -> None:
    conn = _conn()
    conn.wait_for_terminal_exit = AsyncMock(side_effect=TimeoutError)
    conn.kill_terminal = AsyncMock(side_effect=RuntimeError("connection dropped"))
    conn.terminal_output = AsyncMock(
        return_value=acp.schema.TerminalOutputResponse(output="", truncated=False, exit_status=None)
    )

    result = await _call(conn, timeout=1)

    assert result.is_error is True
    assert "killed" not in result.message.lower()
    assert "unconfirmed" in result.message.lower() or "not be confirmed" in result.message.lower()


async def test_c0760_confirmed_kill_still_reports_killed() -> None:
    conn = _conn()
    conn.wait_for_terminal_exit = AsyncMock(side_effect=TimeoutError)

    result = await _call(conn, timeout=1)

    assert result.is_error is True
    assert "Killed by timeout" in result.brief


async def test_c0762_missing_exit_code_is_not_success() -> None:
    conn = _conn()
    conn.wait_for_terminal_exit = AsyncMock(
        return_value=acp.schema.TerminalExitStatus(exit_code=None, signal=None)
    )

    result = await _call(conn)

    assert result.is_error is True
    assert "exit status" in result.message.lower() or "exit status" in result.brief.lower()


async def test_c1981_release_terminal_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    import kimo_cli.acp.tools as acp_tools

    monkeypatch.setattr(acp_tools, "_POST_TIMEOUT_RPC_SECONDS", 0.05)
    never = asyncio.Event()

    async def hang(**kwargs: object) -> object:
        await never.wait()
        raise AssertionError("unreachable")

    conn = _conn()
    conn.release_terminal = AsyncMock(side_effect=hang)

    result = await asyncio.wait_for(_call(conn), timeout=2)

    assert result.is_error is False
    conn.release_terminal.assert_awaited_once()


# --------------------------------------------------------------------------- #
# skill_usage
# --------------------------------------------------------------------------- #


def test_c0764_skill_md_at_skills_root_is_ignored() -> None:
    roots: set[tuple[str, ...]] = set()
    assert su.attribute_path("/home/u/.claude/skills/SKILL.md", roots) is None

    hit = su.attribute_path("/home/u/.claude/skills/pdf/SKILL.md", roots)
    assert hit == ("pdf", "skill_md")
    assert roots == {("/", "home", "u", ".claude", "skills")}


def test_c0765_resource_only_day_is_not_an_invocation() -> None:
    agg = su._Agg()
    agg.bump("resource", 100.0, day="2026-01-02")
    assert agg.clipped({"2026-01-02"}) is None

    agg.bump("read", 101.0, day="2026-01-02")
    clipped = agg.clipped({"2026-01-02"})
    assert clipped is not None
    assert clipped.total("read") == 1


# --------------------------------------------------------------------------- #
# background worker
# --------------------------------------------------------------------------- #


def test_c0082_closed_output_file_yields_no_fileno(tmp_path: Path) -> None:
    path = tmp_path / "out.log"
    handle = path.open("ab")
    assert worker._output_fileno(handle) == handle.fileno()
    handle.close()
    assert worker._output_fileno(handle) is None
    assert worker._output_fileno(None) is None


def test_c0797_heartbeat_skips_fallback_runtime_snapshot() -> None:
    assert worker._heartbeat_snapshot_missing(SimpleNamespace(child_pid=None)) is True
    assert worker._heartbeat_snapshot_missing(SimpleNamespace(child_pid=4242)) is False
