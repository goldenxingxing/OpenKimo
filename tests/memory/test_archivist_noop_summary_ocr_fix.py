"""Regression: summary_from_compaction_result must not treat no-op raw history as summary."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from kosong.message import Message

from kimo_cli.memory.archivist import (
    archive_on_session_end,
    summary_from_compaction_result,
)
from kimo_cli.soul.compaction import COMPACTION_OUTPUT_PREFIX, CompactionResult
from kimo_cli.wire.types import TextPart


def _msg(role: str, text: str) -> Message:
    return Message(role=role, content=[TextPart(text=text)])


def test_noop_compaction_returns_empty_not_first_user_message() -> None:
    raw = [_msg("user", "first question"), _msg("assistant", "first answer")]
    result = CompactionResult(messages=raw, usage=None, trace_id=None)
    assert summary_from_compaction_result(result) == ""


def test_real_compaction_extracts_summary_text() -> None:
    marker = f"<system>{COMPACTION_OUTPUT_PREFIX}</system>"
    summary_msg = Message(
        role="user",
        content=[TextPart(text=marker), TextPart(text="Condensed summary body")],
    )
    result = CompactionResult(messages=[summary_msg], usage=None, trace_id=None)
    assert "Condensed summary body" in summary_from_compaction_result(result)


@pytest.mark.asyncio
async def test_archive_on_session_end_noop_falls_back_to_raw_tail_summary() -> None:
    history = [
        _msg("user", "q1"),
        _msg("assistant", "a1"),
        _msg("user", "q2"),
        _msg("assistant", "a2 tail"),
    ]
    soul = SimpleNamespace(
        context=SimpleNamespace(history=history),
        runtime=SimpleNamespace(llm=object()),
    )
    noop = CompactionResult(messages=history, usage=None, trace_id=None)
    with (
        patch("kimo_cli.memory.archivist.SimpleCompaction") as comp_cls,
        patch("kimo_cli.memory.archivist._archive", new_callable=AsyncMock) as archive_mock,
    ):
        comp_cls.return_value.compact = AsyncMock(return_value=noop)
        await archive_on_session_end(soul)

    archive_mock.assert_awaited_once()
    text = archive_mock.await_args.args[1]
    assert "a2 tail" in text and "q2" in text
