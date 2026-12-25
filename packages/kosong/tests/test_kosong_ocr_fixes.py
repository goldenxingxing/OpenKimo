"""Regressions for OCR W06 findings: C02, M009 and root-pointer $ref deref."""

import asyncio
from typing import Any

import httpx
import pytest
from openai.types.chat import ChatCompletionChunk

from kosong import generate
from kosong.chat_provider import (
    APIConnectionError,
    APIStatusError,
    APITimeoutError,
    ChatProviderError,
)
from kosong.chat_provider.mock import MockChatProvider
from kosong.contrib.chat_provider import google_genai as google_genai_module
from kosong.contrib.chat_provider.google_genai import GoogleGenAI
from kosong.contrib.chat_provider.openai_legacy import (
    OpenAILegacyStreamedMessage,
)
from kosong.message import ImageURLPart, Message, ToolCall, ToolCallPart
from kosong.utils.jsonschema import deref_json_schema


def _tool_call(call_id: str, name: str = "do_thing", arguments: str | None = "") -> ToolCall:
    return ToolCall(
        id=call_id,
        function=ToolCall.FunctionBody(name=name, arguments=arguments),
    )


# ---------------------------------------------------------------------------
# C02: tool-call merging must respect tool_call_id (and interleaved streams)
# ---------------------------------------------------------------------------


def test_tool_call_merge_in_place_rejects_other_tool_call_id() -> None:
    tc = _tool_call("call_1", arguments='{"a":')
    assert tc.merge_in_place(ToolCallPart(arguments_part="2}", tool_call_id="call_2")) is False
    assert tc.function.arguments == '{"a":'

    assert tc.merge_in_place(ToolCallPart(arguments_part="1}", tool_call_id="call_1")) is True
    assert tc.function.arguments == '{"a":1}'

    # Untagged deltas remain mergeable for sequential providers (e.g. echo).
    assert tc.merge_in_place(ToolCallPart(arguments_part=None)) is True


def test_tool_call_part_merge_in_place_rejects_other_tool_call_id() -> None:
    part = ToolCallPart(arguments_part="{", tool_call_id="call_1")
    assert part.merge_in_place(ToolCallPart(arguments_part="x", tool_call_id="call_2")) is False
    assert part.arguments_part == "{"

    assert part.merge_in_place(ToolCallPart(arguments_part="1}", tool_call_id="call_1")) is True
    assert part.arguments_part == "{1}"


def test_generate_merges_interleaved_tool_call_deltas_by_tool_call_id() -> None:
    parts = [
        # Parallel tool-call headers arriving together (like one OpenAI chunk).
        _tool_call("call_1", arguments='{"a":'),
        _tool_call("call_2", arguments='{"x":'),
        # Interleaved argument deltas across chunks.
        ToolCallPart(arguments_part="10", tool_call_id="call_2"),
        ToolCallPart(arguments_part="1", tool_call_id="call_1"),
        ToolCallPart(arguments_part="0", tool_call_id="call_2"),
        ToolCallPart(arguments_part=",", tool_call_id="call_1"),
        ToolCallPart(arguments_part=' "b": 2}', tool_call_id="call_1"),
        ToolCallPart(arguments_part="}", tool_call_id="call_2"),
    ]
    dispatched: list[ToolCall] = []

    async def on_tool_call(tool_call: ToolCall) -> None:
        dispatched.append(tool_call.model_copy(deep=True))

    result = asyncio.run(
        generate(
            MockChatProvider(parts),
            "",
            [],
            [],
            on_tool_call=on_tool_call,
        )
    )

    tool_calls = result.message.tool_calls or []
    assert [tc.id for tc in tool_calls] == ["call_1", "call_2"]
    assert tool_calls[0].function.arguments == '{"a":1, "b": 2}'
    assert tool_calls[1].function.arguments == '{"x":100}'
    assert dispatched == tool_calls


