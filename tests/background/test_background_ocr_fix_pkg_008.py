"""Regression tests for OCR fix package pkg_008 (background agent runner)."""

from __future__ import annotations

import asyncio
import contextlib
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from kimo_cli.background import TaskSpec
from kimo_cli.background.agent_runner import BackgroundAgentRunner, _cancel_and_wait

pytestmark = pytest.mark.asyncio


def _make_runner(
    runtime,
    task_id: str,
    *,
    interval_ms: int = 20,
    warn_s: float = 0.05,
    kill_s: float = 0.25,
) -> tuple[BackgroundAgentRunner, object, object]:
    manager = runtime.background_tasks
    manager._runtime = runtime
    manager._config.worker_heartbeat_interval_ms = interval_ms
    manager._config.agent_stall_warn_s = warn_s
    manager._config.agent_stall_kill_s = kill_s
    store = manager.store
    store.create_task(
        TaskSpec(
            id=task_id,
            kind="agent",
            session_id=runtime.session.id,
            description="pkg008 test",
            tool_call_id="tool-008",
            owner_role="root",
        )
    )
    out_path = store._root / f"{task_id}_out.txt"
    wire_path = store._root / f"{task_id}_wire.jsonl"
    runtime.subagent_store = MagicMock()
    runtime.subagent_store.output_path.return_value = out_path
    runtime.subagent_store.wire_path.return_value = wire_path
    runner = BackgroundAgentRunner(
        runtime=runtime,
        manager=manager,
        task_id=task_id,
        agent_id="a_pkg008",
        subagent_type="mocker",
        prompt="test",
        model_override=None,
        timeout_s=None,
    )
    return runner, out_path, wire_path


# C0786: a watchdog that completes in the same tick as a successful core run
# must not turn the success into a failure.
async def test_watchdog_and_core_completing_together_keeps_success(runtime) -> None:
    runner, _out, _wire = _make_runner(runtime, "agent-pkg008-ok")
    manager = runtime.background_tasks
    store = manager.store

    async def _ok_core(_output) -> None:
        manager._mark_task_running("agent-pkg008-ok")
        manager._mark_task_completed("agent-pkg008-ok")

    async def _watchdog_returned(_output_path, _wire_path) -> None:
        return

    runner._run_core = _ok_core  # type: ignore[method-assign]
    runner._stall_watchdog_loop = _watchdog_returned  # type: ignore[method-assign]

    await asyncio.wait_for(runner.run(), timeout=2)

    assert store.read_runtime("agent-pkg008-ok").status == "completed"


# C0788: our own cancellation must not be swallowed by cleanup waits.
async def test_cancel_and_wait_re_raises_caller_cancellation() -> None:
    other = asyncio.create_task(asyncio.sleep(0))

    async def _runner() -> str:
        # absorbed once, like the old suppress() did
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.sleep(10)
        await _cancel_and_wait(other)
        return "finished"

    task = asyncio.create_task(_runner())
    await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=2)
    assert other.done()


# C0080: stop new approval callbacks before tearing down, and drain update tasks.
async def test_cleanup_unsubscribes_first_and_drains_approval_tasks(
    runtime, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner, _out, _wire = _make_runner(runtime, "agent-pkg008-appr")
    manager = runtime.background_tasks
    order: list[str] = []
    approval_runtime = runtime.approval_runtime
    assert approval_runtime is not None

    monkeypatch.setattr(
        approval_runtime, "unsubscribe", lambda _sub: order.append("unsubscribe"), raising=False
    )
    monkeypatch.setattr(
        approval_runtime,
        "cancel_by_source",
        lambda *_a: order.append("cancel_by_source") or [],
        raising=False,
    )

    async def _core(_output) -> None:
        manager._mark_task_running("agent-pkg008-appr")
        event = SimpleNamespace(
            request=SimpleNamespace(
                source=SimpleNamespace(kind="background_agent", id="agent-pkg008-appr"),
                description="needs approval",
            ),
            kind="request_created",
        )
        runner._on_approval_runtime_event(event)  # type: ignore[arg-type]
        await asyncio.sleep(0.05)  # update task is still in flight at cleanup
        manager._mark_task_completed("agent-pkg008-appr")

    async def _watchdog_returned(_output_path, _wire_path) -> None:
        return

    runner._run_core = _core  # type: ignore[method-assign]
    runner._stall_watchdog_loop = _watchdog_returned  # type: ignore[method-assign]

    await asyncio.wait_for(runner.run(), timeout=3)

    assert runner._approval_update_tasks == set()
    assert order[:2] == ["unsubscribe", "cancel_by_source"]


# C0789: the stall/kill decision re-reads the status under the runtime lock.
async def test_watchdog_does_not_kill_when_status_flips_to_awaiting_approval(
    runtime, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner, out_path, wire_path = _make_runner(
        runtime, "agent-pkg008-race", warn_s=0.001, kill_s=0.001
    )
    manager = runtime.background_tasks
    store = manager.store
    # The task is already waiting for a human, but the unlocked status peek
    # (the odd-numbered read) still reports "running"; only the re-read under the
    # runtime lock sees the real status.
    manager._mark_task_awaiting_approval("agent-pkg008-race", "needs approval")
    real_read = store.read_runtime
    reads = 0

    def _racing_read(task_id: str):
        nonlocal reads
        reads += 1
        rt = real_read(task_id)
        if reads % 2 == 1:
            return rt.model_copy(update={"status": "running"})
        return rt

    monkeypatch.setattr(store, "read_runtime", _racing_read)

    task = asyncio.create_task(runner._stall_watchdog_loop(out_path, wire_path))  # type: ignore[arg-type]
    await asyncio.sleep(0.2)
    assert not task.done(), "watchdog must not kill a task awaiting approval"
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


# C1991: an external reset_watchdog moves the watchdog's baseline forward.
async def test_watchdog_honours_external_reset(runtime) -> None:
    runner, out_path, wire_path = _make_runner(
        runtime, "agent-pkg008-reset", warn_s=0.05, kill_s=0.25
    )
    manager = runtime.background_tasks
    manager._mark_task_running("agent-pkg008-reset")

    task = asyncio.create_task(runner._stall_watchdog_loop(out_path, wire_path))  # type: ignore[arg-type]
    await asyncio.sleep(0.15)
    assert manager.reset_watchdog("agent-pkg008-reset") is True
    # 0.35s since start (> kill_s) but only 0.2s since the reset (< kill_s).
    await asyncio.sleep(0.2)
    assert not task.done(), "external reset_watchdog must reset the stall clock"
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
