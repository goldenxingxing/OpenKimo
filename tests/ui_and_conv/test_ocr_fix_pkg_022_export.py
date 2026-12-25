"""Regression tests for OCR fix pkg_022: utils/export.py."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from kaos.path import KaosPath
from kosong.message import Message
from kosong.tooling import ToolCall

from kimo_cli.utils import export as export_mod
from kimo_cli.utils.export import (
    _stringify_tool_calls,
    perform_export,
    perform_import,
    resolve_import_source,
)


def _tc(call_id: str, name: str, arguments: str | None) -> ToolCall:
    return ToolCall(id=call_id, function=ToolCall.FunctionBody(name=name, arguments=arguments))


def _context(*, token_count: int, pending_aware: int | None = None) -> AsyncMock:
    ctx = AsyncMock()
    ctx.token_count = token_count
    if pending_aware is None:
        del ctx.token_count_with_pending
    else:
        ctx.token_count_with_pending = pending_aware
    return ctx


# ---- C1166: exported tool calls carry their call id ----


def test_stringify_tool_calls_includes_call_id() -> None:
    text = _stringify_tool_calls([_tc("call-abc", "bash", '{"command": "ls"}')])
    assert "Tool Call: bash(" in text
    assert "call-abc" in text


# ---- C1165: an unreadable export path returns an error string ----


async def test_perform_export_reports_unreadable_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "exports" / "out.md"

    def _denied(self: Path) -> bool:
        raise PermissionError("permission denied")

    monkeypatch.setattr(Path, "is_dir", _denied)
    result = await perform_export(
        history=[Message(role="user", content=[{"type": "text", "text": "hi"}])],
        session_id="12345678-abcd",
        work_dir=str(tmp_path),
        token_count=1,
        args=str(target),
        default_dir=tmp_path,
    )
    assert isinstance(result, str)
    assert "Failed" in result


# ---- C1164: an over-long import path is treated as "not a file" ----


async def test_overlong_import_path_does_not_raise(tmp_path: Path) -> None:
    target = "a" * 300
    result = await resolve_import_source(
        target=target,
        current_session_id="current",
        work_dir=KaosPath.unsafe_from_local_path(tmp_path),
    )
    assert isinstance(result, str)
    assert "not a valid" in result


# ---- C1163: the import budget counts pending tokens ----


async def test_import_budget_counts_pending_tokens(tmp_path: Path) -> None:
    source = tmp_path / "small.md"
    source.write_text("small context", encoding="utf-8")
    ctx = _context(token_count=10, pending_aware=4000)
    result = await perform_import(
        target=str(source),
        current_session_id="curr-id",
        work_dir=KaosPath.unsafe_from_local_path(tmp_path),
        context=ctx,
        max_context_size=2000,
    )
    assert isinstance(result, str)
    assert "too large" in result
    ctx.append_message.assert_not_awaited()


# ---- C2080: a failed context write is reported, not raised ----


async def test_import_reports_append_failure(tmp_path: Path) -> None:
    source = tmp_path / "small.md"
    source.write_text("small context", encoding="utf-8")
    ctx = _context(token_count=0)
    ctx.append_message.side_effect = OSError("disk full")
    result = await perform_import(
        target=str(source),
        current_session_id="curr-id",
        work_dir=KaosPath.unsafe_from_local_path(tmp_path),
        context=ctx,
        max_context_size=1_000_000,
    )
    assert isinstance(result, str)
    assert "disk full" in result
    ctx.update_token_count.assert_not_awaited()


def test_export_module_exports_expected_symbols() -> None:
    assert export_mod._stringify_tool_calls is _stringify_tool_calls
