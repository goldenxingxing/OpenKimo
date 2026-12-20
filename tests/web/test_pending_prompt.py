"""A prompt the worker cannot start right now is held by the runner, not refused.

The worker answers PROMPT_NOT_NOW when a turn is running and cannot be
interrupted; it is the only component that knows that, against live state. The
runner then holds the prompt and runs it when the turn ends. Previously the
refusal was surfaced to the browser, whose in-memory queue only drained while
that session stayed open — switching away stranded the message (session
1ec41a13, 22:06-22:30).
"""

from __future__ import annotations

import json
from uuid import uuid4

import pytest

from kimo_cli.web.runner.process import SessionProcess
from kimo_cli.wire.jsonrpc import (
    ErrorCodes,
    JSONRPCErrorObject,
    JSONRPCErrorResponse,
)


def _raw(prompt_id: str) -> str:
    return json.dumps(
        {
            "jsonrpc": "2.0",
            "method": "prompt",
            "id": prompt_id,
            "params": {"user_input": prompt_id},
        }
    )


def _not_now(prompt_id: str) -> JSONRPCErrorResponse:
    return JSONRPCErrorResponse(
        id=prompt_id,
        error=JSONRPCErrorObject(code=ErrorCodes.PROMPT_NOT_NOW, message="busy"),
    )


def _in_flight(sp: SessionProcess, *prompt_ids: str) -> None:
    for prompt_id in prompt_ids:
        sp._in_flight_prompt_ids.add(prompt_id)
        sp._in_flight_prompt_raw[prompt_id] = _raw(prompt_id)


def _refuse(sp: SessionProcess, *prompt_ids: str) -> None:
    """Mirror the real path: the prompt was in flight, the worker said not-now,
    and the response handler took it out of the in-flight set."""
    for prompt_id in prompt_ids:
        _in_flight(sp, prompt_id)
        assert sp._hold_refused_prompt(_not_now(prompt_id)) is True
        sp._in_flight_prompt_ids.discard(prompt_id)


@pytest.mark.anyio
async def test_a_refused_prompt_is_held_and_not_surfaced() -> None:
    sp = SessionProcess(uuid4())
    _in_flight(sp, "p1")

    assert sp._hold_refused_prompt(_not_now("p1")) is True
    assert sp.pending_prompt_count == 1
    assert "p1" not in sp._in_flight_prompt_raw


@pytest.mark.anyio
async def test_a_refusal_for_an_unknown_prompt_surfaces() -> None:
    sp = SessionProcess(uuid4())

    assert sp._hold_refused_prompt(_not_now("ghost")) is False
    assert sp.pending_prompt_count == 0


@pytest.mark.anyio
async def test_other_errors_are_not_held() -> None:
    sp = SessionProcess(uuid4())
    _in_flight(sp, "p1")
    other = JSONRPCErrorResponse(
        id="p1",
        error=JSONRPCErrorObject(code=ErrorCodes.INVALID_STATE, message="replaying"),
    )

    assert sp._hold_refused_prompt(other) is False
    assert sp.pending_prompt_count == 0


@pytest.mark.anyio
async def test_a_full_hold_queue_surfaces_the_refusal() -> None:
    sp = SessionProcess(uuid4())
    for i in range(sp.MAX_PENDING_PROMPTS):
        _in_flight(sp, f"held{i}")
        assert sp._hold_refused_prompt(_not_now(f"held{i}")) is True

    _in_flight(sp, "overflow")
    assert sp._hold_refused_prompt(_not_now("overflow")) is False
    assert sp.pending_prompt_count == sp.MAX_PENDING_PROMPTS


