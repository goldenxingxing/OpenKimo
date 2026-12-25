"""Regression tests for OCR rs2 group G01 fixes (V005, V006, V009)."""

from unittest.mock import AsyncMock, MagicMock

import pydantic
import pytest

from kosong.contrib.chat_provider.anthropic import Anthropic
from kosong.contrib.chat_provider.openai_responses import OpenAIResponses
from kosong.message import Message
from kosong.tooling import Tool


@pytest.mark.asyncio
async def test_anthropic_extra_headers_none_does_not_crash():
    provider = Anthropic(
        model="claude-sonnet-4-5", api_key="test-key", default_max_tokens=1024
    ).with_generation_kwargs(extra_headers=None)
    provider._client.messages.create = AsyncMock(return_value=MagicMock())  # type: ignore[assignment]

    stream = await provider.generate("", [], [Message(role="user", content="hi")])
    await stream.aclose()

    assert provider._client.messages.create.await_args is not None
    kwargs = provider._client.messages.create.await_args.kwargs
    assert isinstance(kwargs["extra_headers"], dict)
    await provider._client.close()


@pytest.mark.asyncio
async def test_anthropic_extra_headers_mapping_merges_with_beta_header():
    provider = Anthropic(
        model="claude-sonnet-4-5", api_key="test-key", default_max_tokens=1024
    ).with_generation_kwargs(extra_headers={"x-custom": "1"})
    provider._client.messages.create = AsyncMock(return_value=MagicMock())  # type: ignore[assignment]

    stream = await provider.generate("", [], [Message(role="user", content="hi")])
    await stream.aclose()

    kwargs = provider._client.messages.create.await_args.kwargs
    assert kwargs["extra_headers"]["x-custom"] == "1"
    assert "anthropic-beta" in kwargs["extra_headers"]
    await provider._client.close()


@pytest.mark.asyncio
async def test_openai_responses_copy_has_independent_client_lifecycle():
    provider = OpenAIResponses(model="gpt-4.1", api_key="test-key", stream=False)
    copy_a = provider.with_thinking("low")
    copy_b = provider.with_generation_kwargs(temperature=0.5)

    assert copy_a._client is not provider._client
    assert copy_b._client is not provider._client
    assert copy_a._client is not copy_b._client

    # Retrying on a copy replaces and closes only that copy's old client.
    assert copy_a.on_retryable_error(RuntimeError("boom")) is True
    assert copy_a._client is not provider._client
    assert not provider._client._client.is_closed
    assert not copy_b._client._client.is_closed

    # Original can still issue requests.
    provider._client.responses.create = AsyncMock(return_value=MagicMock())  # type: ignore[assignment]
    stream = await provider.generate("", [], [Message(role="user", content="hi")])
    await stream.aclose()
    assert provider._client.responses.create.await_count == 1

    for client in (provider._client, copy_a._client, copy_b._client):
        await client.close()


def test_tool_invalid_schema_raises_pydantic_validation_error():
    class CustomTool(Tool):
        pass

    for cls in (Tool, CustomTool):
        with pytest.raises(pydantic.ValidationError):
            cls(name="t", description="d", parameters={"type": 123})


def test_tool_valid_schema_still_accepted():
    tool = Tool(name="t", description="d", parameters={"type": "object", "properties": {}})
    assert tool.name == "t"
