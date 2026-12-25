"""Regression tests for W04 OCR bugs (C17, M070, C33, session_fork video refs)."""

from __future__ import annotations

import asyncio
import json
import threading
from pathlib import Path

import pytest
from kosong.message import Message

from kimo_cli.analytics.wire_scan import iter_wire_events
from kimo_cli.session_fork import _copy_referenced_videos
from kimo_cli.session_lease import LeaseLostError, SessionLease, claim_session_lease
from kimo_cli.soul.context import Context
from kimo_cli.wire.events import collect_events_with_origin
from kimo_cli.wire.file import WireFile
from kimo_cli.wire.types import TurnBegin


async def _seed_checkpointed_context(tmp_path: Path) -> tuple[Path, Context, bytes]:
    path = tmp_path / "context.jsonl"
    lease = claim_session_lease(tmp_path)
    ctx = Context(path, lease=lease)
    await ctx.write_system_prompt("system prompt")
    await ctx.append_message(Message(role="user", content="before checkpoint"))
    await ctx.checkpoint(add_user_message=False)
    await ctx.append_message(Message(role="assistant", content="after checkpoint"))
    return path, ctx, path.read_bytes()


@pytest.mark.asyncio
async def test_c17_lost_lease_without_new_canonical_restores_original_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path, ctx, original_bytes = await _seed_checkpointed_context(tmp_path)
    original_rebuild = ctx._rebuild_until_checkpoint
    claimed: list[SessionLease] = []

    async def _rebuild_then_lose_lease(*args, **kwargs) -> None:
        await original_rebuild(*args, **kwargs)
        # Take over the lease while the rebuilt tmp file has not been committed,
        # but do not create a new canonical context.jsonl yet.
        claimed.append(claim_session_lease(tmp_path))

    monkeypatch.setattr(ctx, "_rebuild_until_checkpoint", _rebuild_then_lose_lease)

    with pytest.raises(LeaseLostError):
        await ctx.revert_to(0)

    assert claimed and path.exists()
    assert path.read_bytes() == original_bytes
    # In-memory state also rolled back to the pre-revert snapshot.
    assert [m.extract_text() for m in ctx.history] == ["before checkpoint", "after checkpoint"]

    successor = Context(path, lease=claimed[0])
    assert await successor.restore() is True
    assert [m.extract_text() for m in successor.history] == [
        "before checkpoint",
        "after checkpoint",
    ]


@pytest.mark.asyncio
async def test_c17_lost_lease_with_new_owner_canonical_does_not_clobber_new_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path, ctx, _original_bytes = await _seed_checkpointed_context(tmp_path)
    original_rebuild = ctx._rebuild_until_checkpoint
    new_canonical_bytes: list[bytes] = []

    async def _rebuild_takeover_and_write(*args, **kwargs) -> None:
        await original_rebuild(*args, **kwargs)
        new_lease = claim_session_lease(tmp_path)
        new_ctx = Context(path, lease=new_lease)
        await new_ctx.append_message(Message(role="user", content="new owner epoch message"))
        new_canonical_bytes.append(path.read_bytes())

    monkeypatch.setattr(ctx, "_rebuild_until_checkpoint", _rebuild_takeover_and_write)

    with pytest.raises(LeaseLostError):
        await ctx.revert_to(0)

    assert path.read_bytes() == new_canonical_bytes[0]
    restored_new_owner = Context(path)
    assert await restored_new_owner.restore() is True
    assert [m.extract_text() for m in restored_new_owner.history] == ["new owner epoch message"]


