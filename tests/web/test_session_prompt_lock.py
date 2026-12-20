"""Two attached sockets cannot interleave their prompts into one session.

The API layer no longer refuses a prompt because a turn is running: the worker
decides that against live state, and a refusal (PROMPT_NOT_NOW) is held by the
runner. What is left here is serialization of the worker handoff, forwarding,
and the idle-flush rule for a stranded queue.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest

from kimo_cli.web.api import sessions as sessions_api
from kimo_cli.wire.jsonrpc import JSONRPCPromptMessage


class _Process:
    def __init__(self) -> None:
        self.session_id = uuid4()
        self.status = SimpleNamespace(state="idle")
        self.in_flight: set[str] = set()
        self.sent: list[str] = []
        self.pending: list[tuple[str, str]] = []
        self.first_send_started = asyncio.Event()
        self.release_first_send = asyncio.Event()

    @property
    def is_busy(self) -> bool:
        return bool(self.in_flight)

    @property
    def pending_prompt_count(self) -> int:
        return len(self.pending)

    def enqueue_prompt(self, prompt_id: str, raw: str) -> bool:
        self.pending.append((prompt_id, raw))
        return True

    def clear_in_flight(self) -> None:
        self.in_flight.clear()

    async def drain_pending_prompt(self) -> None:
        if self.is_busy or not self.pending:
            return
        prompt_id, raw = self.pending[0]
        await self.send_message(raw)
        self.pending.pop(0)

    async def send_message(self, message: str) -> None:
        self.sent.append(message)
        self.in_flight.add(json.loads(message)["id"])
        if len(self.sent) == 1:
            self.first_send_started.set()
            await self.release_first_send.wait()


def _prompt(prompt_id: str) -> tuple[JSONRPCPromptMessage, str]:
    message = json.dumps(
        {
            "jsonrpc": "2.0",
            "method": "prompt",
            "id": prompt_id,
            "params": {"user_input": prompt_id},
        }
    )
    return JSONRPCPromptMessage.model_validate_json(message), message


@pytest.mark.anyio
async def test_two_sockets_are_serialized_and_both_prompts_go_out() -> None:
    """The second connection waits for the first handoff — and is then sent.

    Whether it can interrupt the running turn is the worker's call: it answers
    PROMPT_NOT_NOW and the runner holds the prompt for after the turn.
    """
    process = _Process()
    first_message, first_raw = _prompt("first")
    second_message, second_raw = _prompt("second")

    first = asyncio.create_task(
        sessions_api._send_session_prompt(process, first_message, first_raw)
    )
    await process.first_send_started.wait()
    second = asyncio.create_task(
        sessions_api._send_session_prompt(process, second_message, second_raw)
    )
    await asyncio.sleep(0)
    assert not second.done(), "the second connection crossed the first send handoff"

    process.release_first_send.set()
    await first
    await second

    assert process.sent == [first_raw, second_raw]


@pytest.mark.anyio
async def test_a_busy_session_forwards_instead_of_refusing() -> None:
    """No admission check here any more: the worker decides, the runner holds."""
    process = _Process()
    process.status = SimpleNamespace(state="busy")
    process.in_flight.add("current")
    process.waiting_on_background = False
    process.release_first_send.set()
    message, raw = _prompt("p1")

    await sessions_api._send_session_prompt(process, message, raw)

    assert process.sent == [raw]


@pytest.mark.anyio
async def test_a_stranded_queue_is_flushed_before_the_new_prompt() -> None:
    """A queue nobody drains must not swallow every later message.

    A stopped worker or a crash-loop skip can leave prompts held with the
    session idle. The next prompt flushes them first — in order — instead of
    queueing behind them forever.
    """
    process = _Process()
    process.release_first_send.set()
    older_raw = json.dumps({"id": "older"})
    process.pending.append(("older", older_raw))
    message, raw = _prompt("newer")

    await sessions_api._send_session_prompt(process, message, raw)

    assert process.sent == [older_raw, raw]
    assert process.pending == []


@pytest.mark.anyio
async def test_a_prompt_is_forwarded_even_while_older_prompts_are_held() -> None:
    """A non-empty hold queue must not swallow every later prompt.

    Only the worker knows whether the running turn is parked on a background
    task and can be replaced. Queueing here without handing the prompt over
    made one held message disable that interrupt for good: every later prompt
    went into the hold queue, so a turn parked in TaskOutput(block=true) could
    never be replaced. The worker's refusal keeps order: a prompt it cannot
    start is held by the runner, behind the ones already waiting.
    """
    process = _Process()
    process.status = SimpleNamespace(state="busy")
    process.in_flight.add("running")
    process.pending.append(("older", '{"id": "older"}'))
    process.release_first_send.set()
    message, raw = _prompt("newer")

    await sessions_api._send_session_prompt(process, message, raw)

    assert process.sent == [raw]
    assert [prompt_id for prompt_id, _ in process.pending] == ["older"]
