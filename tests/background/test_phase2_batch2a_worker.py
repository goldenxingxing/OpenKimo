"""Phase-2 batch 2a regressions for the background worker terminal write path.

C0798: cancellation must not cut process cleanup or the terminal runtime write.
C1997: a stall teardown is supervisor-owned and converges even if the leader
       exits while SIGTERM→SIGKILL escalation is still in flight.
C1995: heartbeat updates read-modify-write under the store lock, so a
       concurrent runtime update is not lost.
"""

from __future__ import annotations

import asyncio
import os
import shlex
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from kimo_cli.background import (
    BackgroundTaskStore,
    TaskRuntime,
    TaskSpec,
    run_background_task_worker,
)
from kimo_cli.background import worker as worker_module

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX process groups")


def _process_is_alive(pid: int) -> bool:
    result = subprocess.run(
        ["ps", "-o", "stat=", "-p", str(pid)],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        check=False,
        text=True,
    )
    state = result.stdout.strip()
    return bool(state) and not state.startswith("Z")


async def _wait_for_path(path: Path) -> None:
    async with asyncio.timeout(5):
        while not path.exists() or not path.read_text(encoding="utf-8").strip():
            await asyncio.sleep(0.01)


async def _assert_process_stopped(pid: int) -> None:
    async with asyncio.timeout(5):
        while _process_is_alive(pid):
            await asyncio.sleep(0.02)


def _sigterm_ignoring_child_spec(runtime, task_id: str, pid_file: Path) -> TaskSpec:
    child_code = (
        "import os, signal, sys, time; "
        "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        "open(sys.argv[1], 'w').write(str(os.getpid())); "
        "time.sleep(30)"
    )
    command = (
        f"{shlex.quote(sys.executable)} -c {shlex.quote(child_code)} "
        f"{shlex.quote(str(pid_file))} & sleep 30"
    )
    return TaskSpec(
        id=task_id,
        kind="bash",
        session_id=runtime.session.id,
        description="phase2 batch2a worker regression",
        tool_call_id=f"tool-{task_id}",
        command=command,
        shell_name="bash",
        shell_path="/bin/bash",
        cwd=str(runtime.session.work_dir),
        timeout_s=60,
    )


@pytest.mark.asyncio
async def test_cancelled_worker_finishes_cleanup_and_terminal_write(runtime, tmp_path: Path):
    """A second cancellation during cleanup must not skip the terminal write."""
    store = BackgroundTaskStore(runtime.session.context_file.parent / "tasks")
    pid_file = tmp_path / "cancel-shield-child.pid"
    spec = _sigterm_ignoring_child_spec(runtime, "b2acancel", pid_file)
    store.create_task(spec)
    worker = asyncio.create_task(
        run_background_task_worker(
            store.task_dir(spec.id),
            heartbeat_interval_ms=20,
            control_poll_interval_ms=10,
            kill_grace_period_ms=400,
        )
    )
    child_pid: int | None = None
    try:
        await _wait_for_path(pid_file)
        child_pid = int(pid_file.read_text(encoding="utf-8"))
        worker.cancel()
        # Second cancel lands while _cleanup_process is sleeping in the grace
        # period; without shielding it aborts cleanup and the terminal write.
        await asyncio.sleep(0.08)
        worker.cancel()
        await asyncio.sleep(0.08)
        worker.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(worker, timeout=10)

        final = store.read_runtime(spec.id)
        assert final.status == "killed"
        assert final.interrupted is True
        assert final.failure_reason == "Worker cancelled"
        assert final.finished_at is not None
        await _assert_process_stopped(child_pid)
    finally:
        if child_pid is not None and _process_is_alive(child_pid):
            os.kill(child_pid, 9)
        if not worker.done():
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)


@pytest.mark.asyncio
async def test_stall_teardown_escalates_after_leader_exits(runtime, tmp_path: Path):
    """The stall path's SIGKILL escalation must run even after the leader dies.

    The leader (bash) exits on the SIGTERM sent to the process group, which
    completes process_wait_task; the SIGTERM-ignoring descendant is only
    reaped by the supervisor-owned teardown's later SIGKILL.
    """
    store = BackgroundTaskStore(runtime.session.context_file.parent / "tasks")
    pid_file = tmp_path / "stall-teardown-child.pid"
    spec = _sigterm_ignoring_child_spec(runtime, "b2astall", pid_file)
    store.create_task(spec)
    child_pid: int | None = None
    try:
        await asyncio.wait_for(
            run_background_task_worker(
                store.task_dir(spec.id),
                heartbeat_interval_ms=20,
                control_poll_interval_ms=10,
                kill_grace_period_ms=400,
                stall_warn_s=0.2,
                stall_kill_s=0.6,
            ),
            timeout=15,
        )

        final = store.read_runtime(spec.id)
        assert final.status == "failed"
        assert final.interrupted is True
        assert final.timed_out is True
        assert "no-progress watchdog" in (final.failure_reason or "")
        child_pid = int(pid_file.read_text(encoding="utf-8"))
        await _assert_process_stopped(child_pid)
    finally:
        if child_pid is not None and _process_is_alive(child_pid):
            os.kill(child_pid, 9)


@pytest.mark.asyncio
async def test_heartbeat_update_does_not_lose_concurrent_runtime_write(
    runtime, monkeypatch: pytest.MonkeyPatch
):
    """Heartbeat read-modify-write happens inside update_runtime's lock."""
    store = BackgroundTaskStore(runtime.session.context_file.parent / "tasks")
    spec = TaskSpec(
        id="b2aheart1",
        kind="bash",
        session_id=runtime.session.id,
        description="heartbeat lock test",
        tool_call_id="tool-b2a-heartbeat",
        command="sleep 30",
        shell_name="bash",
        shell_path="/bin/bash",
        cwd=str(runtime.session.work_dir),
        timeout_s=60,
    )
    store.create_task(spec)

    gate = threading.Event()
    release = threading.Event()
    calls = [0]
    real_sample = worker_module._sample_group_activity

    def gated_sample(**kwargs):
        calls[0] += 1
        if calls[0] == 3:
            gate.set()
            release.wait(timeout=5)
        return real_sample(**kwargs)

    monkeypatch.setattr(worker_module, "_sample_group_activity", gated_sample)

    worker = asyncio.create_task(
        run_background_task_worker(
            store.task_dir(spec.id),
            heartbeat_interval_ms=40,
            control_poll_interval_ms=20,
            kill_grace_period_ms=50,
            stall_kill_s=60.0,
        )
    )
    try:
        async with asyncio.timeout(5):
            while not gate.is_set():
                await asyncio.sleep(0.01)

        sentinel = 9_999_999_999.0

        def _apply_external(current: TaskRuntime) -> TaskRuntime:
            current.last_progress_at = sentinel
            current.updated_at = time.time()
            return current

        # A concurrent writer (e.g. reset_watchdog) lands between the
        # heartbeat's snapshot read and its write.
        store.update_runtime(spec.id, _apply_external)
        heartbeat_before = store.read_runtime(spec.id).heartbeat_at
        release.set()

        async with asyncio.timeout(5):
            while True:
                current = store.read_runtime(spec.id)
                if current.heartbeat_at is not None and (
                    heartbeat_before is None or current.heartbeat_at > heartbeat_before
                ):
                    break
                await asyncio.sleep(0.01)

        assert store.read_runtime(spec.id).last_progress_at == sentinel
    finally:
        release.set()
        if not worker.done():
            worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
