"""Regressions for the OpenAI Responses provider fixes (OCR fix package pkg_007)."""

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest
from openai.types.responses import Response

from kosong.chat_provider import ChatProviderError
from kosong.contrib.chat_provider.openai_responses import (
    OpenAIResponses,
    OpenAIResponsesStreamedMessage,
    _content_parts_to_input_items,
    _map_audio_url_to_file_content,
    _map_audio_url_to_input_item,
    _message_content_to_function_output_items,
)
from kosong.message import AudioURLPart, Message, TextPart, ThinkPart


def _response(status: str = "completed", output: list[Any] | None = None, **extra: Any) -> Response:
    payload: dict[str, Any] = {
        "id": "resp_1",
        "object": "response",
        "created_at": 1234567890,
        "status": status,
        "model": "gpt-5-codex",
        "output": output or [],
        "parallel_tool_calls": False,
        "tool_choice": "auto",
        "tools": [],
        "usage": {
            "input_tokens": 1,
            "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0},
            "output_tokens": 1,
            "output_tokens_details": {"reasoning_tokens": 0},
            "total_tokens": 2,
        },
    }
    payload.update(extra)
    return Response.model_validate(payload)


async def _collect(message: OpenAIResponsesStreamedMessage) -> list[Any]:
    return [part async for part in message]


class _FakeStream:
    """Minimum of ``AsyncStream`` the converter touches, plus a close recorder."""

    def __init__(self, chunks: list[Any]) -> None:
        self._chunks = list(chunks)
        self.closed = 0

    def __aiter__(self) -> "_FakeStream":
        return self

    async def __anext__(self) -> Any:
        if not self._chunks:
            raise StopAsyncIteration
        return self._chunks.pop(0)

    async def close(self) -> None:
        self.closed += 1


def _provider() -> OpenAIResponses:
    return OpenAIResponses(model="gpt-5-codex", api_key="sk-test")


# ---- C0623: non-streaming reasoning keeps the encrypted payload -------------


def test_non_stream_reasoning_without_summary_keeps_encrypted_content() -> None:
    response = _response(
        output=[
            {
                "type": "reasoning",
                "id": "rs_1",
                "summary": [],
                "encrypted_content": "enc_blob",
            }
        ]
    )
    message = OpenAIResponsesStreamedMessage(response)

    parts = asyncio.run(_collect(message))

    assert [(p.think, p.encrypted) for p in parts] == [("", "enc_blob")]


def test_non_stream_reasoning_with_summary_is_unchanged() -> None:
    response = _response(
        output=[
            {
                "type": "reasoning",
                "id": "rs_1",
                "summary": [{"type": "summary_text", "text": "thinking"}],
                "encrypted_content": "enc_blob",
            }
        ]
    )
    parts = asyncio.run(_collect(OpenAIResponsesStreamedMessage(response)))

    assert [(p.think, p.encrypted) for p in parts] == [("thinking", "enc_blob")]


# ---- C0624: finish reason for tool calls and failed responses --------------


def test_completed_response_with_function_call_reports_tool_calls() -> None:
    response = _response(
        output=[
            {
                "type": "function_call",
                "id": "fc_1",
                "call_id": "call_1",
                "name": "get_weather",
                "arguments": "{}",
            }
        ]
    )
    message = OpenAIResponsesStreamedMessage(response)
    asyncio.run(_collect(message))

    assert message.finish_reason == "tool_calls"


def test_completed_text_response_still_reports_stop() -> None:
    response = _response(
        output=[
            {
                "type": "message",
                "id": "msg_1",
                "role": "assistant",
                "status": "completed",
                "content": [{"type": "output_text", "text": "hi", "annotations": []}],
            }
        ]
    )
    message = OpenAIResponsesStreamedMessage(response)
    asyncio.run(_collect(message))

    assert message.finish_reason == "stop"


def test_failed_response_raises_instead_of_reporting_stop() -> None:
    response = _response(
        status="failed",
        error={"code": "server_error", "message": "upstream exploded"},
    )
    message = OpenAIResponsesStreamedMessage(response)

    with pytest.raises(ChatProviderError, match="upstream exploded"):
        asyncio.run(_collect(message))

    assert message.finish_reason is None


# ---- C0625: audio mapping - unsupported input is visible, never silent ------


def test_unsupported_audio_subtype_is_dropped_with_a_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level("WARNING"):
        assert _map_audio_url_to_input_item("data:audio/ogg;base64,AAAA") is None
    assert "ogg" in caplog.text


def test_malformed_audio_data_uri_is_dropped_with_a_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level("WARNING"):
        assert _map_audio_url_to_input_item("data:audio/mp3;base64") is None
    assert "separator" in caplog.text


def test_supported_audio_subtype_maps_with_a_filename() -> None:
    assert _map_audio_url_to_input_item("data:audio/mp3;base64,AAAA") == {
        "type": "input_file",
        "file_data": "AAAA",
        "filename": "inline.mp3",
    }


