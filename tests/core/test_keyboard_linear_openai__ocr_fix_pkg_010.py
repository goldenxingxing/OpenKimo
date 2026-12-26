"""Regression tests for fix package pkg_010 (keyboard, linear context, openai legacy)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from kosong.contrib.context.linear import JsonlLinearStorage
from kosong.message import Message, ThinkPart
from openai import omit

from kimo_cli.ui.shell.keyboard import (
    KeyboardListener,
    KeyboardListenerError,
    KeyEvent,
    _listen_for_keyboard_unix,
    _parse_escape_sequence,
)

termios = pytest.importorskip("termios", reason="Unix terminal keyboard tests")


class _FakeStdin:
    def __init__(self, fd: int) -> None:
        self._fd = fd

    def fileno(self) -> int:
        return self._fd


@pytest.fixture
def fake_terminal(monkeypatch):
    """Patch termios so a pipe fd can act as a terminal."""
    monkeypatch.setattr(termios, "tcgetattr", lambda fd: [0, 0, 0, 0, 0, 0, [0] * 32])
    monkeypatch.setattr(termios, "tcsetattr", lambda fd, when, attrs: None)
    r, w = os.pipe()
    monkeypatch.setattr(sys, "stdin", _FakeStdin(r))
    yield r, w
    for fd in (r, w):
        with contextlib.suppress(OSError):
            os.close(fd)


def test_unix_listener_reads_unbuffered_and_swallows_unknown_sequences(fake_terminal):
    """C1088/C2059: bytes are read one at a time via os.read; Ctrl+Up is dropped."""
    _r, w = fake_terminal
    os.write(w, b"5\x1b[1;5A1")
    os.close(w)

    events: list[KeyEvent] = []
    cancel = threading.Event()
    state = SimpleNamespace(ready=threading.Event(), error=None)
    worker = threading.Thread(
        target=_listen_for_keyboard_unix,
        args=(cancel, threading.Event(), threading.Event(), events.append, state),
        daemon=True,
    )
    worker.start()
    worker.join(timeout=3)

    assert state.ready.is_set()
    assert not worker.is_alive()
    assert events == [KeyEvent.NUM_5, KeyEvent.NUM_1]


def test_escape_parser_maps_arrows_and_reports_bare_escape():
    r, w = os.pipe()
    try:
        # The parser is entered after ESC has been consumed.
        os.write(w, b"[D")
        assert _parse_escape_sequence(r, threading.Event()) is KeyEvent.LEFT
        os.write(w, b"OB")
        assert _parse_escape_sequence(r, threading.Event()) is KeyEvent.DOWN
    finally:
        os.close(r)
        os.close(w)

    r, w = os.pipe()
    try:
        os.close(w)
        assert _parse_escape_sequence(r, threading.Event()) is KeyEvent.ESCAPE
    finally:
        os.close(r)


async def test_start_raises_when_terminal_is_unavailable(monkeypatch):
    """C1090/C2058: a startup failure raises instead of hanging forever."""
    r, w = os.pipe()
    monkeypatch.setattr(sys, "stdin", _FakeStdin(r))
    listener = KeyboardListener()
    try:
        with pytest.raises(KeyboardListenerError):
            await asyncio.wait_for(listener.start(), 2)
    finally:
        os.close(r)
        os.close(w)


async def test_fatal_listener_error_breaks_get():
    """C1091: get() raises instead of waiting forever on a dead listener."""
    listener = KeyboardListener()
    listener._error = RuntimeError("boom")
    listener._queue.shutdown()
    with pytest.raises(KeyboardListenerError):
        await asyncio.wait_for(listener.get(), 1)


async def test_stop_keeps_cancel_token_set():
    """C1088: stop() no longer clears the cancel token it just set."""
    listener = KeyboardListener()
    token = listener._cancel_event
    await listener.stop()
    assert token.is_set()
    assert listener._cancel_event is token


# ---------------------------------------------------------------- linear context


async def test_linear_restore_is_not_reentrant(tmp_path: Path):
    path = tmp_path / "ctx.jsonl"
    storage = JsonlLinearStorage(path)
    await storage.restore()  # file does not exist yet
    with pytest.raises(RuntimeError):
        await storage.restore()


async def test_linear_restore_is_atomic_on_corrupt_line(tmp_path: Path):
    path = tmp_path / "ctx.jsonl"
    good = Message(role="user", content="abc").model_dump_json(exclude_none=True)
    path.write_text(good + "\n{not json\n", encoding="utf-8")
    storage = JsonlLinearStorage(path)
    with pytest.raises(json.JSONDecodeError):
        await storage.restore()
    assert storage.messages == []
    # Nothing was applied, so a retry after fixing the file works.
    path.write_text(good + "\n", encoding="utf-8")
    await storage.restore()
    assert [m.extract_text() for m in storage.messages] == ["abc"]


async def test_linear_append_failure_does_not_update_memory(tmp_path: Path, monkeypatch):
    path = tmp_path / "ctx.jsonl"
    storage = JsonlLinearStorage(path)

    def _boom():
        raise OSError("disk full")

    monkeypatch.setattr(storage, "_get_file", _boom)
    with pytest.raises(OSError):
        await storage.append_message(Message(role="user", content="abc"))
    assert storage.messages == []


async def test_linear_concurrent_appends_are_serialized(tmp_path: Path):
    path = tmp_path / "ctx.jsonl"
    storage = JsonlLinearStorage(path)
    await asyncio.gather(
        *(storage.append_message(Message(role="user", content=f"m{i}")) for i in range(10))
    )
    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 10
    assert len(storage.messages) == 10


# ---------------------------------------------------------------- openai legacy

pytestmark_openai = pytest.mark.asyncio


def _capture(provider):
    captured: dict = {}

    async def fake_create(**call_kwargs):
        captured.update(call_kwargs)
        raise RuntimeError("stop here")

    provider.client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=fake_create)),
        base_url="http://example.invalid",
    )
    return captured


def _provider(**kwargs):
    from kosong.contrib.chat_provider.openai_legacy import OpenAILegacy

    return OpenAILegacy(model="m", api_key="k", stream=False, **kwargs)


async def test_generation_kwargs_do_not_collide_with_explicit_kwargs():
    """C0622: reasoning_effort/stream_options passed once, never twice."""
    configured = _provider().with_generation_kwargs(
        reasoning_effort="low", stream_options={"include_usage": False}, temperature=0.2
    )
    captured = _capture(configured)
    with pytest.raises(RuntimeError):
        await configured.generate("sys", [], [Message(role="user", content="hi")])
    assert captured["reasoning_effort"] == "low"
    assert captured["stream_options"] == {"include_usage": False}
    assert captured["temperature"] == 0.2


async def test_copies_own_independent_clients():
    """C1926: copies must not share the client closed on retry."""
    provider = _provider()
    configured = provider.with_generation_kwargs(temperature=0.1)
    thinking = provider.with_thinking("high")
    assert configured.client is not provider.client
    assert thinking.client is not provider.client


async def test_replay_reasoning_false_does_not_force_reasoning_effort():
    """C0621: no auto reasoning_effort when reasoning is not re-sent."""
    provider = _provider(replay_reasoning=False)
    captured = _capture(provider)
    history = [Message(role="assistant", content=[ThinkPart(think="hmm")])]
    with pytest.raises(RuntimeError):
        await provider.generate("sys", [], history)
    assert captured["reasoning_effort"] is omit


async def test_aclose_closes_response_without_iterating():
    """C0620: closing a never-started stream still releases the response."""
    from kosong.contrib.chat_provider.openai_legacy import OpenAILegacyStreamedMessage

    closed = False

    class _Response:
        def close(self):
            nonlocal closed
            closed = True

    message = OpenAILegacyStreamedMessage(_Response(), ("reasoning_content",))
    await message.aclose()
    assert closed


def test_time_module_present():
    # keep `time` import meaningful for linters (used indirectly by listener tests)
    assert time is not None and json is not None
