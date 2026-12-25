"""Regression tests for OCR fix package pkg_009 (kosong.__main__)."""

from __future__ import annotations

import asyncio
import os
import time
from pathlib import Path

import pytest

from kosong.__main__ import BashTool, BashToolParams, tool_result_to_message
from kosong.tooling import ToolError, ToolOk, ToolResult, ToolReturnValue


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


async def test_module_import_has_no_side_effects() -> None:
    """C0032: importing kosong.__main__ must not run main()/parse argv."""
    import importlib

    import kosong.__main__ as entry

    importlib.reload(entry)
    assert callable(entry.main)


async def test_timeout_kills_grandchildren_and_does_not_hang(tmp_path: Path) -> None:
    """C0591: timeout kills the whole process group, not just the direct child."""
    pid_file = tmp_path / "child.pid"
    tool = BashTool()
    tool.timeout = 0.3
    start = time.monotonic()
    result = await tool(
        BashToolParams(
            command=f"sh -c 'sleep 30 & echo $! > {pid_file}; wait'",
        )
    )
    elapsed = time.monotonic() - start
    assert result.is_error is True
    assert "timed out" in result.message
    assert elapsed < 5
    assert pid_file.exists()
    pid = int(pid_file.read_text().strip())
    await asyncio.sleep(0.2)
    assert not _alive(pid), "grandchild survived the timeout"


async def test_cancellation_kills_child(tmp_path: Path) -> None:
    """C0591: cancelling the tool task must not leave the child running."""
    pid_file = tmp_path / "child.pid"
    tool = BashTool()
    tool.timeout = 30
    task = asyncio.create_task(
        tool(BashToolParams(command=f"sh -c 'echo $$ > {pid_file}; sleep 30'"))
    )
    for _ in range(100):
        if pid_file.exists() and pid_file.read_text().strip():
            break
        await asyncio.sleep(0.05)
    pid = int(pid_file.read_text().strip())
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0.2)
    assert not _alive(pid), "child survived cancellation"


async def test_large_output_is_truncated() -> None:
    """C0592: output is capped and the truncation is reported to the model."""
    tool = BashTool()
    tool.max_output_bytes = 4096
    result = await tool(BashToolParams(command="sh -c 'head -c 2000000 /dev/zero | tr \"\\0\" a'"))
    assert result.is_error is False
    assert "truncated" in result.output
    assert len(result.output) < 10_000


async def test_non_utf8_output_is_replaced_not_raised() -> None:
    """C0593: invalid UTF-8 bytes must not discard output and exit code."""
    tool = BashTool()
    result = await tool(BashToolParams(command="sh -c 'printf \"\\377\\376 hi\"'"))
    assert result.is_error is False
    assert "hi" in result.output
    assert "\ufffd" in result.output


async def test_non_utf8_output_on_failure_keeps_exit_code() -> None:
    tool = BashTool()
    result = await tool(BashToolParams(command="sh -c 'printf \"\\377\"; exit 3'"))
    assert result.is_error is True
    assert "exit code 3" in result.message


def _result(rv: ToolReturnValue) -> ToolResult:
    return ToolResult(tool_call_id="call-1", return_value=rv)


def test_tool_result_to_message_keeps_error_message() -> None:
    """C1919: message/is_error must reach the model, not be dropped."""
    msg = tool_result_to_message(
        _result(
            ToolError(output="", message="Command timed out after 60.0 seconds", brief="timeout")
        )
    )
    assert "timed out" in msg.extract_text()
    assert "[error]" in msg.extract_text()

    msg = tool_result_to_message(
        _result(
            ToolError(
                output="partial out", message="Command failed with exit code 2", brief="failed"
            )
        )
    )
    assert "partial out" in msg.extract_text()
    assert "exit code 2" in msg.extract_text()

    msg = tool_result_to_message(_result(ToolOk(output="", message="nothing to report")))
    assert msg.extract_text() == "nothing to report"

    msg = tool_result_to_message(_result(ToolOk(output="ok")))
    assert msg.extract_text() == "ok"
