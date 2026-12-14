"""Gateway side of ``prepare_replay``: request/response correlation and the
replay-backlog purge that keeps flushed content from being delivered twice
(once from wire.jsonl replay, once from the live queue)."""

from __future__ import annotations

import asyncio
import json
from typing import Any
from unittest.mock import Mock
from uuid import uuid4

import pytest

from kimo_cli.web.runner.process import SessionProcess, _WebSocketChannel
from kimo_cli.wire.jsonrpc import (
    JSONRPCErrorObject,
    JSONRPCErrorResponse,
    JSONRPCInMessageAdapter,
    JSONRPCPrepareReplayMessage,
    JSONRPCSuccessResponse,
)


class _FakeStdin:
    def __init__(self) -> None:
        self.written: list[bytes] = []

    def write(self, data: bytes) -> None:
        self.written.append(data)

    async def drain(self) -> None:
        pass


class _FakeProcess:
    def __init__(self) -> None:
        self.stdin: _FakeStdin | None = _FakeStdin()
        self.returncode: int | None = None


def _sent_payload(proc: _FakeProcess) -> dict[str, Any]:
    assert proc.stdin is not None and len(proc.stdin.written) == 1
    return json.loads(proc.stdin.written[0].decode())


@pytest.mark.asyncio
async def test_prepare_replay_without_worker_is_a_noop() -> None:
    session = SessionProcess(uuid4())
    assert await session.prepare_replay(timeout=0.1) is False


@pytest.mark.asyncio
async def test_prepare_replay_sends_request_and_resolves_on_ack(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = SessionProcess(uuid4())
    process = _FakeProcess()
    monkeypatch.setattr(session, "_process", process, raising=False)

    task = asyncio.create_task(session.prepare_replay(timeout=5.0))
    await asyncio.sleep(0)

    payload = _sent_payload(process)
    assert payload["method"] == "prepare_replay"
    # Whatever is written must survive a round trip through the real parser.
    assert isinstance(
        JSONRPCInMessageAdapter.validate_python(payload), JSONRPCPrepareReplayMessage
    )

    await session._handle_out_message(
        JSONRPCSuccessResponse(id=payload["id"], result={"status": "ok"})
    )
    assert await task is True


@pytest.mark.asyncio
async def test_prepare_replay_resolves_false_on_error_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = SessionProcess(uuid4())
    process = _FakeProcess()
    monkeypatch.setattr(session, "_process", process, raising=False)

    task = asyncio.create_task(session.prepare_replay(timeout=5.0))
    await asyncio.sleep(0)
    payload = _sent_payload(process)

    await session._handle_out_message(
        JSONRPCErrorResponse(
            id=payload["id"],
            error=JSONRPCErrorObject(code=-32601, message="Method not found"),
        )
    )
    assert await task is False


@pytest.mark.asyncio
async def test_prepare_replay_times_out_without_ack(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = SessionProcess(uuid4())
    monkeypatch.setattr(session, "_process", _FakeProcess(), raising=False)

    assert await session.prepare_replay(timeout=0.05) is False
    assert not session._prepare_replay_waiters


@pytest.mark.asyncio
async def test_ack_purges_replay_backlog_but_not_live_channels(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Everything queued for a replaying channel up to the ack is in
    wire.jsonl (the ack follows flush + recorder sync), so keeping it would
    deliver those chunks twice. A live channel's queue is in no replay."""
    session = SessionProcess(uuid4())
    process = _FakeProcess()
    monkeypatch.setattr(session, "_process", process, raising=False)

    replaying = _WebSocketChannel(Mock())
    replaying.enqueue('{"jsonrpc":"2.0","method":"event","params":{"type":"think"}}')
    live = _WebSocketChannel(Mock())
    live._task = asyncio.create_task(asyncio.sleep(60))  # started writing == live
    live.enqueue('{"jsonrpc":"2.0","method":"event","params":{"type":"think"}}')
    session._channels = {Mock(): replaying, Mock(): live}

    task = asyncio.create_task(session.prepare_replay(timeout=5.0))
    await asyncio.sleep(0)
    payload = _sent_payload(process)
    await session._handle_out_message(
        JSONRPCSuccessResponse(id=payload["id"], result={"status": "ok"})
    )

    assert await task is True
    assert not replaying._queue
    assert len(live._queue) == 1
    live._task.cancel()


@pytest.mark.asyncio
async def test_worker_death_settles_waiters() -> None:
    session = SessionProcess(uuid4())
    fut: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
    session._prepare_replay_waiters["dead"] = fut

    session._settle_prepare_replay_waiters(False)

    assert fut.done() and fut.result() is False
