"""OCR fix package pkg_029: kosong.step tool-future bookkeeping regressions.

- C0588: duplicate ToolCall ids get one future slot each (positional, not by id).
- C0589: a done callback queued before an abort must not fire on_tool_result.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Sequence
from typing import Any

import pytest

from kosong import step
from kosong.chat_provider import (
    ChatProviderError,
    FinishReason,
    StreamedMessage,
    StreamedMessagePart,
    ThinkingEffort,
    TokenUsage,
)
from kosong.message import Message, TextPart, ToolCall
from kosong.tooling import Tool, ToolOk, ToolResult, ToolResultFuture
from kosong.tooling.error import ToolNotFoundError
from kosong.tooling.simple import SimpleToolset


class _ScriptedStream(StreamedMessage):
    def __init__(self, parts: list[StreamedMessagePart], fail_after: bool = False) -> None:
        self._parts = list(parts)
        self._fail_after = fail_after
        self._index = 0

    def __aiter__(self) -> AsyncIterator[StreamedMessagePart]:
        return self

    async def __anext__(self) -> StreamedMessagePart:
        if self._index >= len(self._parts):
            if self._fail_after:
                self._fail_after = False
                raise ChatProviderError("stream broke after dispatching tools")
            raise StopAsyncIteration
        part = self._parts[self._index]
        self._index += 1
        return part

    @property
    def id(self) -> str:
        return "scripted"

    @property
    def usage(self) -> TokenUsage | None:
        return None

    @property
    def finish_reason(self) -> FinishReason | None:
        return None


class _ScriptedProvider:
    name = "scripted"

    def __init__(self, parts: list[StreamedMessagePart], *, fail_after: bool = False) -> None:
        self._parts = parts
        self._fail_after = fail_after

    @property
    def model_name(self) -> str:
        return "scripted"

    @property
    def thinking_effort(self) -> ThinkingEffort | None:
        return None

    async def generate(
        self, system_prompt: str, tools: Sequence[Tool], history: Sequence[Message]
    ) -> StreamedMessage:
        return _ScriptedStream(self._parts, fail_after=self._fail_after)

    def with_thinking(self, effort: ThinkingEffort) -> Any:
        return self


class _DeferredToolset:
    """Returns a pending future per call, to be resolved by the test."""

    def __init__(self) -> None:
        self.calls: list[ToolResultFuture] = []

    @property
    def tools(self) -> list[Tool]:
        return []

    def handle(self, tool_call: ToolCall) -> ToolResultFuture:
        loop = asyncio.get_running_loop()
        future: ToolResultFuture = loop.create_future()
        self.calls.append(future)
        return future


def _result(call_id: str, output: str) -> ToolResult:
    return ToolResult(tool_call_id=call_id, return_value=ToolOk(output=output))


def test_c0588_duplicate_tool_call_ids_keep_their_own_futures() -> None:
    first = ToolCall(
        id="dup",
        function=ToolCall.FunctionBody(name="first", arguments="{}"),
    )
    second = ToolCall(
        id="dup",
        function=ToolCall.FunctionBody(name="second", arguments="{}"),
    )
    toolset = _DeferredToolset()
    collected: list[ToolResult] = []

    async def run() -> list[ToolResult]:
        result = await step(
            _ScriptedProvider([first, second]),
            system_prompt="",
            toolset=toolset,
            history=[],
            on_tool_result=collected.append,
        )
        assert len(toolset.calls) == 2
        toolset.calls[0].set_result(_result("dup", "first"))
        toolset.calls[1].set_result(_result("dup", "second"))
        return await result.tool_results()

    tool_results = asyncio.run(run())
    outputs = [r.return_value.output for r in tool_results]  # type: ignore[attr-defined]
    assert outputs == ["first", "second"]
    assert [r.return_value.output for r in collected] == ["first", "second"]  # type: ignore[attr-defined]


def test_c0589_queued_done_callback_is_silent_after_abort() -> None:
    call = ToolCall(
        id="missing#1",
        function=ToolCall.FunctionBody(name="missing", arguments="{}"),
    )
    toolset = SimpleToolset([])
    collected: list[ToolResult] = []

    async def run() -> None:
        with pytest.raises(ChatProviderError):
            await step(
                # The trailing TextPart dispatches the pending tool call; the
                # stream then fails, all in the same tick of the event loop.
                _ScriptedProvider(
                    [TextPart(text="hi"), call, TextPart(text="after")],
                    fail_after=True,
                ),
                system_prompt="",
                toolset=toolset,
                history=[],
                on_tool_result=collected.append,
            )
        # Let any callback queued before the abort run.
        await asyncio.sleep(0)

    asyncio.run(run())

    assert collected == []


def test_c0589_abort_still_reports_a_normal_step() -> None:
    # Guard against the abort flag silencing callbacks on a successful step.
    call = ToolCall(
        id="missing#2",
        function=ToolCall.FunctionBody(name="missing", arguments="{}"),
    )
    collected: list[ToolResult] = []

    async def run() -> list[ToolResult]:
        result = await step(
            _ScriptedProvider([TextPart(text="hi"), call, TextPart(text="after")]),
            system_prompt="",
            toolset=SimpleToolset([]),
            history=[],
            on_tool_result=collected.append,
        )
        return await result.tool_results()

    results = asyncio.run(run())
    assert len(results) == 1
    assert isinstance(results[0].return_value, ToolNotFoundError)
    assert len(collected) == 1