def test_generate_length_cutoff_keeps_only_trailing_interleaved_call_undispatched() -> None:
    parts = [
        _tool_call("call_1", arguments='{"a":'),
        _tool_call("call_2", arguments='{"x":'),
        ToolCallPart(arguments_part="1}", tool_call_id="call_1"),
        ToolCallPart(arguments_part="2", tool_call_id="call_2"),
    ]
    dispatched: list[str] = []

    async def on_tool_call(tool_call: ToolCall) -> None:
        dispatched.append(tool_call.id)

    result = asyncio.run(
        generate(
            MockChatProvider(parts, finish_reason="length"),
            "",
            [],
            [],
            on_tool_call=on_tool_call,
        )
    )

    assert dispatched == ["call_1"]
    assert [tc.id for tc in result.undispatched_tool_calls] == ["call_2"]
    assert [tc.id for tc in result.message.tool_calls or []] == ["call_1", "call_2"]


def _chat_chunk(tool_calls: list[dict[str, Any]]) -> ChatCompletionChunk:
    return ChatCompletionChunk.model_validate(
        {
            "id": "chatcmpl-test",
            "object": "chat.completion.chunk",
            "created": 1,
            "model": "gpt-4o",
            "choices": [{"index": 0, "delta": {"tool_calls": tool_calls}, "finish_reason": None}],
        }
    )


def test_generate_with_real_openai_legacy_interleaved_index_chunks() -> None:
    """OpenAI legacy routes index 0/1 deltas by tool_call_id; generate must keep them apart."""
    chunks = [
        _chat_chunk(
            [
                {
                    "index": 0,
                    "id": "call_first",
                    "type": "function",
                    "function": {"name": "alpha", "arguments": '{"a":'},
                },
                {
                    "index": 1,
                    "id": "call_second",
                    "type": "function",
                    "function": {"name": "beta", "arguments": '{"x":'},
                },
            ]
        ),
        _chat_chunk(
            [
                {"index": 1, "function": {"arguments": "42}"}},
                {"index": 0, "function": {"arguments": "7}"}},
            ]
        ),
    ]

    async def _chunks():
        for chunk in chunks:
            yield chunk

    class _LegacyStreamProvider(MockChatProvider):
        async def generate(self, *args: Any, **kwargs: Any) -> OpenAILegacyStreamedMessage:
            stream = OpenAILegacyStreamedMessage(_chunks(), None)
            stream._finish_reason = "tool_calls"
            return stream

    result = asyncio.run(generate(_LegacyStreamProvider([]), "", [], []))
    tool_calls = result.message.tool_calls or []
    assert [(tc.id, tc.function.name, tc.function.arguments) for tc in tool_calls] == [
        ("call_first", "alpha", '{"a":7}'),
        ("call_second", "beta", '{"x":42}'),
    ]


def test_generate_keeps_untagged_sequential_tool_parts_working() -> None:
    parts = [
        _tool_call("t1", arguments=None),
        ToolCallPart(arguments_part="{"),
        ToolCallPart(arguments_part='"ok": true}'),
        _tool_call("t2", arguments="{}"),
    ]
    result = asyncio.run(generate(MockChatProvider(parts), "", [], []))
    assert [tc.function.arguments for tc in result.message.tool_calls or []] == [
        '{"ok": true}',
        "{}",
    ]


# ---------------------------------------------------------------------------
# M009: GoogleGenAI media download httpx errors must keep retryable semantics
# ---------------------------------------------------------------------------


def _run_gemini_with_media_error(monkeypatch: pytest.MonkeyPatch, error: Exception) -> Exception:
    def _boom(url: str) -> bytes:
        raise error

    monkeypatch.setattr(google_genai_module, "_download_media", _boom)
    chat = GoogleGenAI(model="gemini-test", api_key="test-key", stream=True)
    history = [
        Message(
            role="user",
            content=[
                ImageURLPart(
                    image_url=ImageURLPart.ImageURL(url="https://example.com/pic.png"),
                )
            ],
        )
    ]
    try:
        asyncio.run(chat.generate("sys", [], history))
    except Exception as exc:
        return exc
    raise AssertionError("expected chat.generate to fail")


