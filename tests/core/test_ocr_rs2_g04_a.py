"""Compaction must not run the dead pre-pass that built an unread history."""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from pathlib import Path
from typing import Self

import pytest
from kosong.chat_provider import StreamedMessagePart, ThinkingEffort
from kosong.message import Message, TextPart
from kosong.tooling import Tool

import kimo_cli.soul.kimosoul as kimosoul_module
from kimo_cli.llm import LLM
from kimo_cli.soul.agent import Runtime
from kimo_cli.soul.compaction import COMPACTION_OUTPUT_PREFIX, COMPACTION_SYSTEM_PROMPT
from kimo_cli.soul.toolset import KimoToolset
from kimo_cli.wire.types import CompactionEnd
from tests.core.test_kimosoul_repeat import _make_soul


class _Stream:
    def __init__(self, text: str) -> None:
        self._iter = self._parts(text)

    async def _parts(self, text: str) -> AsyncIterator[StreamedMessagePart]:
        yield TextPart(text=text)

    def __aiter__(self) -> Self:
        return self

    async def __anext__(self) -> StreamedMessagePart:
        return await self._iter.__anext__()

    @property
    def id(self) -> str | None:
        return None

    @property
    def usage(self) -> None:
        return None


class _SummaryProvider:
    name = "summary-provider"

    @property
    def model_name(self) -> str:
        return "summary-provider"

    @property
    def thinking_effort(self) -> ThinkingEffort | None:
        return None

    async def generate(
        self, system_prompt: str, tools: Sequence[Tool], history: Sequence[Message]
    ) -> _Stream:
        assert system_prompt == COMPACTION_SYSTEM_PROMPT
        return _Stream("condensed summary")

    def with_thinking(self, effort: ThinkingEffort) -> Self:
        return self


@pytest.mark.asyncio
async def test_compact_context_prepares_history_only_once(
    runtime: Runtime, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    llm = LLM(chat_provider=_SummaryProvider(), max_context_size=100_000, capabilities=set())
    soul = _make_soul(runtime, llm, KimoToolset(), tmp_path)
    sent: list[object] = []
    monkeypatch.setattr(kimosoul_module, "wire_send", sent.append)

    snapshots: list[int] = []

    def _count_snapshot(*_args: object) -> None:
        snapshots.append(1)
        return None

    monkeypatch.setattr(kimosoul_module, "build_active_task_snapshot", _count_snapshot)

    prepare_calls = 0
    original_prepare = soul._compaction.prepare

    def _counting_prepare(*args: object, **kwargs: object):
        nonlocal prepare_calls
        prepare_calls += 1
        return original_prepare(*args, **kwargs)

    monkeypatch.setattr(soul._compaction, "prepare", _counting_prepare)

    for role, text in (("user", "q1"), ("assistant", "a1"), ("user", "q2"), ("assistant", "a2")):
        await soul._context.append_message(Message(role=role, content=[TextPart(text=text)]))

    await soul.compact_context(manual=True)

    # Only SimpleCompaction.compact itself should call prepare; the removed
    # pre-pass used to run it (and build_active_task_snapshot) a second time.
    assert prepare_calls == 1
    assert len(snapshots) <= 1
    end_events = [e for e in sent if isinstance(e, CompactionEnd)]
    assert end_events and end_events[-1].success is True
    texts = [p.text for m in soul._context.history for p in m.content if isinstance(p, TextPart)]
    assert any(COMPACTION_OUTPUT_PREFIX in t for t in texts)
    assert "condensed summary" in texts
