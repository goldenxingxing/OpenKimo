from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import subprocess
import time
from collections.abc import Awaitable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import psutil

from kimo_cli.utils.logging import logger
from kimo_cli.utils.subprocess_env import get_clean_env

from .models import TaskControl, TaskRuntime, is_terminal_status
from .store import BackgroundTaskStore

_PROCESS_WAIT_TIMEOUT_S = 5.0
_STALL_LOG_TAIL_CHARS = 2_000


def _output_fileno(output_file: Any) -> int | None:
    """``fileno()`` of the task output file, or ``None`` once it is closed.

    The heartbeat loop samples output size from this fd; the supervisor closes
    the file when the process finishes, so a late tick must not fail on it.
    """
    if output_file is None:
        return None
    try:
        return output_file.fileno()
    except (OSError, ValueError):
        return None


def _heartbeat_snapshot_missing(snapshot: Any) -> bool:
    """Whether ``read_runtime`` returned its blank fallback instead of the record.

    The worker records ``child_pid`` right after spawning, before the heartbeat
    loop starts, so a snapshot without one is a failed read. Writing it back
    would erase the pid, status and heartbeat of the running task.
    """
    return getattr(snapshot, "child_pid", None) is None


@dataclass(frozen=True)
class _GroupActivity:
    """Activity snapshot of the task's own process group (never host-wide CPU)."""

    alive: bool
    cpu_total: float
    io_bytes: int
    out_bytes: int
    child_count: int
    states: tuple[str, ...]


def _sample_group_activity(
    *,
    pgid: int | None,
    child_pid: int | None,
    output_fd: int | None,
) -> _GroupActivity:
    """Sample CPU time, I/O bytes, output bytes and member count for the task.

    A process's own utime+stime only advances when *that* process is scheduled,
    so unrelated host load cannot fake progress. macOS has no D-state, so we do
    not rely on state alone: any of CPU/IO/output/child-count changes counts.
    """
    out_bytes = 0
    if output_fd is not None:
        with contextlib.suppress(OSError):
            out_bytes = os.fstat(output_fd).st_size

    pids: list[int] = []
    if pgid is not None:
        # psutil.Process has no pgid() method on macOS; query the process table
        # once per tick and filter by the task's own pgid.
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            out = subprocess.run(
                ["ps", "-eo", "pid=,pgid="],
                capture_output=True,
                text=True,
                check=False,
                timeout=_PROCESS_WAIT_TIMEOUT_S,
            ).stdout
            for line in out.splitlines():
                parts = line.split()
                if len(parts) == 2 and parts[0].isdigit() and parts[1] == str(pgid):
                    pids.append(int(parts[0]))
    elif child_pid is not None:
        pids.append(child_pid)
        with contextlib.suppress(psutil.NoSuchProcess, psutil.AccessDenied, OSError):
            pids.extend(proc.pid for proc in psutil.Process(child_pid).children(recursive=True))

    cpu_total = 0.0
    io_bytes = 0
    states: list[str] = []
    for pid in pids:
        try:
            proc = psutil.Process(pid)
            cpu = proc.cpu_times()
            cpu_total += cpu.user + cpu.system
            io_counters_fn = getattr(proc, "io_counters", None)
            if callable(io_counters_fn):
                with contextlib.suppress(psutil.AccessDenied, OSError, NotImplementedError):
                    io = io_counters_fn()
                    io_bytes += int(getattr(io, "read_bytes", 0)) + int(
                        getattr(io, "write_bytes", 0)
                    )
            with contextlib.suppress(psutil.AccessDenied, OSError):
                states.append(proc.status())
        except (psutil.NoSuchProcess, OSError):
            continue

    return _GroupActivity(
        alive=bool(states) or bool(pids),
        cpu_total=cpu_total,
        io_bytes=io_bytes,
        out_bytes=out_bytes,
        child_count=len(pids),
        states=tuple(sorted(states)),
    )


