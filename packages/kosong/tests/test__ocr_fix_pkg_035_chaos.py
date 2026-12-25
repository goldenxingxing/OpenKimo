"""OCR fix package pkg_035: chaos provider regressions.

- C0601: recoveries reuse the provider RNG instead of resetting it to the seed.
- C0602: every stream shares the provider RNG instead of replaying the seed.
- C0603: ChaosConfig rejects an empty error_types list.
- C0604: CHAOS_ERROR_TYPES with blank tokens / empty value does not crash.
"""

from __future__ import annotations

import asyncio
import random
from collections.abc import AsyncIterator, Sequence
from typing import Any

import httpx
import pytest
from pydantic import ValidationError

from kosong.chat_provider import (
    ChatProvider,
    StreamedMessage,
    StreamedMessagePart,
    ThinkingEffort,
    TokenUsage,
)
from kosong.chat_provider.chaos import (
    ChaosChatProvider,
    ChaosConfig,
    ChaosStreamedMessage,
    ChaosTransport,
)


class _FakeStream:
    def __aiter__(self) -> AsyncIterator[StreamedMessagePart]:
        return self

    async def __anext__(self) -> StreamedMessagePart:
        raise StopAsyncIteration

    @property
    def id(self) -> str | None:
        return "id"

    @property
    def usage(self) -> TokenUsage | None:
        return None


class _FakeClient:
    def __init__(self) -> None:
        self._transport = httpx.MockTransport(lambda request: httpx.Response(200, request=request))


class _RecoveringProvider:
    """Minimal RetryableChatProvider that rebuilds its client on recovery."""

    name = "fake"

    def __init__(self) -> None:
        self.client = _FakeClient()

    @property
    def model_name(self) -> str:
        return "fake-model"

    @property
    def thinking_effort(self) -> ThinkingEffort | None:
        return None

    async def generate(
        self, system_prompt: str, tools: Sequence[Any], history: Sequence[Any]
    ) -> StreamedMessage:
        return _FakeStream()

    def on_retryable_error(self, error: BaseException) -> bool:
        self.client = _FakeClient()
        return True

    def with_thinking(self, effort: ThinkingEffort) -> ChatProvider:
        return self


def test_recovery_continues_rng_sequence() -> None:
    provider = _RecoveringProvider()
    chaos = ChaosChatProvider(provider, ChaosConfig(seed=1, error_probability=0.0))
    rng = chaos._rng  # type: ignore[reportPrivateUsage]
    expected = random.Random(1)
    assert rng.random() == expected.random()

    chaos.on_retryable_error(RuntimeError("boom"))

    transport = provider.client._transport
    assert isinstance(transport, ChaosTransport)
    assert transport._rng is rng  # type: ignore[reportPrivateUsage]
    # The next draw continues the sequence instead of replaying 0.134...
    assert transport._rng.random() == expected.random()


def test_streams_share_provider_rng() -> None:
    provider = _RecoveringProvider()
    chaos = ChaosChatProvider(provider, ChaosConfig(seed=42, corrupt_tool_call_probability=0.5))
    stream_a = asyncio.run(chaos.generate("", [], []))
    stream_b = asyncio.run(chaos.generate("", [], []))
    assert isinstance(stream_a, ChaosStreamedMessage)
    assert isinstance(stream_b, ChaosStreamedMessage)
    assert stream_a._rng is chaos._rng  # type: ignore[reportPrivateUsage]
    assert stream_b._rng is chaos._rng  # type: ignore[reportPrivateUsage]


def test_standalone_stream_still_uses_seed() -> None:
    config = ChaosConfig(seed=7)
    stream = ChaosStreamedMessage(_FakeStream(), config)
    assert stream._rng is not None  # type: ignore[reportPrivateUsage]
    assert stream._rng.random() == random.Random(7).random()  # type: ignore[reportPrivateUsage]


def test_empty_error_types_rejected() -> None:
    with pytest.raises(ValidationError):
        ChaosConfig(error_types=[])


def test_from_env_handles_blank_tokens(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CHAOS_ERROR_TYPES", "429,500,")
    assert ChaosConfig.from_env().error_types == [429, 500]

    monkeypatch.setenv("CHAOS_ERROR_TYPES", "")
    assert ChaosConfig.from_env().error_types == [429, 500, 502, 503]

    monkeypatch.setenv("CHAOS_ERROR_TYPES", " , ,")
    assert ChaosConfig.from_env().error_types == [429, 500, 502, 503]
