"""Recorder-sync barrier and the worker-side ``prepare_replay`` handler.

A client attaching mid-stream replays wire.jsonl, which only holds flushed
(merged) messages; the in-progress segment lives in the merge buffer. The
``prepare_replay`` request flushes that buffer and acks only after the
recorder has written it, so the replay that follows is complete.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import Mock

import pytest
from kosong.message import TextPart, ThinkPart, ToolCall

import kimo_cli.soul as soul_module
from kimo_cli.wire import Wire
from kimo_cli.wire.file import WireFile
from kimo_cli.wire.jsonrpc import (
    JSONRPCInMessageAdapter,
    JSONRPCPrepareReplayMessage,
    JSONRPCSuccessResponse,
)
from kimo_cli.wire.server import WireServer


def test_prepare_replay_is_an_inbound_method() -> None:
    parsed = JSONRPCInMessageAdapter.validate_python(
        {"jsonrpc": "2.0", "method": "prepare_replay", "id": "r1", "params": None}
    )
    assert isinstance(parsed, JSONRPCPrepareReplayMessage)
    assert parsed.id == "r1"


@pytest.mark.asyncio
async def test_sync_returns_immediately_without_recorder() -> None:
    wire = Wire()  # no file backend
    wire.soul_side.send(ThinkPart(think="unrecorded"))
    # No recorder: nothing to wait for, must not hang.
    await asyncio.wait_for(wire.wait_recorder_synced(), timeout=1.0)
    wire.shutdown()


@pytest.mark.asyncio
async def test_unflushed_buffer_is_not_on_disk(tmp_path: Path) -> None:
    """Pins the bug being fixed: before any flush the file has nothing of
    the in-progress segment, which is all a replaying client sees."""
    wire = Wire(file_backend=WireFile(tmp_path / "wire.jsonl"))
    wire.soul_side.send(ThinkPart(think="still in memory"))
    await wire.wait_recorder_synced()  # nothing published to merged yet

    wire_file = tmp_path / "wire.jsonl"
    assert not wire_file.exists() or "still in memory" not in wire_file.read_text()
    wire.shutdown()
    await wire.join()


@pytest.mark.asyncio
async def test_flush_then_sync_lands_partial_segment_on_disk(tmp_path: Path) -> None:
    wire = Wire(file_backend=WireFile(tmp_path / "wire.jsonl"))
    wire.soul_side.send(ThinkPart(think="partial "))
    wire.soul_side.send(ThinkPart(think="thinking"))

    wire.soul_side.flush()
    await asyncio.wait_for(wire.wait_recorder_synced(), timeout=5.0)

    content = (tmp_path / "wire.jsonl").read_text()
    assert "partial thinking" in content
    wire.shutdown()
    await wire.join()


@pytest.mark.asyncio
async def test_sync_waits_for_everything_published_so_far(tmp_path: Path) -> None:
    wire = Wire(file_backend=WireFile(tmp_path / "wire.jsonl"))
    wire.soul_side.send(TextPart(text="one"))
    wire.soul_side.flush()
    wire.soul_side.send(TextPart(text="two"))
    wire.soul_side.flush()

    await asyncio.wait_for(wire.wait_recorder_synced(), timeout=5.0)

    content = (tmp_path / "wire.jsonl").read_text()
    assert "one" in content and "two" in content
    wire.shutdown()
    await wire.join()


@pytest.mark.asyncio
async def test_waiter_survives_recorder_exit(tmp_path: Path) -> None:
    """A recorder that goes away resolves pending waiters instead of
    hanging the client attach that asked for the sync."""
    wire = Wire(file_backend=WireFile(tmp_path / "wire.jsonl"))
    wire.soul_side.send(ThinkPart(think="x"))
    wire.soul_side.flush()
    wire.shutdown()  # recorder drains and exits
    await asyncio.wait_for(wire.wait_recorder_synced(), timeout=5.0)
    await wire.join()


@pytest.mark.asyncio
async def test_sync_after_recorder_exit_does_not_hang(tmp_path: Path) -> None:
    """If the recorder already exited with messages unrecorded (e.g. lease
    lost while the soul side keeps publishing), a later sync request must
    return instead of queueing a waiter nobody will ever resolve."""
    wire = Wire(file_backend=WireFile(tmp_path / "wire.jsonl"))
    wire.soul_side.send(ThinkPart(think="x"))
    wire.soul_side.flush()
    await asyncio.wait_for(wire.wait_recorder_synced(), timeout=5.0)
    wire.shutdown()
    await wire.join()

    # Simulate the soul side having published more after the recorder died:
    # recorded < published, the exact condition that used to hang forever.
    wire._merged_published = wire._merged_recorded + 1
    await asyncio.wait_for(wire.wait_recorder_synced(), timeout=5.0)


@pytest.mark.asyncio
async def test_handler_flushes_active_wire_and_acks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wire = Wire(file_backend=WireFile(tmp_path / "wire.jsonl"))
    wire.soul_side.send(ThinkPart(think="in-progress thought"))
    monkeypatch.setattr(soul_module, "_active_wire", wire)

    server = WireServer(soul=Mock())
    resp = await server._handle_prepare_replay(JSONRPCPrepareReplayMessage(id="r1"))

    assert isinstance(resp, JSONRPCSuccessResponse)
    assert resp.id == "r1"
    assert "in-progress thought" in (tmp_path / "wire.jsonl").read_text()
    wire.shutdown()
    await wire.join()


@pytest.mark.asyncio
async def test_handler_acks_when_no_turn_is_running(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(soul_module, "_active_wire", None)

    server = WireServer(soul=Mock())
    resp = await server._handle_prepare_replay(JSONRPCPrepareReplayMessage(id="r2"))

    assert isinstance(resp, JSONRPCSuccessResponse)
    assert resp.id == "r2"


@pytest.mark.asyncio
async def test_handler_flushes_parked_wait_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The parked-on-TaskOutput scenario from the session-switch design:
    while the turn waits, nothing follows the tool call to force a flush,
    so the wait card itself lives only in the merge buffer. A replay
    without prepare_replay would miss the thinking *and* the wait card.
    """
    wire = Wire(file_backend=WireFile(tmp_path / "wire.jsonl"))
    wire.soul_side.send(ThinkPart(think="deciding to wait for the background task"))
    wire.soul_side.send(
        ToolCall(id="call_wait", function={"name": "TaskOutput", "arguments": "{}"})
    )
    # Parked: no further messages. The tool call is still memory-only.
    wire_file = tmp_path / "wire.jsonl"
    assert not wire_file.exists() or "TaskOutput" not in wire_file.read_text()

    monkeypatch.setattr(soul_module, "_active_wire", wire)
    server = WireServer(soul=Mock())
    resp = await server._handle_prepare_replay(JSONRPCPrepareReplayMessage(id="r1"))

    assert isinstance(resp, JSONRPCSuccessResponse)
    content = wire_file.read_text()
    assert "deciding to wait for the background task" in content
    assert "TaskOutput" in content
    wire.shutdown()
    await wire.join()
