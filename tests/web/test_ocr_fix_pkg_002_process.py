"""Regression tests for OCR fix package pkg_002 — SessionProcess lock ordering/idle edges."""

from __future__ import annotations

import asyncio
from uuid import uuid4

import pytest

from kimo_cli.web.models import SessionState
from kimo_cli.web.runner.process import SessionProcess


def _record_statuses(sp: SessionProcess) -> list[SessionState]:
    seen: list[SessionState] = []
    original = sp._emit_status

    async def record(
        state: SessionState,
        *,
        reason: str | None = None,
        detail: str | None = None,
    ) -> None:
        seen.append(state)
        await original(state, reason=reason, detail=detail)

    sp._emit_status = record  # type: ignore[method-assign]
    return seen


@pytest.mark.asyncio
async def test_drain_pending_prompt_hides_entry_while_sending() -> None:
    """C2110: the entry leaves the hold queue before send_message is awaited."""
    sp = SessionProcess(uuid4())
    sp._pending_prompts = [("p1", "raw1"), ("p2", "raw2")]
    observed: list[list[tuple[str, str]]] = []

    async def fake_send(raw: str) -> None:
        observed.append(list(sp._pending_prompts))
        raise RuntimeError("write failed")

    sp.send_message = fake_send  # type: ignore[method-assign]
    await sp.drain_pending_prompt()

    assert observed == [[("p2", "raw2")]]
    assert sp._pending_prompts == [("p1", "raw1"), ("p2", "raw2")]


@pytest.mark.asyncio
async def test_drain_pending_prompt_does_not_duplicate_recovered_entry() -> None:
    """C2110: a prompt recovered back onto the queue is not re-added twice."""
    sp = SessionProcess(uuid4())
    sp._pending_prompts = [("p1", "raw1")]

    async def fake_send(raw: str) -> None:
        sp._pending_prompts.append(("p1", raw))
        raise RuntimeError("write failed")

    sp.send_message = fake_send  # type: ignore[method-assign]
    await sp.drain_pending_prompt()

    assert sp._pending_prompts == [("p1", "raw1")]


@pytest.mark.asyncio
async def test_idle_not_emitted_while_held_prompt_is_about_to_run() -> None:
    """C2107: draining the hold queue must not be preceded by an idle broadcast."""
    sp = SessionProcess(uuid4())
    seen = _record_statuses(sp)
    sp._in_flight_prompt_ids.add("p1")
    sp._build_status("busy", "prompt", None)
    # The response handlers drop the completed id before finishing the turn.
    sp._in_flight_prompt_ids.discard("p1")
    sp._pending_prompts = [("p2", "raw2")]
    sent: list[str] = []

    async def fake_send(raw: str) -> None:
        sent.append(raw)

    sp.send_message = fake_send  # type: ignore[method-assign]
    await sp._go_idle_or_drain(reason="prompt_complete")

    assert sent == ["raw2"]
    assert "idle" not in seen


@pytest.mark.asyncio
async def test_turn_end_does_not_drain_while_prompt_in_flight() -> None:
    """C2108: TurnEnd with a prompt still in flight must not emit idle or drain."""
    sp = SessionProcess(uuid4())
    seen = _record_statuses(sp)
    sp._in_flight_prompt_ids.add("p1")
    sp._build_status("busy", "prompt", None)
    sp._pending_prompts = [("p2", "raw2")]
    sent: list[str] = []

    async def fake_send(raw: str) -> None:
        sent.append(raw)

    sp.send_message = fake_send  # type: ignore[method-assign]
    sp._worker_turn_active = True
    from kimo_cli.web.runner.process import JSONRPCEventMessage, TurnEnd

    await sp._track_worker_turn(
        JSONRPCEventMessage.model_construct(id="1", params=TurnEnd(turn_id="t1"))
    )

    assert sp._worker_turn_active is False
    assert seen == []
    assert sent == []


@pytest.mark.asyncio
async def test_start_waits_for_the_prompt_lock() -> None:
    """C1283: registration critical section excludes the start-time reset."""
    sp = SessionProcess(uuid4())
    entered = asyncio.Event()
    release = asyncio.Event()
    started = asyncio.Event()

    async def holding() -> None:
        async with sp._prompt_critical():
            entered.set()
            await release.wait()

    async def fake_start_locked(**_kwargs) -> None:
        started.set()

    sp._start_locked = fake_start_locked  # type: ignore[method-assign]
    holder = asyncio.create_task(holding())
    await entered.wait()
    starter = asyncio.create_task(sp.start())
    await asyncio.sleep(0.05)
    assert not started.is_set()
    release.set()
    await asyncio.wait_for(asyncio.gather(holder, starter), timeout=5)
    assert started.is_set()


@pytest.mark.asyncio
async def test_stop_keeps_prompts_registered_during_the_stop() -> None:
    """C1284: a prompt registered while the worker is terminating survives the reset."""
    sp = SessionProcess(uuid4())
    sp._in_flight_prompt_ids.add("old")
    release_wait = asyncio.Event()
    waiting = asyncio.Event()

    class _FakeProcess:
        returncode = None

        def terminate(self) -> None:
            self.returncode = 0

        async def wait(self) -> int:
            waiting.set()
            await release_wait.wait()
            return 0

    sp._process = _FakeProcess()  # type: ignore[assignment]
    stopper = asyncio.create_task(sp.stop_worker(reason="stop", emit_status=False))
    await waiting.wait()
    sp._in_flight_prompt_ids.add("new")
    release_wait.set()
    await asyncio.wait_for(stopper, timeout=5)

    assert sp._in_flight_prompt_ids == {"new"}