@pytest.mark.asyncio
async def test_c17_lost_lease_epoch_rewrite_without_canonical_still_restores(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Even a lease.json epoch bump that is not accompanied by a canonical write restores."""
    path, ctx, original_bytes = await _seed_checkpointed_context(tmp_path)
    original_rebuild = ctx._rebuild_until_checkpoint

    async def _rebuild_then_bump_epoch(*args, **kwargs) -> None:
        await original_rebuild(*args, **kwargs)
        lease_file = tmp_path / "lease.json"
        payload = json.loads(lease_file.read_text(encoding="utf-8"))
        payload["epoch"] += 1
        lease_file.write_text(json.dumps(payload), encoding="utf-8")

    monkeypatch.setattr(ctx, "_rebuild_until_checkpoint", _rebuild_then_bump_epoch)

    with pytest.raises(LeaseLostError):
        await ctx.revert_to(0)

    assert path.read_bytes() == original_bytes


@pytest.mark.asyncio
async def test_m070_wire_append_verify_and_write_share_claim_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A takeover requested after verify cannot land before the flock write."""
    old_lease = claim_session_lease(tmp_path)
    wire_file = WireFile(tmp_path / "wire.jsonl", lease=old_lease)
    verified = threading.Event()
    allow_write = threading.Event()
    original_verify = SessionLease.verify

    def _pause_after_verify(lease: SessionLease) -> None:
        original_verify(lease)
        if lease is old_lease:
            verified.set()
            assert allow_write.wait(timeout=5)

    monkeypatch.setattr(SessionLease, "verify", _pause_after_verify)
    write_task = asyncio.create_task(wire_file.append_message(TurnBegin(user_input="old write")))
    assert await asyncio.to_thread(verified.wait, 5)
    assert wire_file.path.name == "wire.jsonl"

    loop = asyncio.get_running_loop()
    takeover = loop.run_in_executor(None, claim_session_lease, tmp_path)
    await asyncio.sleep(0.1)
    assert not takeover.done(), "takeover must wait for the verified wire append"
    assert not wire_file.path.exists() or "old write" not in wire_file.path.read_text(
        encoding="utf-8"
    )

    allow_write.set()
    await write_task
    new_lease = await takeover
    assert new_lease.epoch == old_lease.epoch + 1
    content_after_takeover = wire_file.path.read_text(encoding="utf-8")
    assert content_after_takeover.count("TurnBegin") == 1
    assert "old write" in content_after_takeover

    with pytest.raises(LeaseLostError):
        await wire_file.append_message(TurnBegin(user_input="stale write"))
    assert wire_file.path.read_text(encoding="utf-8") == content_after_takeover


def test_c33_collect_events_with_origin_depth_2000_iterative_order_and_origin() -> None:
    msg: dict = {"type": "ToolCall", "payload": {"tool_name": "Bash"}}
    for i in range(1999, -1, -1):
        msg = {
            "type": "SubagentEvent",
            "payload": {"subagent_type": f"agent_{i}", "event": msg},
        }

    out: list[tuple[str, str, dict]] = []
    collect_events_with_origin(msg["type"], msg["payload"], out)
    assert out == [("agent_1999", "ToolCall", {"tool_name": "Bash"})]

    # Innermost type attribution and fallback labels match recursive semantics.
    fallback: list[tuple[str, str, dict]] = []
    collect_events_with_origin(
        "SubagentEvent",
        {
            "subagent_type": "outer",
            "event": {
                "type": "SubagentEvent",
                "payload": {"subagent_type": "", "event": {"type": "TurnEnd", "payload": {}}},
            },
        },
        fallback,
        origin="ignored",
    )
    assert fallback == [("subagent", "TurnEnd", {})]

    # Envelopes without a usable inner event are still skipped, not emitted.
    skipped: list[tuple[str, str, dict]] = []
    collect_events_with_origin("SubagentEvent", {"event": {"type": "", "payload": {}}}, skipped)
    collect_events_with_origin("SubagentEvent", {}, skipped)
    assert skipped == []


def test_c33_iter_wire_events_depth_2000_no_recursion_error(tmp_path: Path) -> None:
    msg: dict = {"type": "ToolCall", "payload": {"tool_name": "Bash"}}
    for i in range(1999, -1, -1):
        msg = {
            "type": "SubagentEvent",
            "payload": {"subagent_type": f"agent_{i}", "event": msg},
        }

    def _line(ts: float, msg_type: str, payload: dict) -> str:
        return json.dumps({"timestamp": ts, "message": {"type": msg_type, "payload": payload}})

    wire_path = tmp_path / "wire.jsonl"
    wire_path.write_text(
        "\n".join(
            [
                json.dumps({"type": "metadata", "protocol_version": "1.0"}),
                _line(1.0, "TurnEnd", {}),
                _line(2.0, msg["type"], msg["payload"]),
                _line(3.0, "TurnBegin", {}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    events = list(iter_wire_events(wire_path))
    assert [(ts, ev_type, origin) for ts, ev_type, _payload, origin in events] == [
        (1.0, "TurnEnd", "main"),
        (2.0, "ToolCall", "agent_1999"),
        (3.0, "TurnBegin", "main"),
    ]


def test_session_fork_video_url_strips_query_fragment_and_markdown_trailing_chars(
    tmp_path: Path,
) -> None:
    source_dir = tmp_path / "src"
    new_dir = tmp_path / "dst"
    uploads = source_dir / "uploads"
    uploads.mkdir(parents=True)
    (uploads / "test.mp4").write_bytes(b"plain video")
    (uploads / "clip(1).mp4").write_bytes(b"paren video")

    wire_lines = [
        json.dumps({"text": "![a](uploads/test.mp4)"}),
        json.dumps({"text": "![b](uploads/test.mp4?token=abc&x=1)"}),
        json.dumps({"text": "![c](uploads/test.mp4#t=12)"}),
        json.dumps({"text": "视频见 uploads/test.mp4。"}),
        json.dumps({"text": "![d](uploads/clip(1).mp4)"}),
        json.dumps({"text": "uploads/clip(1).mp4?download=1)"}),
    ]
    _copy_referenced_videos(source_dir, new_dir, wire_lines)

    assert (new_dir / "uploads" / "test.mp4").read_bytes() == b"plain video"
    assert (new_dir / "uploads" / "clip(1).mp4").read_bytes() == b"paren video"
    sent = json.loads((new_dir / "uploads" / ".sent").read_text(encoding="utf-8"))
    assert sorted(sent) == ["clip(1).mp4", "test.mp4"]
