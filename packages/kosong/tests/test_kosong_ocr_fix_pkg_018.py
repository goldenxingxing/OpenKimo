"""Regression tests for the OCR fix package pkg_018 (Google GenAI provider)."""

from __future__ import annotations

import base64
import ipaddress
from typing import Any

import pytest

pytest.importorskip("google.genai", reason="Optional contrib dependency not installed")

from google.genai.types import (  # noqa: E402
    FunctionCall,
    GenerateContentResponse,
    GenerateContentResponseUsageMetadata,
    Part,
)

from kosong.chat_provider import ChatProviderError  # noqa: E402
from kosong.contrib.chat_provider import google_genai as gg  # noqa: E402
from kosong.message import ImageURLPart, Message, TextPart, ThinkPart  # noqa: E402

PNG_BYTES = b"\x89PNG\r\n\x1a\n"


class _FakeResponse:
    """Minimal httpx streaming response for offline media tests."""

    def __init__(self, body: bytes, content_type: str | None) -> None:
        self._body = body
        self.headers = {"content-type": content_type} if content_type else {}

    def __enter__(self) -> _FakeResponse:
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def raise_for_status(self) -> None:
        return None

    def iter_bytes(self) -> list[bytes]:
        return [self._body]


# --------------------------------------------------------------------------- #
# C0616: thinking tokens are billed output and reported as reasoning
# --------------------------------------------------------------------------- #


async def test_usage_counts_thoughts_as_output() -> None:
    response = GenerateContentResponse(
        candidates=[],
        usage_metadata=GenerateContentResponseUsageMetadata(
            prompt_token_count=10,
            candidates_token_count=5,
            thoughts_token_count=7,
            cached_content_token_count=2,
        ),
    )
    message = gg.GoogleGenAIStreamedMessage(response)
    async for _ in message:
        pass

    usage = message.usage
    assert usage is not None
    assert usage.output == 12
    assert usage.reasoning_output == 7
    assert usage.input_other == 8
    assert usage.input_cache_read == 2


# --------------------------------------------------------------------------- #
# C0618: tool calls without an API id get unique ids
# --------------------------------------------------------------------------- #


def test_tool_calls_without_id_get_unique_ids() -> None:
    response = GenerateContentResponse(candidates=[])
    message = gg.GoogleGenAIStreamedMessage(response)
    part = Part(function_call=FunctionCall(name="add", args={"a": 1}))

    first = [p for p in message._process_part(part) if hasattr(p, "function")]
    second = [p for p in message._process_part(part) if hasattr(p, "function")]
    assert first and second
    assert first[0].id != second[0].id  # type: ignore[union-attr]
    assert first[0].id.startswith("add_")  # type: ignore[union-attr]


# --------------------------------------------------------------------------- #
# C1925: thought signatures survive the round trip
# --------------------------------------------------------------------------- #


def test_thought_signature_is_kept_on_think_parts_and_replayed() -> None:
    response = GenerateContentResponse(candidates=[])
    message = gg.GoogleGenAIStreamedMessage(response)
    part = Part(thought=True, text="thinking...", thought_signature=b"sig-bytes")

    parts = list(message._process_part(part))
    assert len(parts) == 1
    think = parts[0]
    assert isinstance(think, ThinkPart)
    assert think.think == "thinking..."
    assert think.encrypted == base64.b64encode(b"sig-bytes").decode("ascii")

    content = gg.message_to_google_genai(
        Message(role="assistant", content=[think, TextPart(text="answer")])
    )
    replayed = content.parts
    assert replayed is not None
    thought_parts = [p for p in replayed if p.thought]
    assert len(thought_parts) == 1
    assert thought_parts[0].text == "thinking..."
    assert thought_parts[0].thought_signature == b"sig-bytes"


def test_synthetic_thought_without_signature_is_not_replayed() -> None:
    content = gg.message_to_google_genai(
        Message(role="assistant", content=[ThinkPart(think="summary"), TextPart(text="answer")])
    )
    assert content.parts is not None
    assert all(not p.thought for p in content.parts)


# --------------------------------------------------------------------------- #
# C1924: tool-result media is inlined instead of passed as a URL file_uri
# --------------------------------------------------------------------------- #