def terminate_process_tree_windows(pid: int, *, force: bool) -> None:
    args = ["taskkill", "/PID", str(pid), "/T"]
    if force:
        args.append("/F")
    try:
        subprocess.run(
            args,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=_PROCESS_WAIT_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired:
        logger.warning(
            "taskkill timed out for pid {pid} (force={force}); continuing cleanup",
            pid=pid,
            force=force,
        )


def _signal_process_group_posix(pgid: int, sig: int) -> None:
    """Send ``sig`` to the process group ``pgid``, tolerating a reaped leader.

    ``os.killpg`` returns ``EPERM`` on macOS once the group leader has been
    reaped, even though SIGTERM-ignoring descendants are still alive in the
    (orphaned) group and need the later SIGKILL. Fall back to enumerating the
    surviving members with ``ps`` and signaling each directly so cleanup never
    crashes and still reaches the descendants.
    """
    if os.name == "nt":
        return
    try:
        os.killpg(pgid, sig)
    except ProcessLookupError:
        return
    except PermissionError:
        try:
            out = subprocess.run(
                ["ps", "-o", "pid=", "-g", str(pgid)],
                capture_output=True,
                text=True,
                check=False,
                timeout=_PROCESS_WAIT_TIMEOUT_S,
            ).stdout
        except (OSError, subprocess.SubprocessError):
            return
        for token in out.split():
            if token.isdigit():
                try:
                    os.kill(int(token), sig)
                except (ProcessLookupError, PermissionError):
                    continue


def _read_log_tail(output_path: Path, *, max_chars: int = _STALL_LOG_TAIL_CHARS) -> str:
    try:
        with output_path.open("rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - max_chars))
            return fh.read(max_chars).decode("utf-8", errors="replace")
    except OSError:
        return ""


async def _cancel_helper_tasks(tasks: tuple[asyncio.Task[Any] | None, ...]) -> None:
    """Cancel helper tasks without replacing the worker's active exception."""
    for task in tasks:
        if task is None:
            continue
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            logger.warning(
                "Background worker helper task failed during shutdown: {error}", error=exc
            )


async def _await_protected(awaitable: Awaitable[Any]) -> Any:
    """Await ``awaitable`` to completion even if this task is cancelled.

    Process cleanup and the terminal runtime write must run to the end: a
    CancelledError delivered while they are in flight (e.g. a second cancel or
    event-loop shutdown) would otherwise abandon the child process and leave
    the task stuck in a non-terminal state. The work runs in its own task and
    is re-awaited across cancellations; the caller re-raises its own
    cancellation after this returns.
    """
    task = asyncio.ensure_future(awaitable)
    while True:
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            if task.done():
                raise
            continue


async def run_background_task_worker(
    task_dir: Path,
    *,
    heartbeat_interval_ms: int = 5000,
    control_poll_interval_ms: int = 500,
    kill_grace_period_ms: int = 2000,
    stall_warn_s: float = 60.0,
    stall_kill_s: float = 120.0,
) -> None:
    task_dir = task_dir.expanduser().resolve()
    task_id = task_dir.name
    store = BackgroundTaskStore(task_dir.parent)
    spec = store.read_spec(task_id)
    started_at = time.time()

    def _mark_starting(current: TaskRuntime) -> TaskRuntime:
        current.status = "starting"
        current.worker_pid = os.getpid()
        current.started_at = started_at
        current.heartbeat_at = started_at
        current.updated_at = started_at
        return current

    store.update_runtime(task_id, _mark_starting)

    control = store.read_control(task_id)
    if control.kill_requested_at is not None:

        def _mark_killed_before_start(current: TaskRuntime) -> TaskRuntime:
            current.status = "killed"
            current.interrupted = True
            current.finished_at = time.time()
            current.updated_at = current.finished_at
            current.failure_reason = control.kill_reason or "Killed before command start"
            return current

        store.update_runtime(task_id, _mark_killed_before_start)
        return

    if spec.command is None or spec.shell_path is None or spec.cwd is None:

        def _mark_incomplete(current: TaskRuntime) -> TaskRuntime:
            current.status = "failed"
            current.finished_at = time.time()
            current.updated_at = current.finished_at
            current.failure_reason = "Task spec is incomplete for bash worker"
            return current

        store.update_runtime(task_id, _mark_incomplete)
        return

    process: asyncio.subprocess.Process | None = None
    output_file: Any = None
    output_path = store.output_path(task_id)
    process_wait_task: asyncio.Task[int] | None = None
    control_task: asyncio.Task[None] | None = None
    heartbeat_task: asyncio.Task[None] | None = None
    teardown_task: asyncio.Task[None] | None = None
    stop_event = asyncio.Event()
    kill_sent_at: float | None = None
    timed_out = False
    timeout_reason: str | None = None

    async def _heartbeat_loop() -> None:
        nonlocal timed_out, timeout_reason, teardown_task
        # Baseline snapshot taken at the first tick; never warn on the first tick.
        prev: _GroupActivity | None = None
        while not stop_event.is_set():
            await asyncio.sleep(heartbeat_interval_ms / 1000)
            snapshot = store.read_runtime(task_id)
            if snapshot.finished_at is not None:
                return
            if _heartbeat_snapshot_missing(snapshot):
                logger.warning(
                    "Background runtime for {task} unreadable; skipping heartbeat",
                    task=task_id,
                )
                continue
            now = time.time()

            pgid = snapshot.child_pgid if os.name != "nt" else None
            activity = await asyncio.to_thread(
                _sample_group_activity,
                pgid=pgid,
                child_pid=snapshot.child_pid,
                output_fd=_output_fileno(output_file),
            )
            should_kill = False
            idle_s = 0.0

            def _apply_heartbeat(
                current: TaskRuntime,
                *,
                now: float = now,
                activity: _GroupActivity = activity,
                prev: _GroupActivity | None = prev,
            ) -> TaskRuntime:
                nonlocal should_kill, idle_s
                current.heartbeat_at = now
                current.updated_at = now
                if prev is None:
                    current.last_progress_at = now
                else:
                    progressed = (
                        activity.cpu_total > prev.cpu_total + 1e-6
                        or activity.io_bytes > prev.io_bytes
                        or activity.out_bytes > prev.out_bytes
                        or activity.child_count != prev.child_count
                    )
                    if progressed:
                        current.last_progress_at = now
                        # Progress resumed: allow a future stall to warn again.
                        current.stalled_at = None
                        current.stall_diagnostics = None

                if activity.alive:
                    current.last_cpu_total = activity.cpu_total
                    current.last_io_bytes = activity.io_bytes
                    current.last_out_bytes = activity.out_bytes
                    current.last_child_count = activity.child_count

                last_progress = current.last_progress_at or current.started_at or now
                idle_s = max(0.0, now - last_progress)
                if activity.alive and idle_s >= stall_warn_s and current.stalled_at is None:
                    current.stalled_at = now
                    current.stall_diagnostics = {
                        "idle_s": round(idle_s, 1),
                        "elapsed_s": round(now - (current.started_at or now), 1),
                        "last_progress_at": last_progress,
                        "process_states": list(activity.states),
                        "cpu_total_s": round(activity.cpu_total, 2),
                        "io_bytes": activity.io_bytes,
                        "out_bytes": activity.out_bytes,
                        "child_count": activity.child_count,
                        "log_tail": _read_log_tail(output_path),
                    }
                if (
                    activity.alive
                    and idle_s >= stall_kill_s
                    and process is not None
                    and process.returncode is None
                ):
                    should_kill = True
                return current

            # Heartbeats repeat for the whole task lifetime; skip fsync and keep
            # slow filesystem operations off the process-supervision loop. The
            # read-modify-write happens under the store lock (update_runtime) so
            # it cannot clobber a concurrent reset_watchdog/terminal write.
            updated = await asyncio.to_thread(
                store.update_runtime, task_id, _apply_heartbeat, fsync=False
            )
            if updated is None:
                refreshed = store.read_runtime(task_id)
                if refreshed.finished_at is not None or is_terminal_status(refreshed.status):
                    return
                # Unreadable runtime: keep heartbeating without writing.
                continue
            prev = activity

            if should_kill:
                timed_out = True
                timeout_reason = (
                    f"No progress for {int(idle_s)}s; terminated by "
                    f"no-progress watchdog after {stall_kill_s:.0f}s"
                )
                if teardown_task is None:
                    # Supervisor-hosted teardown: the leader exiting cancels
                    # this helper, which must not cut the SIGTERM→SIGKILL
                    # escalation for its descendants.
                    teardown_task = asyncio.create_task(_cleanup_process())
                # Do NOT return here: a clean heartbeat completion trips
                # _raise_helper_failure and the task is then published as a
                # generic "heartbeat helper stopped unexpectedly" failure,
                # losing timed_out/timeout_reason. Keep looping and let the
                # process-wait task finish the supervisor run instead.
                continue

    async def _signal_process_tree(force: bool = False) -> None:
        nonlocal kill_sent_at
        if process is None:
            return
        kill_sent_at = kill_sent_at or time.monotonic()

        if os.name == "nt":
            await asyncio.to_thread(terminate_process_tree_windows, process.pid, force=force)
            return

        # Signal the process group even when the leader has already exited:
        # SIGTERM-ignoring descendants still need the later SIGKILL.
        await asyncio.to_thread(
            _signal_process_group_posix,
            process.pid,
            signal.SIGKILL if force else signal.SIGTERM,
        )

    async def _wait_for_process_bounded() -> None:
        if process is None or process.returncode is not None:
            return
        try:
            await asyncio.wait_for(process.wait(), timeout=_PROCESS_WAIT_TIMEOUT_S)
        except TimeoutError:
            logger.error(
                "Timed out waiting for background process {pid} after SIGKILL",
                pid=process.pid,
            )

    async def _cleanup_process(*, force: bool = False) -> None:
        if process is None:
            return
        await _signal_process_tree(force=force)
        if not force:
            await asyncio.sleep(kill_grace_period_ms / 1000)
        await _signal_process_tree(force=True)
        await _wait_for_process_bounded()

    async def _control_loop() -> None:
        while not stop_event.is_set():
            current_control: TaskControl = store.read_control(task_id)
            if current_control.kill_requested_at is not None:
                await _signal_process_tree(force=current_control.force)
                if (
                    kill_sent_at is not None
                    and time.monotonic() - kill_sent_at >= kill_grace_period_ms / 1000
                ):
                    await _signal_process_tree(force=True)
            await asyncio.sleep(control_poll_interval_ms / 1000)

    def _raise_helper_failure(task: asyncio.Task[None], name: str) -> None:
        if not task.done():
            return
        exc = task.exception()
        if exc is not None:
            raise exc
        raise RuntimeError(f"Background worker {name} helper stopped unexpectedly")

    try:
        with output_path.open("ab") as opened_output:
            output_file = opened_output
            env = get_clean_env()
            # Override SHELL so commands that read $SHELL see the bash we're
            # actually running, mirroring the foreground Shell tool's behavior.
            env["SHELL"] = spec.shell_path
            spawn_kwargs: dict[str, Any] = {
                "stdin": subprocess.DEVNULL,
                "stdout": output_file,
                "stderr": output_file,
                "cwd": spec.cwd,
                "env": env,
            }
            if os.name == "nt":
                spawn_kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            else:
                spawn_kwargs["start_new_session"] = True

            # Enable pipefail for bash so a pipeline's exit code reflects the
            # failing stage (``python x.py | tail`` must not report tail's 0).
            command = (
                f"set -o pipefail; {spec.command}" if spec.shell_name == "bash" else spec.command
            )
            args = (spec.shell_path, "-c", command)
            process = await asyncio.create_subprocess_exec(*args, **spawn_kwargs)

            running_at = time.time()
            child_pid = process.pid

            def _mark_running(current: TaskRuntime) -> TaskRuntime:
                current.status = "running"
                current.child_pid = child_pid
                current.child_pgid = child_pid if os.name != "nt" else None
                current.updated_at = running_at
                current.heartbeat_at = running_at
                return current

            store.update_runtime(task_id, _mark_running)

            process_wait_task = asyncio.create_task(process.wait())
            heartbeat_task = asyncio.create_task(_heartbeat_loop())
            control_task = asyncio.create_task(_control_loop())
            supervised = (process_wait_task, heartbeat_task, control_task)
            done, _ = await asyncio.wait(
                supervised,
                return_when=asyncio.FIRST_COMPLETED,
            )
            # A failed heartbeat/control helper is as important as process
            # completion: never leave the child unsupervised.
            _raise_helper_failure(heartbeat_task, "heartbeat")
            _raise_helper_failure(control_task, "control")
            if process_wait_task not in done:
                raise RuntimeError("Background worker supervisor stopped without a process")
            returncode = await process_wait_task

            # Converge a stall-initiated teardown before publishing terminal
            # state: the leader may exit while the SIGTERM→SIGKILL escalation
            # for its descendants is still in flight, and this path has no kill
            # control request for the cleanup below to trigger.
            if teardown_task is not None:
                await _await_protected(teardown_task)

            # The leader can exit between a kill request and helper escalation.
            # Reap its remaining process group before publishing a terminal state.
            control = store.read_control(task_id)
            if control.kill_requested_at is not None:
                await _cleanup_process(force=control.force)
                returncode = process.returncode
    except asyncio.CancelledError:

        async def _finalize_cancelled() -> None:
            await _cleanup_process()
            finished_at = time.time()
            exit_code = process.returncode if process is not None else None

            def _apply_cancelled(current: TaskRuntime) -> TaskRuntime:
                current.status = "killed"
                current.interrupted = True
                current.finished_at = finished_at
                current.updated_at = finished_at
                current.heartbeat_at = finished_at
                current.exit_code = exit_code
                current.failure_reason = "Worker cancelled"
                return current

            await asyncio.to_thread(store.update_runtime, task_id, _apply_cancelled)

        # Shielded: a second cancellation must not cut cleanup or the terminal
        # write, which would strand the child and leave the task non-terminal.
        await _await_protected(_finalize_cancelled())
        raise
    except Exception as exc:
        error = exc

        async def _finalize_failed() -> None:
            await _cleanup_process(force=True)
            logger.exception("Background task worker failed")
            finished_at = time.time()

            def _apply_failed(current: TaskRuntime) -> TaskRuntime:
                current.status = "failed"
                current.interrupted = True
                current.finished_at = finished_at
                current.updated_at = finished_at
                current.failure_reason = str(error)
                return current

            await asyncio.to_thread(store.update_runtime, task_id, _apply_failed)

        await _await_protected(_finalize_failed())
        return
    finally:
        stop_event.set()
        await _cancel_helper_tasks((heartbeat_task, control_task))
        if process_wait_task is not None and not process_wait_task.done():
            process_wait_task.cancel()
            await _cancel_helper_tasks((process_wait_task,))
        if teardown_task is not None and not teardown_task.done():
            # Cancelled/error paths must not leave a stall teardown running
            # unsupervised, nor abort its SIGKILL escalation.
            await _await_protected(asyncio.gather(teardown_task, return_exceptions=True))

    control = store.read_control(task_id)
    finished_at = time.time()

    def _apply_final(current: TaskRuntime) -> TaskRuntime:
        current.finished_at = finished_at
        current.updated_at = finished_at
        current.exit_code = returncode
        current.heartbeat_at = finished_at
        if timed_out:
            current.status = "failed"
            current.interrupted = True
            current.timed_out = True
            current.failure_reason = timeout_reason
        elif control.kill_requested_at is not None:
            current.status = "killed"
            current.interrupted = True
            current.failure_reason = control.kill_reason or "Killed"
        elif returncode == 0:
            current.status = "completed"
            current.failure_reason = None
        else:
            current.status = "failed"
            current.failure_reason = f"Command failed with exit code {returncode}"
        return current

    await _await_protected(asyncio.to_thread(store.update_runtime, task_id, _apply_final))