def test_gemini_media_download_timeout_maps_to_api_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    err = _run_gemini_with_media_error(monkeypatch, httpx.ReadTimeout("media read timed out"))
    assert isinstance(err, APITimeoutError)


def test_gemini_media_download_timeout_exception_maps_to_api_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    err = _run_gemini_with_media_error(monkeypatch, httpx.TimeoutException("connect timed out"))
    assert isinstance(err, APITimeoutError)


def test_gemini_media_download_http_429_maps_to_retryable_api_status_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    request = httpx.Request("GET", "https://example.com/pic.png")
    response = httpx.Response(
        429,
        headers={"retry-after": "5", "x-request-id": "req-123"},
        request=request,
    )
    try:
        response.raise_for_status()
    except httpx.HTTPStatusError as http_err:
        err = _run_gemini_with_media_error(monkeypatch, http_err)

    assert isinstance(err, APIStatusError)
    assert err.status_code == 429
    assert err.retry_after == 5.0
    assert err.request_id == "req-123"


def test_gemini_media_download_http_404_maps_to_non_retryable_api_status_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    request = httpx.Request("GET", "https://example.com/pic.png")
    response = httpx.Response(404, request=request)
    try:
        response.raise_for_status()
    except httpx.HTTPStatusError as http_err:
        err = _run_gemini_with_media_error(monkeypatch, http_err)

    assert isinstance(err, APIStatusError)
    assert err.status_code == 404


def test_gemini_media_download_connection_error_maps_to_api_connection_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    err = _run_gemini_with_media_error(monkeypatch, httpx.ConnectError("connection refused"))
    assert isinstance(err, APIConnectionError)


def test_gemini_existing_chat_provider_error_is_not_rewrapped() -> None:
    chat = GoogleGenAI(model="gemini-test", api_key="test-key", stream=True)
    history = [
        Message(
            role="user",
            content=[
                ImageURLPart(
                    image_url=ImageURLPart.ImageURL(url="data:text/plain;base64,AAAA"),
                )
            ],
        )
    ]
    with pytest.raises(ChatProviderError) as exc_info:
        asyncio.run(chat.generate("sys", [], history))
    assert "Unsupported media type" in str(exc_info.value)
    assert "Unexpected GoogleGenAI error" not in str(exc_info.value)


# ---------------------------------------------------------------------------
# jsonschema: root pointer $ref ("#" and "#/")
# ---------------------------------------------------------------------------


def test_deref_json_schema_handles_root_self_reference() -> None:
    schema: dict[str, Any] = {
        "type": "object",
        "properties": {
            "name": {"type": "string"},
            "child": {"$ref": "#"},
        },
        "required": ["name"],
    }

    resolved = deref_json_schema(schema)

    # Caller's dict is untouched.
    assert schema["properties"]["child"] == {"$ref": "#"}

    # Root was inlined one level into `child`, and the recursive reference was
    # left standing (cycle detection) rather than recursing forever.
    child = resolved["properties"]["child"]
    assert isinstance(child, dict)
    assert child["type"] == "object"
    assert child["properties"]["name"] == {"type": "string"}
    assert child["properties"]["child"] == {"$ref": "#"}
    assert child["required"] == ["name"]

    import json

    json.dumps(resolved)  # must not contain circular Python object references


def test_deref_json_schema_handles_root_slash_pointer() -> None:
    schema: dict[str, Any] = {
        "$defs": {"Value": {"type": "integer"}},
        "type": "object",
        "properties": {
            "v": {"$ref": "#/$defs/Value"},
            "self_node": {"$ref": "#/"},
        },
    }

    resolved = deref_json_schema(schema)
    assert resolved["properties"]["v"] == {"type": "integer"}
    self_node = resolved["properties"]["self_node"]
    assert isinstance(self_node, dict)
    assert self_node["properties"]["v"] == {"type": "integer"}
    assert self_node["properties"]["self_node"] == {"$ref": "#/"}

    # No circular Python object references — result must serialize as JSON.
    import json

    json.dumps(resolved)
