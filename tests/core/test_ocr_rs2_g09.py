from __future__ import annotations

import asyncio
from unittest.mock import MagicMock

import pytest

from kimo_cli.hooks.config import HookDef
from kimo_cli.hooks.engine import HookEngine, WireHookSubscription
from kimo_cli.soul.kimosoul import KimoSoul
from kimo_cli.wire.jsonrpc import (
    ClientInfo,
    JSONRPCInitializeMessage,
    JSONRPCSuccessResponse,
)
from kimo_cli.wire.server import WireServer


def _sub(sub_id: str, event: str = "PreToolUse", matcher: str = "Bash") -> WireHookSubscription:
    return WireHookSubscription(id=sub_id, event=event, matcher=matcher, timeout=30)


def _init_msg(hooks: list[dict] | None = None) -> JSONRPCInitializeMessage:
    return JSONRPCInitializeMessage(
        id="init-1",
        params=JSONRPCInitializeMessage.Params(
            protocol_version="1.0",
            client=ClientInfo(name="test-client", version="1"),
            hooks=hooks,  # type: ignore[arg-type]
        ),
    )


def test_replace_wire_subscriptions_replaces_and_clears_idempotently() -> None:
    eng = HookEngine(hooks=[HookDef(event="PreToolUse", command="true")])
    eng.add_wire_subscriptions([_sub("w1"), _sub("w2", event="PostToolUse")])

    eng.replace_wire_subscriptions([_sub("w3", event="Stop")])
    assert eng.summary == {"PreToolUse": 1, "Stop": 1}
    assert eng.has_hooks_for("PostToolUse") is False

    # Idempotent on repeated replacement with the same input.
    eng.replace_wire_subscriptions([_sub("w3", event="Stop")])
    assert eng.summary == {"PreToolUse": 1, "Stop": 1}

    # Empty replacement clears wire subs but leaves server-side hooks intact.
    eng.replace_wire_subscriptions([])
    assert eng.summary == {"PreToolUse": 1}
    assert eng.has_hooks is True
    assert eng.has_hooks_for("PreToolUse") is True


@pytest.mark.asyncio
async def test_reinitialize_replaces_wire_subscriptions_including_empty() -> None:
    soul = MagicMock()
    engine = HookEngine()
    soul.hook_engine = engine
    soul.available_slash_commands = []
    server = WireServer(soul)

    def hook_payload(sub_id: str, event: str = "PreToolUse") -> dict:
        return {"id": sub_id, "event": event, "matcher": "Bash", "timeout": 10}

    r1 = await server._handle_initialize(
        _init_msg([hook_payload("s1"), hook_payload("s2", "PostToolUse")])
    )
    assert isinstance(r1, JSONRPCSuccessResponse)
    assert engine.has_hooks_for("PreToolUse") is True
    assert engine.has_hooks_for("PostToolUse") is True

    # Reconnect with fewer hooks drops the removed subscription.
    r2 = await server._handle_initialize(_init_msg([hook_payload("s1", "Stop")]))
    assert isinstance(r2, JSONRPCSuccessResponse)
    assert engine.has_hooks_for("PreToolUse") is False
    assert engine.has_hooks_for("PostToolUse") is False
    assert engine.has_hooks_for("Stop") is True

    # Reconnect with empty hooks clears all wire subscriptions.
    r3 = await server._handle_initialize(_init_msg([]))
    assert isinstance(r3, JSONRPCSuccessResponse)
    assert engine.has_hooks_for("Stop") is False
    assert engine.has_hooks is False

    # Reconnect with hooks omitted (None) also clears any residual wire subs.
    engine.replace_wire_subscriptions([_sub("s9")])
    r4 = await server._handle_initialize(_init_msg(None))
    assert isinstance(r4, JSONRPCSuccessResponse)
    assert engine.has_hooks is False


@pytest.mark.asyncio
async def test_shutdown_continues_cleanup_when_write_task_failed() -> None:
    soul = MagicMock(spec=KimoSoul)
    server = WireServer(soul)

    async def boom() -> None:
        raise BrokenPipeError("pipe closed")

    write_task = asyncio.create_task(boom())
    followup_task = asyncio.create_task(asyncio.sleep(60))
    root_hub_task = asyncio.create_task(asyncio.sleep(60))
    server._write_task = write_task
    server._followup_task = followup_task
    server._root_hub_task = root_hub_task
    queue_sentinel = MagicMock()
    server._root_hub_queue = queue_sentinel

    writer = MagicMock()
    closed = asyncio.Event()

    async def wait_closed() -> None:
        closed.set()

    writer.close = MagicMock()
    writer.wait_closed = wait_closed
    server._writer = writer
    await asyncio.sleep(0)  # let write_task fail before _shutdown awaits it

    await server._shutdown()  # must not raise BrokenPipeError

    assert followup_task.cancelled() or followup_task.cancelling()
    assert root_hub_task.cancelled() or root_hub_task.cancelling()
    assert server._followup_task is None
    assert server._root_hub_task is None
    soul.runtime.root_wire_hub.unsubscribe.assert_called_once_with(queue_sentinel)
    assert server._root_hub_queue is None
    writer.close.assert_called_once_with()
    assert closed.is_set()
    assert server._writer is None
    assert server._initialized is False
