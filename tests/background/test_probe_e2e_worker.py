"""Temporary E2E probe: real agent turn (TaskOutput block=true) publishes waiting=True.

Runs the REAL WireServer._handle_prompt path: run_soul() drives a real agent
turn whose LLM script invokes the built-in TaskOutput tool with block=true.
While that wait is in flight, has_blocking_wait is True and _cancel_event is
non-None (set by _handle_prompt), so the followup loop must publish
StatusUpdate(waiting_on_background=True). This mirrors the live worker.

If this passes, the worker-side mechanism is fully healthy under a real turn
and the live "frontend never True" must be a frontend/replay (reconnect) issue
or a worker-environment difference — NOT the wait/followup mechanism.
"""

import asyncio
import json
from collections.abc import Sequence
from typing import Self

import pytest
from kosong.chat_provider import StreamedMessagePart, ThinkingEffort, TokenUsage
from kosong.message import Message, TextPart, ToolCall
from kosong.tooling import Tool

import kimo_cli.soul.kimosoul as kimosoul_module
from kimo_cli.llm import LLM
from kimo_cli.soul.agent import Agent, Runtime
from kimo_cli.soul.context import Context
from kimo_cli.soul.kimosoul import KimoSoul
from kimo_cli.soul.toolset import KimoToolset
from kimo_cli.tools.background import TaskList, TaskOutput
from kimo_cli.wire.jsonrpc import JSONRPCPromptMessage
from kimo_cli.wire.server import WireServer


class _SeqStream:
    def __init__(self, parts: list[StreamedMessagePart]) -> None:
        self._parts = parts
        self._i = 0

    def __aiter__(self) -> Self:
        return self

    async def __anext__(self) -> StreamedMessagePart:
        if self._i >= len(self._parts):
            raise StopAsyncIteration
        p = self._parts[self._i]
        self._i += 1
        return p

    @property
    def id(self) -> str | None:
        return "seq"

    @property
    def usage(self) -> TokenUsage | None:
        return None

    @property
    def trace_id(self) -> str | None:
        return None


class _SeqProvider:
    name = "seq"

    def __init__(self, script: list[StreamedMessagePart]) -> None:
        self._script = script
        self._n = 0

    @property
    def model_name(self) -> str:
        return "seq"

    @property
    def thinking_effort(self) -> ThinkingEffort | None:
        return None

    async def generate(
        self, system_prompt: str, tools: Sequence[Tool], history: Sequence[Message]
    ) -> _SeqStream:
        idx = min(self._n, len(self._script) - 1)
        self._n += 1
        return _SeqStream([self._script[idx]])

    def with_thinking(self, effort: ThinkingEffort) -> Self:
        return self


def _runtime_with_llm(runtime: Runtime, llm: LLM) -> Runtime:
    return Runtime(
        config=runtime.config,
        llm=llm,
        session=runtime.session,
        builtin_args=runtime.builtin_args,
        denwa_renji=runtime.denwa_renji,
        approval=runtime.approval,
        labor_market=runtime.labor_market,
        environment=runtime.environment,
        notifications=runtime.notifications,
        background_tasks=runtime.background_tasks,
        skills=runtime.skills,
        oauth=runtime.oauth,
        additional_dirs=runtime.additional_dirs,
        skills_dirs=runtime.skills_dirs,
        role=runtime.role,
        user_memory_dir=runtime.user_memory_dir,
    )


@pytest.mark.asyncio
async def test_real_turn_taskoutput_block_publishes_waiting(runtime, tmp_path, monkeypatch):
    manager = runtime.background_tasks
    view = manager.create_bash_task(
        command="sleep 2",
        description="e2e bg",
        timeout_s=30,
        tool_call_id="e2e-1",
        shell_name="bash",
        shell_path=str(runtime.environment.shell_path),
        cwd=str(runtime.session.work_dir),
    )
    task_id = view.spec.id

    tc = ToolCall(
        id="tc-1",
        function=ToolCall.FunctionBody(
            name="TaskOutput",
            arguments=json.dumps({"block": True, "task_id": task_id, "timeout": 30}),
        ),
    )
    provider = _SeqProvider([tc, TextPart(text="done")])
    llm = LLM(chat_provider=provider, max_context_size=100_000, capabilities=set())
    runtime2 = _runtime_with_llm(runtime, llm)

    toolset = KimoToolset(runtime2)
    toolset.add(TaskList(runtime2))
    toolset.add(TaskOutput(runtime2))

    agent = Agent(name="E2E Agent", system_prompt="Test prompt.", toolset=toolset, runtime=runtime2)
    soul = KimoSoul(agent, context=Context(file_backend=tmp_path / "history.jsonl"))
    server = WireServer(soul)

    sent: list[dict] = []

    async def fake_send(msg) -> None:
        sent.append(json.loads(msg.model_dump_json()))

    server._send_msg = fake_send  # type: ignore[method-assign]
    monkeypatch.setattr(kimosoul_module, "wire_send", lambda _m: None)
    monkeypatch.setattr(server, "_track_session_started", lambda c: None)
    runtime2.config.background.wait_poll_interval_ms = 100

    loop_task = asyncio.create_task(server._background_followup_loop())
    prompt = JSONRPCPromptMessage(
        id="p1", params=JSONRPCPromptMessage.Params(user_input=[TextPart(text="go")])
    )
    turn = asyncio.create_task(server._handle_prompt(prompt))

    found = False
    try:
        while not turn.done():
            for m in sent:
                params = m.get("params")
                if (
                    isinstance(params, dict)
                    and params.get("type") == "StatusUpdate"
                    and params.get("payload", {}).get("waiting_on_background") is True
                ):
                    found = True
                    break
            if found:
                break
            await asyncio.sleep(0.05)
        await asyncio.wait_for(turn, timeout=20)
    finally:
        loop_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await loop_task

    print(f"\n[E2E] found waiting_on_background=True: {found}")
    print(f"[E2E] _last_waiting_sent: {server._last_waiting_sent}")
    print(f"[E2E] status updates sent: {len(sent)}")
    assert found, "real turn with TaskOutput(block=true) never published waiting=True"
