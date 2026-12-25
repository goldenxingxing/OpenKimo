"""OCR fix pkg_012: reset_watchdog must not clobber a concurrent worker write."""

from __future__ import annotations

from kimo_cli.background import TaskSpec


def _running_task(runtime, task_id: str) -> None:
    manager = runtime.background_tasks
    store = manager.store
    store.create_task(
        TaskSpec(
            id=task_id,
            kind="bash",
            session_id=runtime.session.id,
            description="pkg012",
            tool_call_id="tool-012",
        )
    )
    rt = store.read_runtime(task_id)
    rt.status = "running"
    rt.child_pid = 4242
    rt.child_pgid = 4242
    rt.heartbeat_at = 1.0
    rt.last_progress_at = 1.0
    store.write_runtime(task_id, rt)


def test_reset_watchdog_reads_modifies_and_writes_under_the_runtime_lock(runtime) -> None:
    """The old version wrote a snapshot taken outside `_runtime_lock`, which
    could resurrect a stale status/child_pid over a concurrent worker write."""
    task_id = "b0120001"
    _running_task(runtime, task_id)
    manager = runtime.background_tasks
    store = manager.store

    calls: list[str] = []
    original = manager._update_runtime

    def spy(target: str, mutator):  # noqa: ANN001
        calls.append(target)
        return original(target, mutator)

    manager._update_runtime = spy  # type: ignore[method-assign]
    assert manager.reset_watchdog(task_id) is True

    assert calls == [task_id]
    after = store.read_runtime(task_id)
    assert after.stalled_at is None
    assert after.last_progress_at > 1.0
    assert after.child_pid == 4242


def test_reset_watchdog_ignores_terminal_tasks(runtime) -> None:
    task_id = "b0120002"
    _running_task(runtime, task_id)
    manager = runtime.background_tasks
    store = manager.store
    rt = store.read_runtime(task_id)
    rt.status = "completed"
    store.write_runtime(task_id, rt)

    assert manager.reset_watchdog(task_id) is False
    assert store.read_runtime(task_id).last_progress_at == 1.0