def test_all_unsupported_content_never_yields_an_empty_content_list() -> None:
    audio = AudioURLPart(audio_url=AudioURLPart.AudioURL(url="data:audio/ogg;base64,AAAA"))

    items = _content_parts_to_input_items([audio])
    assert items, "an empty content list is rejected by the API"
    assert items[0]["type"] == "input_text"

    assert _message_content_to_function_output_items([audio]), "empty output is rejected too"

    message = Message(role="user", content=[audio])
    converted = _provider()._convert_message(message)
    assert converted and converted[0]["content"], "a visible marker replaces the dropped audio"


def test_tool_message_with_only_unsupported_audio_has_non_empty_output() -> None:
    audio = AudioURLPart(audio_url=AudioURLPart.AudioURL(url="data:audio/ogg;base64,AAAA"))
    message = Message(role="tool", tool_call_id="call_1", content=[audio])

    converted = _provider()._convert_message(message)

    assert converted[0]["output"], "the function_call_output cannot carry an empty list"


# ---- C0626: function_call_output audio mirrors the message mapping ----------


def test_file_content_audio_mapping_rejects_unsupported_subtype() -> None:
    assert _map_audio_url_to_file_content("data:audio/ogg;base64,AAAA") is None
    assert _map_audio_url_to_file_content("data:audio/mp3;base64,AAAA") == {
        "type": "input_file",
        "file_data": "AAAA",
        "filename": "inline.mp3",
    }


# ---- C0628: a never-started stream is still closed --------------------------


def test_aclose_closes_a_stream_that_was_never_iterated() -> None:
    stream = _FakeStream([])
    message = OpenAIResponsesStreamedMessage(stream)  # type: ignore[arg-type]

    asyncio.run(message.aclose())

    assert stream.closed == 1


# ---- C1927: reasoning replays omit null encrypted_content and empty shells ---


def test_reasoning_without_encrypted_content_omits_the_key() -> None:
    message = Message(
        role="assistant",
        content=[ThinkPart(think="plain thought"), TextPart(text="answer")],
    )

    converted = _provider()._convert_message(message)

    reasoning = [item for item in converted if item.get("type") == "reasoning"]
    assert reasoning
    assert "encrypted_content" not in reasoning[0]


def test_empty_think_part_without_encrypted_content_is_not_replayed() -> None:
    message = Message(
        role="assistant",
        content=[ThinkPart(think=""), TextPart(text="answer")],
    )

    converted = _provider()._convert_message(message)

    assert [item["type"] for item in converted] == ["message"]


def test_encrypted_reasoning_still_round_trips() -> None:
    message = Message(
        role="assistant",
        content=[ThinkPart(think="thinking", encrypted="enc_abc"), TextPart(text="answer")],
    )

    converted = _provider()._convert_message(message)

    reasoning = [item for item in converted if item.get("type") == "reasoning"]
    assert reasoning and reasoning[0]["encrypted_content"] == "enc_abc"


# ---- C1928: a stream without a terminal event is an error -------------------


def _fc_added() -> Any:
    return SimpleNamespace(
        type="response.output_item.added",
        item=SimpleNamespace(
            type="function_call", id="fc_1", call_id="call_1", name="get_weather", arguments=""
        ),
    )


def test_stream_cut_off_before_completed_raises_and_emits_no_tool_call() -> None:
    stream = _FakeStream(
        [
            _fc_added(),
            SimpleNamespace(
                type="response.function_call_arguments.delta", item_id="fc_1", delta='{"city": "Bei'
            ),
        ]
    )
    message = OpenAIResponsesStreamedMessage(stream)  # type: ignore[arg-type]

    with pytest.raises(ChatProviderError, match="terminal event"):
        asyncio.run(_collect(message))


def test_stream_failed_event_raises_with_the_api_message() -> None:
    stream = _FakeStream(
        [
            SimpleNamespace(
                type="response.failed",
                response=SimpleNamespace(
                    id="resp_1",
                    error=SimpleNamespace(message="rate limited out"),
                ),
            )
        ]
    )
    message = OpenAIResponsesStreamedMessage(stream)  # type: ignore[arg-type]

    with pytest.raises(ChatProviderError, match="rate limited out"):
        asyncio.run(_collect(message))


def test_completed_stream_still_flushes_the_tool_call() -> None:
    stream = _FakeStream(
        [
            _fc_added(),
            SimpleNamespace(
                type="response.function_call_arguments.delta", item_id="fc_1", delta='{"city": "B"}'
            ),
            SimpleNamespace(
                type="response.completed",
                response=_response(
                    output=[
                        {
                            "type": "function_call",
                            "id": "fc_1",
                            "call_id": "call_1",
                            "name": "get_weather",
                            "arguments": '{"city": "B"}',
                        }
                    ]
                ),
            ),
        ]
    )
    message = OpenAIResponsesStreamedMessage(stream)  # type: ignore[arg-type]

    parts = asyncio.run(_collect(message))

    assert len(parts) == 1 and parts[0].function.arguments == '{"city": "B"}'
    assert message.finish_reason == "tool_calls"
