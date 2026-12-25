"""OCR fix package pkg_029: Anthropic provider regressions.

- C0613: None generation kwargs are omitted instead of sent as JSON null.
- C0614: aclose() closes the stream even when iteration never started.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest

pytest.importorskip("anthropic", reason="Optional contrib dependency not installed")

from kosong.chat_provider import ChatProviderError
from kosong.contrib.chat_provider.anthropic import Anthropic, AnthropicStreamedMessage


def _response() -> dict[str, Any]:
    return {
        "id": "msg_test_123",
        "type": "message",
        "role": "assistant",
        "model": "claude-sonnet-4-20250514",
        "content": [{"type": "text", "text": "Hello"}],
        "stop_reason": "end_turn",
        "usage": {"input_tokens": 10, "output_tokens": 5},
    }


def test_c0613_none_generation_kwargs_are_omitted() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json=_response())

    async def run() -> dict[str, Any]:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler), base_url="https://api.anthropic.com"
        ) as client:
            provider = Anthropic(
                model="claude-sonnet-4-20250514",
                api_key="test-key",
                default_max_tokens=1024,
                stream=False,
                http_client=client,
            ).with_generation_kwargs(temperature=None, top_k=None, thinking=None)
            await provider.generate("system", [], [])
        return json.loads(requests[0].content)

    body = asyncio.run(run())

    assert "temperature" not in body
    assert "top_k" not in body
    assert "thinking" not in body
    # Non-None kwargs are still sent.
    assert body["max_tokens"] == 1024
    assert body.get("stream") is False


def test_c0613_none_max_tokens_is_a_clear_error() -> None:
    provider = Anthropic(
        model="claude-sonnet-4-20250514",
        api_key="test-key",
        default_max_tokens=1024,
        stream=False,
    ).with_generation_kwargs(max_tokens=None)

    async def run() -> None:
        with pytest.raises(ChatProviderError):
            await provider.generate("system", [], [])
        await provider._client.close()

    asyncio.run(run())


class _FakeStreamManager:
    """Mimics anthropic.AsyncStream: async context manager + close()."""

    def __init__(self) -> None:
        self.entered = False
        self.closed = False

    async def __aenter__(self) -> _FakeStreamManager:
        self.entered = True
        return self

    async def __aexit__(self, *exc: object) -> bool:
        await self.close()
        return False

    async def close(self) -> None:
        self.closed = True

    def __aiter__(self) -> AsyncIterator[Any]:
        return self

    async def __anext__(self) -> Any:
        raise StopAsyncIteration


def test_c0614_aclose_closes_stream_before_iteration_starts() -> None:
    async def run() -> _FakeStreamManager:
        manager = _FakeStreamManager()
        message = AnthropicStreamedMessage(manager)  # type: ignore[arg-type]
        await message.aclose()
        return manager

    manager = asyncio.run(run())
    assert manager.closed is True
    # Closing the generator never entered its body, so the manager context was
    # never entered — the direct close() is what released the response.
    assert manager.entered is False
