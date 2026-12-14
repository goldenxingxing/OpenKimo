"""Tests for background agent task timeout."""

from __future__ import annotations

import asyncio
import time
from unittest.mock import MagicMock

import pytest

from kimo_cli.background import TaskSpec
from kimo_cli.background.agent_runner import BackgroundAgentRunner


@pytest.fixture
def mock_runner(runtime):
    """Create a BackgroundAgentRunner with mocked internals."""
    manager = runtime.background_tasks
    manager._runtime = runtime

    # Pre-create task in the store so _mark_task_failed can write to it
    task_id = "agent-timeout-test"
    store = manager.store
    spec = TaskSpec(
        id=task_id,
        kind="agent",
        session_id=runtime.session.id,
        description="timeout test",
        tool_call_id="tool-t",
        owner_role="root",
    )
    store.create_task(spec)

    # Create a minimal subagent store mock
    runtime.subagent_store = MagicMock()
    runtime.subagent_store.output_path.return_value = store._root / "output.txt"
    runtime.subagent_store.output_path.return_value.parent.mkdir(parents=True, exist_ok=True)
    runtime.subagent_store.context_path.return_value = store._root / "ctx"
    runtime.subagent_store.wire_path.return_value = store._root / "wire.jsonl"
    runtime.subagent_store.prompt_path.return_value = MagicMock()
    runtime.subagent_store.require_instance.return_value = MagicMock(
        launch_spec=MagicMock(
            model_override=None,
            effective_model=None,
        )
    )

    return BackgroundAgentRunner(
        runtime=runtime,
        manager=manager,
        task_id=task_id,
        agent_id="a_test123",
        subagent_type="mocker",
        prompt="test prompt",
        model_override=None,
        timeout_s=2,  # 2-second timeout for testing
    )


async def test_background_agent_timeout(mock_runner, runtime):
    """A background agent that hangs should be stopped by timeout."""
    hang_forever = asyncio.Event()

    async def _hang(*args, **kwargs):
        await hang_forever.wait()

    mock_runner._run_core = _hang

    start = time.monotonic()
    await mock_runner.run()
    elapsed = time.monotonic() - start

    # Should have timed out in ~2 seconds, not hung forever
    assert elapsed < 5.0

    # Task should be marked as failed with timed_out semantics
    store = runtime.background_tasks.store
    rt = store.read_runtime("agent-timeout-test")
    assert rt.status == "failed"
    assert rt.timed_out is True
    assert rt.interrupted is True
    assert "timed out" in (rt.failure_reason or "")


async def test_background_agent_no_timeout(runtime):
    """When timeout_s is None, no timeout wrapper is applied."""
    manager = runtime.background_tasks
    manager._runtime = runtime
    runtime.subagent_store = MagicMock()

    runner = BackgroundAgentRunner(
        runtime=runtime,
        manager=manager,
        task_id="agent-no-timeout",
        agent_id="a_notime",
        subagent_type="mocker",
        prompt="test",
        model_override=None,
        timeout_s=None,
    )

    completed = asyncio.Event()

    async def _fast_core(*args, **kwargs):
        completed.set()

    runner._run_core = _fast_core
    await runner.run()
    assert completed.is_set()


