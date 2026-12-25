"""Regression tests for the OCR fix package pkg_024 (kosong generate + echo DSL)."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Sequence
from typing import Any

import pytest

from kosong import generate
from kosong.chat_provider import (
    APIEmptyResponseError,
    ChatProviderError,
    FinishReason,
    StreamedMessage,
    StreamedMessagePart,
    TokenUsage,
)
from kosong.chat_provider.echo.dsl import _parse_mapping, parse_echo_script
from kosong.chat_provider.mock import MockChatProvider
from kosong.message import ImageURLPart, Message, TextPart, ThinkPart, ToolCall, ToolCallPart
from kosong.tooling import Tool


def _call(call_id: str, arguments: str | None) -> ToolCall:
    return ToolCall(id=call_id, function=ToolCall.FunctionBody(name="f", arguments=arguments))


# --------------------------------------------------------------------------- #
# C0033: think + non-text content is not a think-only response
# --------------------------------------------------------------------------- #


def test_think_plus_image_is_not_treated_as_empty() -> None:
    provider = MockChatProvider(
        message_parts=[
            ThinkPart(think="..."),
            ImageURLPart(image_url=ImageURLPart.ImageURL(url="https://example.com/a.png")),
        ]
    )
    result = asyncio.run(generate(provider, system_prompt="", tools=[], history=[]))
    assert result.message.content[0] == ThinkPart(think="...")
    assert isinstance(result.message.content[1], ImageURLPart)


def test_think_with_only_whitespace_text_still_raises() -> None:
    provider = MockChatProvider(message_parts=[ThinkPart(think="..."), TextPart(text="  \n")])
    with pytest.raises(APIEmptyResponseError):
        asyncio.run(generate(provider, system_prompt="", tools=[], history=[]))


# --------------------------------------------------------------------------- #
# C0594: on_trace_id failure must still close the acquired stream
# --------------------------------------------------------------------------- #


class _ClosingStream:
    def __init__(self, parts: list[StreamedMessagePart]) -> None:
        self._parts = parts
        self._it = self._gen()
        self.id = "m1"
        self.usage: TokenUsage | None = None
        self.finish_reason: FinishReason | None = None
        self.trace_id = "trace-1"
        self.closed = 0

    async def _gen(self) -> AsyncIterator[StreamedMessagePart]:
        for part in self._parts:
            yield part

    def __aiter__(self) -> AsyncIterator[StreamedMessagePart]:
        return self._it

    async def aclose(self) -> None:
        self.closed += 1


class _ClosingProvider:
    name = "closing"
    model_name = "closing"
    thinking_effort = None

    def __init__(self, stream: _ClosingStream) -> None:
        self.stream = stream

    async def generate(
        self, system_prompt: str, tools: Sequence[Tool], history: Sequence[Message]
    ) -> StreamedMessage:
        return self.stream  # type: ignore[return-value]


def test_on_trace_id_failure_still_closes_stream() -> None:
    stream = _ClosingStream([TextPart(text="hi")])
    provider = _ClosingProvider(stream)

    async def boom(_trace_id: str | None) -> None:
        raise RuntimeError("trace cb boom")

    with pytest.raises(RuntimeError, match="trace cb boom"):
        asyncio.run(
            generate(provider, system_prompt="", tools=[], history=[], on_trace_id=boom)  # type: ignore[arg-type]
        )
    assert stream.closed == 1


# --------------------------------------------------------------------------- #
# C0595: dispatched tool calls are no longer merge targets
# --------------------------------------------------------------------------- #


def test_late_delta_does_not_mutate_dispatched_tool_call() -> None:
    provider = MockChatProvider(
        message_parts=[
            _call("c1", '{"a":1'),
            TextPart(text="interlude"),
            ToolCallPart(arguments_part="}", tool_call_id="c1"),
        ]
    )
    dispatched: list[str] = []

    async def on_tool_call(tool_call: ToolCall) -> None:
        dispatched.append(tool_call.function.arguments or "")

    result = asyncio.run(
        generate(
            provider,
            system_prompt="",
            tools=[],
            history=[],
            on_tool_call=on_tool_call,
        )
    )
    assert dispatched == ['{"a":1']
    assert result.message.tool_calls is not None
    assert result.message.tool_calls[0].function.arguments == '{"a":1'


# --------------------------------------------------------------------------- #
# C0596: length cutoff holds back the truncation victim, not the last header
# --------------------------------------------------------------------------- #


def test_length_cutoff_holds_back_the_active_tool_call() -> None:
    provider = MockChatProvider(
        message_parts=[
            _call("c1", '{"a":'),
            _call("c2", '{"b":2}'),
            ToolCallPart(arguments_part="1", tool_call_id="c1"),
        ],
        finish_reason="length",
    )
    dispatched: list[str] = []

    async def on_tool_call(tool_call: ToolCall) -> None:
        dispatched.append(tool_call.id)

    result = asyncio.run(
        generate(provider, system_prompt="", tools=[], history=[], on_tool_call=on_tool_call)
    )
    assert dispatched == ["c2"]
    assert [tc.id for tc in result.undispatched_tool_calls] == ["c1"]


# --------------------------------------------------------------------------- #
# C0606 / C0607 / C0608 / C0609: echo DSL shorthand parsing
# --------------------------------------------------------------------------- #


def _part(script: str) -> Any:
    parts, _, _ = parse_echo_script(script)
    return parts[0]


def test_shorthand_keeps_quoted_and_json_values_intact() -> None:
    mapping = _parse_mapping('a=1 b={"x": "y z"} c=2', context="tool_call")
    assert mapping == {"a": 1, "b": {"x": "y z"}, "c": 2}

    call = _part('tool_call: id=c1 name=f arguments="{\\"q\\":\\"a=1,b=2\\"}" extras={"k": "v w"}')
    assert isinstance(call, ToolCall)
    assert call.function.arguments == '{"q":"a=1,b=2"}'
    assert call.extras == {"k": "v w"}


def test_usage_rejects_unknown_keys_and_parses_reasoning_output() -> None:
    _, _, usage = parse_echo_script(
        'usage: {"input_other": 10, "output": 5, "reasoning_output": 3}'
    )
    assert usage is not None
    assert usage.reasoning_output == 3

    with pytest.raises(ChatProviderError):
        parse_echo_script('usage: {"input_other": 10, "output": 5, "input_ouput": 1}')

    with pytest.raises(ChatProviderError):
        parse_echo_script('usage: {"input_other": 10}')


def test_tool_call_rejects_bad_function_and_unknown_keys() -> None:
    with pytest.raises(ChatProviderError):
        parse_echo_script('tool_call: {"id": "c1", "name": "f", "function": "nope"}')

    with pytest.raises(ChatProviderError):
        parse_echo_script('tool_call: id=c1 name=f functon={"arguments": "{}"}')

    with pytest.raises(ChatProviderError):
        parse_echo_script('tool_call: {"id": "c1", "name": "f", "function": {"nmae": "f"}}')


def test_quoted_text_payload_decodes_json_escapes() -> None:
    assert _part('text: "say \\"hi\\""').text == 'say "hi"'
    assert _part('text: "line1\\nline2"').text == "line1\nline2"
    assert _part('think: "a \\"b\\" c"').think == 'a "b" c'
    assert _part("text: plain").text == "plain"
