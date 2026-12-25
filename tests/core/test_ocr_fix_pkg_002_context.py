"""Regression tests for OCR fix package pkg_002 — Context disk/memory durability."""

from __future__ import annotations

import asyncio
import threading
from pathlib import Path

import pytest
from kosong.message import Message

from kimo_cli.soul.context import Context
from kimo_cli.wire.types import TextPart


def _msg(text: str) -> Message:
    return Message(role="user", content=[TextPart(text=text)])


def _step_messages() -> tuple[Message, list[Message]]:
    assistant = Message(role="assistant", content=[TextPart(text="calling tool")])
    tools = [Message(role="tool", content=[TextPart(text="tool result")])]
    return assistant, tools


@pytest.mark.asyncio
async def test_write_system_prompt_replaces_previous_record_on_disk(tmp_path: Path) -> None:
    """C0936: a stale _system_prompt record must not override the new one on restore."""
    path = tmp_path / "context.jsonl"
    ctx = Context(file_backend=path)

    await ctx.write_system_prompt("SYS1")
    await ctx.write_system_prompt("SYS2")

    assert ctx.system_prompt == "SYS2"
    restored = Context(file_backend=path)
    await restored.restore()
    assert restored.system_prompt == "SYS2"


@pytest.mark.asyncio
async def test_append_message_partial_write_rolls_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """C2021: a failed append must not leave torn bytes on disk."""
    path = tmp_path / "context.jsonl"
    ctx = Context(file_backend=path)
    await ctx.append_message(_msg("first"))
    before = path.read_bytes()

    import kimo_cli.soul.context as context_module

    def boom(fd: int) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(context_module.os, "fsync", boom)
    with pytest.raises(OSError):
        await ctx.append_message(_msg("second"))
    assert path.read_bytes() == before
    assert len(ctx.history) == 1


@pytest.mark.asyncio
async def test_append_message_cancellation_drains_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """C2021: cancelling the caller must not leave a ghost record on disk."""
    path = tmp_path / "context.jsonl"
    ctx = Context(file_backend=path)
    started = threading.Event()
    release = threading.Event()
    original = ctx._run_write

    def blocking(write) -> None:
        started.set()
        release.wait(5)
        original(write)

    monkeypatch.setattr(ctx, "_run_write", blocking)
    task = asyncio.create_task(ctx.append_message(_msg("late")))
    await asyncio.to_thread(started.wait, 5)
    task.cancel()
    await asyncio.sleep(0.05)
    assert not task.done()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=5)

    restored = Context(file_backend=path)
    await restored.restore()
    assert [m.content for m in restored.history] == [m.content for m in ctx.history]


@pytest.mark.asyncio
async def test_append_step_partial_write_rolls_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """C2022: a failed step write must not leave an unpaired tool call on disk."""
    path = tmp_path / "context.jsonl"
    ctx = Context(file_backend=path)
    await ctx.append_message(_msg("first"))
    before = path.read_bytes()

    import kimo_cli.soul.context as context_module

    def boom(fd: int) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(context_module.os, "fsync", boom)
    assistant, tools = _step_messages()
    with pytest.raises(OSError):
        await ctx.append_step(assistant, tools, token_count=10)
    assert path.read_bytes() == before
    assert len(ctx.history) == 1


@pytest.mark.asyncio
async def test_clear_write_failure_keeps_canonical(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """C2023: a failed truncate after rotation must roll the rotation back."""
    path = tmp_path / "context.jsonl"
    ctx = Context(file_backend=path)
    await ctx.append_message(_msg("keep me"))
    before = path.read_bytes()

    def boom(*_args, **_kwargs):
        raise OSError(5, "Input/output error")

    monkeypatch.setattr(Path, "write_text", boom)
    with pytest.raises(OSError):
        await ctx.clear()
    assert path.read_bytes() == before
    assert len(ctx.history) == 1


@pytest.mark.asyncio
async def test_clear_cancellation_drains_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """C2023: cancellation drains the clear write and clears memory iff committed."""
    path = tmp_path / "context.jsonl"
    ctx = Context(file_backend=path)
    await ctx.append_message(_msg("bye"))
    started = threading.Event()
    release = threading.Event()
    original = ctx._run_write

    def blocking(write) -> None:
        started.set()
        release.wait(5)
        original(write)

    monkeypatch.setattr(ctx, "_run_write", blocking)
    task = asyncio.create_task(ctx.clear())
    await asyncio.to_thread(started.wait, 5)
    task.cancel()
    await asyncio.sleep(0.05)
    assert not task.done()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=5)
    assert list(ctx.history) == []
    assert path.read_text(encoding="utf-8") == ""


@pytest.mark.asyncio
async def test_revert_to_cancellation_restores_canonical(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """C2024: cancelling during the rotation await must not strand canonical."""
    path = tmp_path / "context.jsonl"
    ctx = Context(file_backend=path)
    await ctx.write_system_prompt("sys")
    await ctx.checkpoint(add_user_message=True)
    await ctx.append_message(_msg("work"))
    before = path.read_bytes()
    saved_history = list(ctx.history)

    started = threading.Event()
    release = threading.Event()
    original = ctx._run_write

    def blocking(write) -> None:
        started.set()
        release.wait(5)
        original(write)

    monkeypatch.setattr(ctx, "_run_write", blocking)
    task = asyncio.create_task(ctx.revert_to(0))
    await asyncio.to_thread(started.wait, 5)
    task.cancel()
    await asyncio.sleep(0.05)
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=5)

    assert path.read_bytes() == before
    assert len(ctx.history) == len(saved_history)


@pytest.mark.asyncio
async def test_revert_to_failed_rotation_drops_placeholder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """C2024: a rotation that never ran must not leave a 0-byte rotation file."""
    path = tmp_path / "context.jsonl"
    ctx = Context(file_backend=path)
    await ctx.checkpoint(add_user_message=True)
    before = path.read_bytes()

    def fail(_write) -> None:
        raise OSError(16, "Device or resource busy")

    monkeypatch.setattr(ctx, "_run_write", fail)
    with pytest.raises(OSError):
        await ctx.revert_to(0)

    assert path.read_bytes() == before
    assert not list(tmp_path.glob("context_*.jsonl"))


@pytest.mark.asyncio
async def test_revert_to_surfaces_rollback_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """C2025: a failed disk rollback must be surfaced, and memory rolled back first."""
    path = tmp_path / "context.jsonl"
    ctx = Context(file_backend=path)
    await ctx.checkpoint(add_user_message=True)
    await ctx.append_message(_msg("work"))
    saved_history = list(ctx.history)

    async def broken_rebuild(*_args, **_kwargs) -> None:
        raise RuntimeError("rebuild failed")

    def broken_restore(_rotated: Path) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(ctx, "_rebuild_until_checkpoint", broken_rebuild)
    monkeypatch.setattr(ctx, "_restore_rotated_sync", broken_restore)
    with pytest.raises(RuntimeError, match="Failed to restore the context file"):
        await ctx.revert_to(0)

    assert len(ctx.history) == len(saved_history)