def test_tool_result_data_url_is_inlined() -> None:
    data_url = "data:image/png;base64," + base64.b64encode(PNG_BYTES).decode("ascii")
    _response, parts = gg._tool_result_to_response_and_parts(
        [ImageURLPart(image_url=ImageURLPart.ImageURL(url=data_url))]
    )
    assert len(parts) == 1
    dumped = parts[0].model_dump(exclude_none=True)
    assert dumped["inline_data"]["mime_type"] == "image/png"
    assert dumped["inline_data"]["data"] == PNG_BYTES


def test_tool_result_gs_url_keeps_mime_type() -> None:
    _response, parts = gg._tool_result_to_response_and_parts(
        [ImageURLPart(image_url=ImageURLPart.ImageURL(url="gs://bucket/shot.png"))]
    )
    assert len(parts) == 1
    dumped = parts[0].model_dump(exclude_none=True)
    assert dumped["file_data"] == {"file_uri": "gs://bucket/shot.png", "mime_type": "image/png"}


def test_tool_result_http_image_is_downloaded_and_inlined(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gg, "_ensure_public_media_url", lambda _url: None)
    monkeypatch.setattr(
        gg.httpx, "stream", lambda *a, **k: _FakeResponse(PNG_BYTES, "image/png; charset=binary")
    )
    _response, parts = gg._tool_result_to_response_and_parts(
        [ImageURLPart(image_url=ImageURLPart.ImageURL(url="https://example.com/pic"))]
    )
    assert len(parts) == 1
    dumped = parts[0].model_dump(exclude_none=True)
    assert dumped["inline_data"]["mime_type"] == "image/png"
    assert dumped["inline_data"]["data"] == PNG_BYTES


# --------------------------------------------------------------------------- #
# C0617: the Content-Type header wins over the URL suffix / default
# --------------------------------------------------------------------------- #


def test_image_mime_type_prefers_response_content_type(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gg, "_ensure_public_media_url", lambda _url: None)
    monkeypatch.setattr(gg.httpx, "stream", lambda *a, **k: _FakeResponse(PNG_BYTES, "image/webp"))
    part = gg._image_url_part_to_google_genai(
        ImageURLPart(image_url=ImageURLPart.ImageURL(url="https://example.com/photo.png"))
    )
    dumped: dict[str, Any] = part.model_dump(exclude_none=True)
    assert dumped["inline_data"]["mime_type"] == "image/webp"


# --------------------------------------------------------------------------- #
# C1923: media downloads refuse non-public targets
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1/internal.png",
        "http://localhost/internal.png",
        "http://169.254.169.254/latest/meta-data",
        "http://10.0.0.5/secret.png",
        "http://[::1]/x.png",
        "file:///etc/passwd",
        "ftp://example.com/x.png",
        "gopher://example.com/x",
    ],
)
def test_download_refuses_non_public_targets(url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("must not attempt a request")

    monkeypatch.setattr(gg.httpx, "stream", fail)
    monkeypatch.setattr(gg.socket, "getaddrinfo", _fake_getaddrinfo({"localhost": "127.0.0.1"}))
    with pytest.raises(ChatProviderError):
        gg._download_media(url)


def test_download_allows_a_public_address(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gg.socket, "getaddrinfo", _fake_getaddrinfo({}))
    monkeypatch.setattr(gg.httpx, "stream", lambda *a, **k: _FakeResponse(PNG_BYTES, "image/png"))
    data, content_type = gg._download_media("https://example.com/pic.png")
    assert data == PNG_BYTES
    assert content_type == "image/png"


def _fake_getaddrinfo(overrides: dict[str, str]):
    def _resolve(host: str, port: int, **_kwargs: object) -> list[tuple[Any, ...]]:
        try:
            ipaddress.ip_address(host)
        except ValueError:
            address = overrides.get(host, "93.184.216.34")
        else:
            # IP literals resolve to themselves without DNS.
            address = host
        return [(gg.socket.AF_INET, gg.socket.SOCK_STREAM, 6, "", (address, port))]

    return _resolve


# --------------------------------------------------------------------------- #
# C0615: aclose() releases the SDK response stream
# --------------------------------------------------------------------------- #


class _FakeStream:
    def __init__(self) -> None:
        self.closed = False

    def __aiter__(self) -> _FakeStream:
        return self

    async def __anext__(self) -> GenerateContentResponse:
        raise StopAsyncIteration

    async def aclose(self) -> None:
        self.closed = True


async def test_aclose_closes_the_underlying_response_stream() -> None:
    stream = _FakeStream()
    message = gg.GoogleGenAIStreamedMessage(stream)  # type: ignore[arg-type]
    await message.aclose()
    assert stream.closed is True
