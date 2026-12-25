"""Regression tests for G02 background agent runner fixes (V025, V026, V028)."""

from __future__ import annotations

import asyncio
import contextlib
import time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from kimo_cli.background import TaskSpec
from kimo_cli.background.agent_runner import BackgroundAgentRunner


def _make_runner(runtime, task_id: str, tmp_path: Path) -> BackgroundAgentRunner:
    manager = runtime.background_tasks
    manager._runtime = runtime
    store = manager.store
    store.create_task(
        TaskSpec(
            id=task_id,
            kind="agent",
            session_id=runtime.session.id,
            description="g02 test task",
            tool_call_id=f"tool-{task_id}",
            owner_role="root",
        )
    )
    out_path = tmp_path / f"{task_id}.out"
    wire_path = tmp_path / f"{task_id}.wire"
    runtime.subagent_store = MagicMock()
    runtime.subagent_store.output_path.return_value = out_path
    runtime.subagent_store.wire_path.return_value = wire_path
    runtime.subagent_store.require_instance.return_value = MagicMock(
        launch_spec=SimpleNamespace(model_override=None, effective_model=None)
    )
    runtime.subagent_store.begin_run.return_value = SimpleNamespace(run_generation=1)
    return BackgroundAgentRunner(
        runtime=runtime,
        manager=manager,
        task_id=task_id,
        agent_id="a_g02test",
        subagent_type="mocker",
        prompt="hello",
        model_override=None,
        timeout_s=None,
    )


@pytest.mark.parametrize("empty_response", ["", "   \n\t  "])
async def test_v025_blank_final_response_marks_failed(
    runtime, tmp_path, monkeypatch, empty_response
):
    """Empty or whitespace-only model output must fail, not complete with ''."""
    runner = _make_runner(runtime, "agent-g02-v025a", tmp_path)
    soul = MagicMock()
    soul.hook_engine = MagicMock()
    soul.hook_engine.trigger = AsyncMock()
    soul.runtime = MagicMock()

    monkeypatch.setattr(
        "kimo_cli.background.agent_runner.prepare_soul",
        AsyncMock(return_value=(soul, "prompt")),
    )
    monkeypatch.setattr(
        "kimo_cli.background.agent_runner.run_with_summary_continuation",
        AsyncMock(return_value=(empty_response, None)),
    )
    summary_mock = MagicMock()
    monkeypatch.setattr(
        "kimo_cli.background.agent_runner.SubagentOutputWriter.summary", summary_mock
    )
    completed_mock = MagicMock()
    monkeypatch.setattr(runner._manager, "_mark_task_completed", completed_mock)

    await runner._run_core(MagicMock())

    rt = runner._manager.store.read_runtime(runner._task_id)
    assert rt.status == "failed"
    assert completed_mock.call_count == 0
    summary_mock.assert_not_called()


async def test_v025_nonempty_final_response_completes(runtime, tmp_path, monkeypatch):
    """Non-empty model output still completes normally."""
    runner = _make_runner(runtime, "agent-g02-v025b", tmp_path)
    soul = MagicMock()
    soul.hook_engine = MagicMock()
    soul.hook_engine.trigger = AsyncMock()
    soul.hook_engine.fire_and_forget_trigger = MagicMock()
    soul.runtime = MagicMock()

    monkeypatch.setattr(
        "kimo_cli.background.agent_runner.prepare_soul",
        AsyncMock(return_value=(soul, "prompt")),
    )
    monkeypatch.setattr(
        "kimo_cli.background.agent_runner.run_with_summary_continuation",
        AsyncMock(return_value=("done summary", None)),
    )
    runner._seal_wiki_evidence = MagicMock()  # type: ignore[method-assign]

    output = MagicMock()
    await runner._run_core(output)

    rt = runner._manager.store.read_runtime(runner._task_id)
    assert rt.status == "completed"
    output.summary.assert_called_once_with("done summary")


async def test_v026_outer_cancellation_cancels_core_task(runtime, tmp_path):
    """Cancelling runner.run() (kill path) must cancel and reap core_task too."""
    runner = _make_runner(runtime, "agent-g02-v026", tmp_path)
    core_cancelled = asyncio.Event()
    core_started = asyncio.Event()

    async def _core(*args, **kwargs):
        core_started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            core_cancelled.set()
            raise

    runner._run_core = _core  # type: ignore[method-assign]
    run_task = asyncio.create_task(runner.run())
    await asyncio.wait_for(core_started.wait(), timeout=2)

    run_task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await run_task

    assert core_cancelled.is_set()


async def test_v028_watchdog_rmw_preserves_interleaved_approval_write(
    runtime, tmp_path, monkeypatch
):
    """Approval status/reason written before the watchdog's lock is not clobbered."""
    runner = _make_runner(runtime, "agent-g02-v028", tmp_path)
    manager = runner._manager
    store = manager.store
    manager._config.worker_heartbeat_interval_ms = 40
    manager._config.agent_stall_warn_s = 0.05
    manager._config.agent_stall_kill_s = 30

    task_id = runner._task_id
    now = time.time()
    initial = store.read_runtime(task_id)
    initial.status = "running"
    initial.started_at = now - 100
    initial.last_progress_at = now - 100
    store.write_runtime(task_id, initial)

    out_path = tmp_path / f"{task_id}.out"
    wire_path = tmp_path / f"{task_id}.wire"
    out_path.write_text("unchanged\n", encoding="utf-8")

    orig_lock = store._runtime_lock
    injected = False
    write_kwargs: list[dict] = []
    orig_write = store.write_runtime

    @contextmanager
    def hooked_lock(lock_task_id: str):
        nonlocal injected
        if not injected:
            injected = True
            # Simulate the approval writer landing after the watchdog's unlocked
            # read but just before the watchdog acquires the runtime lock.
            manager._mark_task_awaiting_approval(task_id, "approval reason")
        with orig_lock(lock_task_id):
            yield

    def spy_write(tid, runtime_obj, **kwargs):
        if "fsync" in kwargs:  # watchdog writes; approval writer uses fsync default
            write_kwargs.append(dict(kwargs))
        return orig_write(tid, runtime_obj, **kwargs)

    monkeypatch.setattr(store, "_runtime_lock", hooked_lock)
    monkeypatch.setattr(store, "write_runtime", spy_write)

    watchdog = asyncio.create_task(runner._stall_watchdog_loop(out_path, wire_path))
    await asyncio.sleep(0.18)
    watchdog.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await watchdog

    rt = store.read_runtime(task_id)
    assert injected is True
    assert rt.status == "awaiting_approval"
    assert rt.failure_reason == "approval reason"
    # Subsequent ticks in awaiting_approval pause/clear the stall clock.
    assert rt.stalled_at is None
    assert write_kwargs, "watchdog should have persisted at least once"
    assert all(kw.get("_lock_held") is True and kw.get("fsync") is False for kw in write_kwargs)