@pytest.mark.anyio
async def test_held_prompt_is_sent_once_the_running_turn_finishes() -> None:
    sp = SessionProcess(uuid4())
    sent: list[str] = []

    async def fake_send(message: str) -> None:
        sent.append(message)
        sp._in_flight_prompt_ids.add(json.loads(message)["id"])

    sp.send_message = fake_send  # type: ignore[method-assign]

    _in_flight(sp, "running")  # the turn currently running
    _refuse(sp, "first")  # a prompt it could not take
    # The running turn still owns the session: nothing goes out yet.
    await sp.drain_pending_prompt()
    assert sent == []
    assert sp.pending_prompt_count == 1

    sp._in_flight_prompt_ids.discard("running")
    await sp.drain_pending_prompt()
    assert sent == [_raw("first")]
    assert sp.pending_prompt_count == 0
    assert "first" in sp._in_flight_prompt_ids

    # Draining again while the held prompt is itself running sends nothing more.
    await sp.drain_pending_prompt()
    assert sent == [_raw("first")]


@pytest.mark.anyio
async def test_held_prompts_drain_one_per_turn_in_order() -> None:
    sp = SessionProcess(uuid4())
    sent: list[str] = []

    async def fake_send(message: str) -> None:
        sent.append(message)

    sp.send_message = fake_send  # type: ignore[method-assign]

    _refuse(sp, "a", "b")
    # Refusals are held in the order the user sent them: first in, first run.
    assert [pid for pid, _ in sp._pending_prompts] == ["a", "b"]

    await sp.drain_pending_prompt()
    assert sent == [_raw("a")]
    await sp.drain_pending_prompt()
    assert sent == [_raw("a"), _raw("b")]


@pytest.mark.anyio
async def test_a_worker_turn_end_drains_a_prompt_held_during_an_autonomous_turn() -> None:
    """An autonomous follow-up turn has no prompt id: its TurnEnd is the only
    idle edge, and a prompt held while it ran must still go out."""
    from kimo_cli.wire.jsonrpc import JSONRPCEventMessage
    from kimo_cli.wire.types import TurnEnd

    sp = SessionProcess(uuid4())
    sent: list[str] = []

    async def fake_send(message: str) -> None:
        sent.append(message)

    sp.send_message = fake_send  # type: ignore[method-assign]
    sp._status = sp._status.model_copy(update={"state": "busy"})
    sp._worker_turn_active = True

    _refuse(sp, "held")
    await sp._handle_out_message(JSONRPCEventMessage(method="event", params=TurnEnd()))

    assert sent == [_raw("held")]
    assert sp.pending_prompt_count == 0


@pytest.mark.anyio
async def test_unanswered_prompts_are_recovered_when_the_worker_dies() -> None:
    """A worker exit takes its turn with it; the prompts it never answered are
    kept and run after the replacement is up."""
    sp = SessionProcess(uuid4())
    _in_flight(sp, "p1", "p2")
    _refuse(sp, "held")  # already waiting for the turn to end

    sp._recover_unanswered_prompts()

    assert [pid for pid, _ in sp._pending_prompts] == ["p1", "p2", "held"]
    assert sp._in_flight_prompt_raw == {}


@pytest.mark.anyio
async def test_recovery_respects_the_queue_bound() -> None:
    sp = SessionProcess(uuid4())
    _in_flight(sp, *(f"p{i}" for i in range(sp.MAX_PENDING_PROMPTS + 2)))

    sp._recover_unanswered_prompts()

    assert sp.pending_prompt_count == sp.MAX_PENDING_PROMPTS


@pytest.mark.anyio
async def test_a_failed_send_keeps_the_prompt_queued() -> None:
    """A write failure must not swallow the user's message."""
    sp = SessionProcess(uuid4())

    async def boom(message: str) -> None:
        raise OSError("worker stdin closed")

    sp.send_message = boom  # type: ignore[method-assign]
    _refuse(sp, "p1")

    await sp.drain_pending_prompt()

    assert [pid for pid, _ in sp._pending_prompts] == ["p1"]


@pytest.mark.anyio
async def test_enqueue_prompt_is_bounded() -> None:
    sp = SessionProcess(uuid4())
    for i in range(sp.MAX_PENDING_PROMPTS):
        assert sp.enqueue_prompt(f"p{i}", _raw(f"p{i}")) is True
    assert sp.enqueue_prompt("overflow", _raw("overflow")) is False
    assert sp.pending_prompt_count == sp.MAX_PENDING_PROMPTS
