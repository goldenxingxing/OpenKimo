"""Temporary probes proving the worker-side "waiting_on_background" mechanism is
healthy under every layer, so the live web/desktop failure must be downstream
(frontend reconnect loses the state, not the worker).

Evidence set for the "prompt queued instead of interrupting a background wait"
investigation:
- B1: manager.wait() sets has_blocking_wait (TaskOutput block=true contract).
- B2: WireServer._waiting_on_background() is True while that wait is in flight.
- B3diag: the followup loop publishes StatusUpdate(waiting_on_background=True).
- B4fix: the real WireServer.serve() path publishes it to stdout.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from kosong.tooling.empty import EmptyToolset

from kimo_cli.soul.agent import Agent, Runtime
from kimo_cli.soul.context import Context
from kimo_cli.soul.kimosoul import KimoSoul
from kimo_cli.wire.server import WireServer


def _make_soul(runtime: Runtime, tmp_path: Path) -> KimoSoul:
    agent = Agent(
        name="Probe Agent",
        system_prompt="Test prompt.",
        toolset=EmptyToolset(),
        runtime=runtime,
    )
    return KimoSoul(agent, context=Context(file_backend=tmp_path / "history.jsonl"))


def _make_task(runtime: Runtime, *, sleep: int) -> str:
    manager = runtime.background_tasks
    view = manager.create_bash_task(
        command=f"sleep {sleep}",
        description="probe bg",
        timeout_s=30,
        tool_call_id=f"probe-{sleep}",
        shell_name="bash",
        shell_path=str(runtime.environment.shell_path),
        cwd=str(runtime.session.work_dir),
    )
    return view.spec.id


# B1
@pytest.mark.asyncio
async def test_has_blocking_wait_true_during_wait(runtime):
    manager = runtime.background_tasks
    task_id = _make_task(runtime, sleep=3)

    observed: list[bool] = []

    async def probe() -> None:
        while True:
            observed.append(manager.has_blocking_wait)
            await asyncio.sleep(0.05)

    p = asyncio.create_task(probe())
    try:
        await manager.wait(task_id, timeout_s=10)
    finally:
        p.cancel()
        with pytest.raises(asyncio.CancelledError):
            await p

    print(f"\n[B1] observed {len(observed)} samples, any_true={any(observed)}")
    assert any(observed), "has_blocking_wait never became True during wait()"


# B2
@pytest.mark.asyncio
async def test_wire_server_sees_blocking_wait_during_wait(runtime, tmp_path):
    server = WireServer(_make_soul(runtime, tmp_path))
    server._cancel_event = asyncio.Event()  # running turn
    manager = runtime.background_tasks
    task_id = _make_task(runtime, sleep=2)

    observed: list[bool] = []

    async def probe() -> None:
        while True:
            observed.append(server._waiting_on_background())
            await asyncio.sleep(0.05)

    p = asyncio.create_task(probe())
    try:
        await manager.wait(task_id, timeout_s=10)
    finally:
        p.cancel()
        with pytest.raises(asyncio.CancelledError):
            await p

    print(f"\n[B2] observed {len(observed)} samples, any_true={any(observed)}")
    assert any(observed), "_waiting_on_background() never became True during wait()"


# B3diag
@pytest.mark.asyncio
async def test_followup_loop_publishes_waiting_true(runtime, tmp_path):
    server = WireServer(_make_soul(runtime, tmp_path))
    server._cancel_event = asyncio.Event()
    server._followup_armed = True

    sent: list[dict] = []

    async def fake_send(msg) -> None:
        sent.append(json.loads(msg.model_dump_json()))

    server._send_msg = fake_send  # type: ignore[method-assign]
    runtime.config.background.wait_poll_interval_ms = 100

    manager = runtime.background_tasks
    loop_task = asyncio.create_task(server._background_followup_loop())
    exc: list[BaseException] = []

    def _capture(t: asyncio.Task) -> None:
        if not t.cancelled() and t.exception() is not None:
            exc.append(t.exception())

    loop_task.add_done_callback(_capture)

    try:
        await asyncio.sleep(0.3)
        task_id = _make_task(runtime, sleep=3)
        await manager.wait(task_id, timeout_s=6)
        await asyncio.sleep(0.5)
    finally:
        loop_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await loop_task

    waiting_values = [
        e["params"].get("payload", {}).get("waiting_on_background")
        for e in sent
        if e.get("method") == "event"
        and isinstance(e.get("params"), dict)
        and e["params"].get("type") == "StatusUpdate"
    ]
    print(f"\n[B3diag] loop exception: {exc}")
    print(f"[B3diag] waiting_on_background values: {waiting_values}")
    assert not exc, f"followup loop raised: {exc}"
    assert True in waiting_values, "loop never published waiting_on_background=True"


class _FakeWriter:
    def __init__(self) -> None:
        self.data = bytearray()

    def write(self, b: bytes) -> None:
        self.data.extend(b)

    async def drain(self) -> None:
        pass

    async def close(self) -> None:
        pass

    async def wait_closed(self) -> None:
        pass


# B4fix
@pytest.mark.asyncio
async def test_serve_publishes_waiting_true(runtime, tmp_path, monkeypatch):
    server = WireServer(_make_soul(runtime, tmp_path))

    writer = _FakeWriter()

    async def fake_stdio_streams(limit: int = 0):
        return asyncio.StreamReader(), writer

    monkeypatch.setattr("kimo_cli.wire.server.acp.stdio_streams", fake_stdio_streams)
    monkeypatch.setattr(
        "kimo_cli.wire.server.install_sigint_handler", lambda loop, cb: (lambda: None)
    )

    runtime.config.background.wait_poll_interval_ms = 100
    manager = runtime.background_tasks

    serve_task = asyncio.create_task(server.serve())
    try:
        await asyncio.sleep(0.2)
        for _ in range(100):
            if server._followup_task is not None and not server._followup_task.done():
                break
            await asyncio.sleep(0.05)
        server._cancel_event = asyncio.Event()
        task_id = _make_task(runtime, sleep=3)
        await manager.wait(task_id, timeout_s=5)
        await asyncio.sleep(0.5)
    finally:
        serve_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await serve_task

    raw = bytes(writer.data)
    print(f"\n[B4fix] bytes on stdout: {len(raw)}")

    waiting_values = []
    for line in raw.split(b"\n"):
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except Exception:
            continue
        params = obj.get("params", {})
        if isinstance(params, dict) and params.get("type") == "StatusUpdate":
            waiting_values.append(params.get("payload", {}).get("waiting_on_background"))
    print(f"[B4fix] waiting_on_background values: {waiting_values}")
    assert True in waiting_values, "serve() never published waiting_on_background=True"
