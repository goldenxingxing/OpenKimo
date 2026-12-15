"""Tests for the cancel watchdog.

The stop button forwards a ``cancel`` and the UI then waits for the session to
go non-busy. When the worker's unwind wedges (observed on Windows), that wait
was unbounded. The watchdog bounds it: still busy ``CANCEL_WATCHDOG_S`` after
the cancel, and the worker is terminated — the session lives on disk, and the
next prompt auto-starts a fresh worker.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

import kimo_cli.web.runner.process as process_module
from kimo_cli.web.runner.process import SessionProcess


@pytest.fixture(autouse=True)
def fast_watchdog(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(process_module, "CANCEL_WATCHDOG_S", 0.05)


@pytest.mark.asyncio
async def test_watchdog_terminates_a_worker_that_ignores_the_cancel() -> None:
    sp = SessionProcess(uuid4())
    sp._in_flight_prompt_ids.add("prompt-1")
    stopped = asyncio.Event()

    async def fake_stop_worker(*, reason: str | None = None, emit_status: bool = True) -> None:
        assert reason == "cancel_watchdog"
        stopped.set()

    sp.stop_worker = fake_stop_worker  # type: ignore[method-assign]

    await asyncio.wait_for(sp._cancel_watchdog({"prompt-1"}), timeout=5)

    assert stopped.is_set()


@pytest.mark.asyncio
async def test_watchdog_stands_down_when_the_cancelled_turn_ends() -> None:
    sp = SessionProcess(uuid4())
    sp._in_flight_prompt_ids.add("prompt-1")

    stop_worker = AsyncMock()
    sp.stop_worker = stop_worker  # type: ignore[method-assign]

    async def answer_prompt_later() -> None:
        await asyncio.sleep(0.02)
        sp._in_flight_prompt_ids.clear()
        # A prompt sent after the cancel starts its own turn: the watchdog
        # only tracks the cancelled one.
        sp._in_flight_prompt_ids.add("prompt-2")

    await asyncio.gather(sp._cancel_watchdog({"prompt-1"}), answer_prompt_later())
    await asyncio.sleep(0.2)

    stop_worker.assert_not_awaited()


@pytest.mark.asyncio
async def test_watchdog_ignores_prompts_that_started_after_the_cancel() -> None:
    """The intersection check: only prompts in flight at cancel time count."""
    sp = SessionProcess(uuid4())
    sp._in_flight_prompt_ids.add("prompt-2")  # a later turn, slow on its own

    stop_worker = AsyncMock()
    sp.stop_worker = stop_worker  # type: ignore[method-assign]

    await asyncio.wait_for(sp._cancel_watchdog({"prompt-1"}), timeout=5)
    await asyncio.sleep(0.1)

    stop_worker.assert_not_awaited()


@pytest.mark.asyncio
async def test_stop_worker_cancels_an_armed_watchdog() -> None:
    """A deliberate stop supersedes the watchdog — no double termination."""
    sp = SessionProcess(uuid4())
    sp._in_flight_prompt_ids.add("prompt-1")
    sp._arm_cancel_watchdog({"prompt-1"})
    task = sp._cancel_watchdog_task
    assert task is not None and not task.done()

    # No process and no read task: stop_worker takes the fast path through,
    # only cancelling the watchdog and clearing state.
    sp._process = None
    sp._read_task = None

    await asyncio.wait_for(sp.stop_worker(reason="stop"), timeout=5)
    await asyncio.sleep(0.01)

    assert sp._cancel_watchdog_task is None
    assert task.cancelled() or task.done()


@pytest.mark.asyncio
async def test_send_message_arms_the_watchdog_for_a_busy_cancel() -> None:
    sp = SessionProcess(uuid4())
    sp._in_flight_prompt_ids.add("prompt-1")

    stdin = MagicMock()
    stdin.write = MagicMock()
    stdin.drain = AsyncMock()
    process = MagicMock()
    process.returncode = None  # alive
    process.stdin = stdin
    sp._process = process

    async def fake_start(**kwargs) -> None:
        return None

    sp.start = fake_start  # type: ignore[method-assign]

    message = json.dumps({"jsonrpc": "2.0", "method": "cancel", "id": "cancel-1"})
    await asyncio.wait_for(sp.send_message(message), timeout=5)

    assert sp._cancel_watchdog_task is not None
    sp._cancel_watchdog_task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await sp._cancel_watchdog_task


def _attach_fake_worker(sp: SessionProcess) -> MagicMock:
    stdin = MagicMock()
    stdin.write = MagicMock()
    stdin.drain = AsyncMock()
    process = MagicMock()
    process.returncode = None
    process.stdin = stdin
    sp._process = process

    async def fake_start(**kwargs) -> None:
        return None

    sp.start = fake_start  # type: ignore[method-assign]
    return stdin


async def _turn_event(sp: SessionProcess, params: object) -> None:
    from kimo_cli.wire.jsonrpc import JSONRPCEventMessage

    await sp._handle_out_message(JSONRPCEventMessage(method="event", params=params))  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_autonomous_turn_marks_busy_and_forwards_cancel() -> None:
    """Background follow-up turns have no prompt id, but must still be cancellable."""
    from kimo_cli.wire.types import TurnBegin, TurnEnd

    sp = SessionProcess(uuid4())
    sp._broadcast = AsyncMock()  # type: ignore[method-assign]
    stdin = _attach_fake_worker(sp)

    await _turn_event(sp, TurnBegin(user_input="follow up"))

    assert sp.is_busy is True
    assert sp.status.state == "busy"

    message = json.dumps({"jsonrpc": "2.0", "method": "cancel", "id": "cancel-1"})
    await asyncio.wait_for(sp.send_message(message), timeout=5)

    stdin.write.assert_called_once()
    written = stdin.write.call_args.args[0].decode()
    assert '"method":"cancel"' in written.replace(" ", "")
    assert sp._cancel_watchdog_task is not None
    sp._cancel_watchdog_task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await sp._cancel_watchdog_task

    await _turn_event(sp, TurnEnd(interrupt_reason="user_cancelled"))
    assert sp.is_busy is False
    assert sp.status.state == "idle"


@pytest.mark.asyncio
async def test_watchdog_terminates_an_unresponsive_autonomous_turn() -> None:
    from kimo_cli.wire.types import TurnBegin

    sp = SessionProcess(uuid4())
    sp._broadcast = AsyncMock()  # type: ignore[method-assign]
    _attach_fake_worker(sp)
    stopped = asyncio.Event()

    async def fake_stop_worker(*, reason: str | None = None, emit_status: bool = True) -> None:
        assert reason == "cancel_watchdog"
        stopped.set()

    sp.stop_worker = fake_stop_worker  # type: ignore[method-assign]

    await _turn_event(sp, TurnBegin(user_input="follow up"))
    message = json.dumps({"jsonrpc": "2.0", "method": "cancel", "id": "cancel-1"})
    await asyncio.wait_for(sp.send_message(message), timeout=5)

    await asyncio.wait_for(stopped.wait(), timeout=5)
    if sp._cancel_watchdog_task is not None:
        with contextlib.suppress(asyncio.CancelledError):
            await sp._cancel_watchdog_task


@pytest.mark.asyncio
async def test_watchdog_ignores_autonomous_turn_started_after_the_cancel() -> None:
    from kimo_cli.wire.types import TurnBegin, TurnEnd

    sp = SessionProcess(uuid4())
    sp._broadcast = AsyncMock()  # type: ignore[method-assign]
    _attach_fake_worker(sp)
    stop_worker = AsyncMock()
    sp.stop_worker = stop_worker  # type: ignore[method-assign]

    await _turn_event(sp, TurnBegin(user_input="first"))
    sp._arm_cancel_watchdog(set())
    await _turn_event(sp, TurnEnd(interrupt_reason="user_cancelled"))
    await _turn_event(sp, TurnBegin(user_input="second"))
    await asyncio.sleep(0.2)

    stop_worker.assert_not_awaited()


@pytest.mark.asyncio
async def test_idle_cancel_returns_success_without_writing_to_worker() -> None:
    sp = SessionProcess(uuid4())
    sp._broadcast = AsyncMock()  # type: ignore[method-assign]
    stdin = _attach_fake_worker(sp)

    message = json.dumps({"jsonrpc": "2.0", "method": "cancel", "id": "cancel-1"})
    await asyncio.wait_for(sp.send_message(message), timeout=5)

    stdin.write.assert_not_called()
    sp._broadcast.assert_awaited_once()  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_subagent_turn_events_do_not_toggle_root_busy_state() -> None:
    from kimo_cli.wire.types import SubagentEvent, TurnBegin

    sp = SessionProcess(uuid4())
    sp._broadcast = AsyncMock()  # type: ignore[method-assign]

    await _turn_event(
        sp,
        SubagentEvent(
            parent_tool_call_id="call-1",
            agent_id="a1",
            subagent_type="coder",
            event=TurnBegin(user_input="subtask"),
        ),
    )

    assert sp.is_busy is False
