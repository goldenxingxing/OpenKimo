"""Regression tests for OCR fix package pkg_011 (kosong openai_common)."""

from __future__ import annotations

from typing import Any

import httpx
import openai
import pytest

from kosong.chat_provider.openai_common import (
    close_replaced_openai_client,
    close_response_stream,
)


async def _inner_generator(closed: list[str]) -> Any:
    try:
        yield "first"
        yield "second"
    finally:
        closed.append("closed")


async def test_close_response_stream_closes_async_generator_via_aclose() -> None:
    closed: list[str] = []
    stream = _inner_generator(closed)
    assert await stream.__anext__() == "first"
    assert closed == []

    await close_response_stream(stream)

    assert closed == ["closed"]


class _BothClosers:
    def __init__(self) -> None:
        self.aclose_called = False

    def close(self) -> None:
        raise RuntimeError("sync close is unsupported")

    async def aclose(self) -> None:
        self.aclose_called = True


async def test_close_response_stream_prefers_aclose() -> None:
    response = _BothClosers()

    await close_response_stream(response)

    assert response.aclose_called is True


class _SyncOnlyCloser:
    def __init__(self) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True


async def test_close_response_stream_falls_back_to_close() -> None:
    response = _SyncOnlyCloser()

    await close_response_stream(response)

    assert response.closed is True


class _NoTransport:
    def __init__(self) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True


def test_shared_http_client_with_unknown_transport_is_not_closed() -> None:
    shared = object()
    client = _NoTransport()

    close_replaced_openai_client(client, client_kwargs={"http_client": shared})  # type: ignore[arg-type]

    assert client.closed is False


def test_unshared_client_is_closed() -> None:
    client = _NoTransport()
    client._client = object()  # type: ignore[attr-defined]
    other = object()

    close_replaced_openai_client(client, client_kwargs={"http_client": other})  # type: ignore[arg-type]

    assert client.closed is True


async def test_shared_httpx2_client_survives_retry_recovery() -> None:
    httpx2 = pytest.importorskip("httpx2")
    http_client = httpx2.AsyncClient()
    try:
        client = openai.AsyncOpenAI(
            api_key="test-key",
            base_url="https://example.com/v1",
            http_client=http_client,
        )
        replacement = openai.AsyncOpenAI(
            api_key="test-key",
            base_url="https://example.com/v1",
            http_client=http_client,
        )
        assert getattr(client, "_client", None) is http_client

        close_replaced_openai_client(client, client_kwargs={"http_client": http_client})

        assert http_client.is_closed is False
        assert getattr(replacement, "_client", None) is http_client
    finally:
        await http_client.aclose()


async def test_shared_httpx_client_still_survives() -> None:
    http_client = httpx.AsyncClient()
    try:
        client = openai.AsyncOpenAI(
            api_key="test-key",
            base_url="https://example.com/v1",
            http_client=http_client,
        )

        close_replaced_openai_client(client, client_kwargs={"http_client": http_client})

        assert http_client.is_closed is False
    finally:
        await http_client.aclose()