async def test_background_agent_internal_timeout_with_deadline_set(runtime):
    """Production path: timeout_s is set (e.g. 900) but an internal TimeoutError
    (e.g. aiohttp sock_read) fires first. Should be generic failure, NOT timed_out."""
    manager = runtime.background_tasks
    manager._runtime = runtime

    task_id = "agent-deadln01"
    store = manager.store
    spec = TaskSpec(
        id=task_id,
        kind="agent",
        session_id=runtime.session.id,
        description="internal timeout with deadline",
        tool_call_id="tool-id",
        owner_role="root",
    )
    store.create_task(spec)

    runtime.subagent_store = MagicMock()
    runtime.subagent_store.output_path.return_value = store._root / "output2.txt"
    runtime.subagent_store.output_path.return_value.parent.mkdir(parents=True, exist_ok=True)

    runner = BackgroundAgentRunner(
        runtime=runtime,
        manager=manager,
        task_id=task_id,
        agent_id="a_prod",
        subagent_type="mocker",
        prompt="test",
        model_override=None,
        timeout_s=900,  # Production default — deadline IS set
    )

    async def _raise_internal_timeout(*args, **kwargs):
        raise TimeoutError("aiohttp sock_read timeout")

    runner._run_core = _raise_internal_timeout
    await runner.run()

    # Internal timeout should be generic failure, NOT timed_out
    rt = store.read_runtime(task_id)
    assert rt.status == "failed"
    assert rt.timed_out is not True
    assert "aiohttp" in (rt.failure_reason or "")


@pytest.mark.asyncio
async def test_background_agent_watchdog_kills_stalled_output(runtime):
    """A subagent whose output/wire files stop growing is warned on, then killed."""
    manager = runtime.background_tasks
    manager._runtime = runtime
    manager._config.worker_heartbeat_interval_ms = 50
    manager._config.agent_stall_warn_s = 0.15
    manager._config.agent_stall_kill_s = 0.35

    task_id = "agent-stall01"
    store = manager.store
    store.create_task(
        TaskSpec(
            id=task_id,
            kind="agent",
            session_id=runtime.session.id,
            description="stalled subagent",
            tool_call_id="tool-s",
            owner_role="root",
        )
    )
    out_path = store._root / "sub_out.txt"
    wire_path = store._root / "sub_wire.jsonl"
    runtime.subagent_store = MagicMock()
    runtime.subagent_store.output_path.return_value = out_path
    runtime.subagent_store.wire_path.return_value = wire_path

    runner = BackgroundAgentRunner(
        runtime=runtime,
        manager=manager,
        task_id=task_id,
        agent_id="a_stall",
        subagent_type="mocker",
        prompt="test",
        model_override=None,
        timeout_s=None,
    )

    hang = asyncio.Event()

    async def _hang(*args, **kwargs):
        await hang.wait()

    runner._run_core = _hang
    await runner.run()

    rt = store.read_runtime(task_id)
    assert rt.status == "failed"
    assert rt.timed_out is True
    assert rt.stalled_at is not None
    assert "no-progress watchdog" in (rt.failure_reason or "")


@pytest.mark.asyncio
async def test_background_agent_watchdog_ignores_growing_output(runtime):
    """A subagent that keeps writing output is never killed by the stall watchdog."""
    manager = runtime.background_tasks
    manager._runtime = runtime
    manager._config.worker_heartbeat_interval_ms = 50
    manager._config.agent_stall_warn_s = 0.3
    manager._config.agent_stall_kill_s = 0.6

    task_id = "agent-active01"
    store = manager.store
    store.create_task(
        TaskSpec(
            id=task_id,
            kind="agent",
            session_id=runtime.session.id,
            description="active subagent",
            tool_call_id="tool-a",
            owner_role="root",
        )
    )
    out_path = store._root / "sub_out2.txt"
    wire_path = store._root / "sub_wire2.jsonl"
    out_path.write_text("start\n")
    runtime.subagent_store = MagicMock()
    runtime.subagent_store.output_path.return_value = out_path
    runtime.subagent_store.wire_path.return_value = wire_path

    runner = BackgroundAgentRunner(
        runtime=runtime,
        manager=manager,
        task_id=task_id,
        agent_id="a_active",
        subagent_type="mocker",
        prompt="test",
        model_override=None,
        timeout_s=None,
    )

    async def _working(*args, **kwargs):
        with out_path.open("a") as fh:
            for i in range(6):
                fh.write(f"step {i}\n")
                fh.flush()
                await asyncio.sleep(0.12)

    runner._run_core = _working
    await runner.run()

    rt = store.read_runtime(task_id)
    assert rt.timed_out is False
    assert rt.stalled_at is None
