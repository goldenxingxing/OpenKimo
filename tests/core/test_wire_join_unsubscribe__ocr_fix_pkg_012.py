"""OCR fix pkg_012: recorder subscription is dropped on exit; join is shielded."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from kosong.message import TextPart

from kimo_cli.wire import Wire
from kimo_cli.wire.file import WireFile


@pytest.mark.asyncio
async def test_recorder_unsubscribes_when_it_exits(tmp_path: Path) -> None:
    wire = Wire(file_backend=WireFile(tmp_path / "wire.jsonl"))
    assert len(wire._merged_queue._queues) == 1  # the recorder's subscription

    wire.soul_side.send(TextPart(text="bye"))
    wire.soul_side.flush()
    wire.shutdown()
    await asyncio.wait_for(wire.join(), timeout=5.0)

    # No orphaned queue keeps receiving (and retaining) merged messages.
    assert wire._merged_queue._queues == set()


@pytest.mark.asyncio
async def test_cancelling_the_caller_does_not_cancel_the_recorder(tmp_path: Path) -> None:
    wire = Wire(file_backend=WireFile(tmp_path / "wire.jsonl"))
    for i in range(20):
        wire.soul_side.send(TextPart(text=f"msg-{i}"))
    wire.soul_side.flush()
    wire.shutdown()

    async def waiter() -> None:
        await wire.join()

    task = asyncio.create_task(waiter())
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    # The caller's cancellation propagated and did NOT abort the drain: the
    # recorder keeps writing what shutdown() had queued.
    await asyncio.wait_for(wire.join(), timeout=5.0)
    content = (tmp_path / "wire.jsonl").read_text()
    for i in range(20):
        assert f"msg-{i}" in content
