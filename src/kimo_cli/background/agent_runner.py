# pyright: reportPrivateUsage=false
from __future__ import annotations

import asyncio
import contextlib
import os
import time
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

from kimo_cli.approval_runtime import (
    ApprovalSource,
    reset_current_approval_source,
    set_current_approval_source,
)
from kimo_cli.soul import RunCancelled
from kimo_cli.subagents.builder import SubagentBuilder
from kimo_cli.subagents.core import SubagentRunSpec, prepare_soul
from kimo_cli.subagents.output import SubagentOutputWriter
from kimo_cli.subagents.runner import run_with_summary_continuation
from kimo_cli.utils.logging import logger
from kimo_cli.wire import Wire

if TYPE_CHECKING:
    from kimo_cli.approval_runtime.models import ApprovalRuntimeEvent
    from kimo_cli.background.manager import BackgroundTaskManager
    from kimo_cli.soul.agent import Runtime


class _AgentStalledError(Exception):
    """Internal: subagent produced no output/wire progress past the kill threshold."""


def _file_marker(path: Path) -> tuple[int, int]:
    try:
        st = path.stat()
        return st.st_mtime_ns, st.st_size
    except OSError:
        return (0, 0)


def _read_output_tail(path: Path, *, max_bytes: int = 2_000) -> str:
    try:
        with path.open("rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - max_bytes))
            return fh.read(max_bytes).decode("utf-8", errors="replace")
    except OSError:
        return ""


class BackgroundAgentRunner:
    def __init__(
        self,
        *,
        runtime: Runtime,
        manager: BackgroundTaskManager,
        task_id: str,
        agent_id: str,
        subagent_type: str,
        prompt: str,
        model_override: str | None,
        timeout_s: int | None = None,
        resumed: bool = False,
    ) -> None:
        self._runtime = runtime
        self._manager = manager
        self._task_id = task_id
        self._agent_id = agent_id
        self._subagent_type = subagent_type
        self._prompt = prompt
        self._model_override = model_override
        self._timeout_s = timeout_s
        self._resumed = resumed
        self._builder = SubagentBuilder(runtime)
        self._approval_update_tasks: set[asyncio.Task[None]] = set()
        self._approval_update_lock = asyncio.Lock()

    async def run(self) -> None:
        assert self._runtime.approval_runtime is not None
        assert self._runtime.subagent_store is not None
        token = set_current_approval_source(
            ApprovalSource(
                kind="background_agent",
                id=self._task_id,
                agent_id=self._agent_id,
                subagent_type=self._subagent_type,
            )
        )
        approval_subscription = self._runtime.approval_runtime.subscribe(
            self._on_approval_runtime_event
        )
        task_output_path = self._manager.store.output_path(self._task_id)
        output = SubagentOutputWriter(
            self._runtime.subagent_store.output_path(self._agent_id),
            extra_paths=[task_output_path],
        )

        output_path = self._runtime.subagent_store.output_path(self._agent_id)
        wire_path = self._runtime.subagent_store.wire_path(self._agent_id)
        core_task = asyncio.create_task(self._run_core(output))
        watchdog_task = asyncio.create_task(self._stall_watchdog_loop(output_path, wire_path))

        try:
            supervised = {core_task, watchdog_task}
            if self._timeout_s is not None:
                done, _ = await asyncio.wait(
                    supervised,
                    timeout=self._timeout_s,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if not done:
                    core_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await core_task
                    raise TimeoutError(
                        f"Agent task timed out after {self._timeout_s}s"
                    ) from asyncio.CancelledError()
            else:
                done, _ = await asyncio.wait(supervised, return_when=asyncio.FIRST_COMPLETED)

            if watchdog_task in done:
                exc = watchdog_task.exception()
                if not core_task.done():
                    core_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await core_task
                if isinstance(exc, _AgentStalledError):
                    logger.warning(
                        "Background agent task {id} stalled: {err}",
                        id=self._task_id,
                        err=exc,
                    )
                    self._runtime.subagent_store.update_instance(self._agent_id, status="failed")
                    self._manager._mark_task_timed_out(self._task_id, str(exc))
                    output.error(str(exc))
                    return
                if exc is not None:
                    raise exc
                raise RuntimeError("Background agent watchdog stopped unexpectedly")
            await core_task
        except TimeoutError as exc:
            if isinstance(exc.__cause__, asyncio.CancelledError):
                # Task-level timeout from wait_for (it raises TimeoutError from CancelledError)
                logger.warning(
                    "Background agent task {id} timed out after {t}s",
                    id=self._task_id,
                    t=self._timeout_s,
                )
                self._runtime.subagent_store.update_instance(self._agent_id, status="failed")
                self._manager._mark_task_timed_out(
                    self._task_id, f"Agent task timed out after {self._timeout_s}s"
                )
                output.error(f"Agent task timed out after {self._timeout_s}s")
            else:
                # Internal timeout (e.g. aiohttp request) — treat as generic failure
                logger.exception("Background agent runner failed")
                self._runtime.subagent_store.update_instance(self._agent_id, status="failed")
                self._manager._mark_task_failed(self._task_id, str(exc), brief="Agent run error")
                output.error(str(exc))
        except asyncio.CancelledError:
            self._runtime.subagent_store.update_instance(self._agent_id, status="killed")
            self._manager._mark_task_killed(self._task_id, "Stopped by TaskStop")
            output.stage("cancelled")
            raise
        except RunCancelled:
            # RunCancelled is Exception (not BaseException), so re-raising it from
            # an asyncio.create_task would trigger "Task exception was never retrieved".
            # Just mark killed and return — cleanup is already done.
            self._runtime.subagent_store.update_instance(self._agent_id, status="killed")
            self._manager._mark_task_killed(self._task_id, "Run was cancelled")
            output.stage("cancelled")
        except Exception as exc:
            logger.exception("Background agent runner failed")
            self._runtime.subagent_store.update_instance(self._agent_id, status="failed")
            self._manager._mark_task_failed(self._task_id, str(exc), brief="Agent run error")
            output.error(str(exc))
        finally:
            # Whatever happens in approval cleanup below, the dict pop must
            # run — it is the *only* place that removes this task from
            # _live_agent_tasks, and BackgroundTaskManager.kill() relies on
            # that strong reference staying valid until cancellation has
            # finished propagating. If we let an exception in the cleanup
            # block skip the pop, the entry leaks forever.
            try:
                if not core_task.done():
                    core_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await core_task
                watchdog_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await watchdog_task
                for task in list(self._approval_update_tasks):
                    task.cancel()
                for task in list(self._approval_update_tasks):
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await task
                self._runtime.approval_runtime.unsubscribe(approval_subscription)
                self._runtime.approval_runtime.cancel_by_source("background_agent", self._task_id)
                reset_current_approval_source(token)
            finally:
                self._manager._live_agent_tasks.pop(self._task_id, None)

    async def _run_core(self, output: SubagentOutputWriter) -> None:
        assert self._runtime.subagent_store is not None
        self._manager._mark_task_running(self._task_id)
        output.stage("runner_started")

        type_def = self._runtime.labor_market.require_builtin_type(self._subagent_type)
        record = self._runtime.subagent_store.require_instance(self._agent_id)
        launch_spec = record.launch_spec
        if self._model_override is not None:
            launch_spec = replace(
                launch_spec,
                model_override=self._model_override,
                effective_model=self._model_override,
            )

        run_generation = self._runtime.subagent_store.begin_run(self._agent_id).run_generation
        spec = SubagentRunSpec(
            agent_id=self._agent_id,
            type_def=type_def,
            launch_spec=launch_spec,
            prompt=self._prompt,
            resumed=self._resumed,
            run_generation=run_generation,
        )
        soul, prompt = await prepare_soul(
            spec,
            self._runtime,
            self._builder,
            self._runtime.subagent_store,
            on_stage=output.stage,
        )

        # Propagate the parent hook engine to the subagent so SubagentStart /
        # SubagentStop hooks fire for foreground and background runs alike.
        if self._runtime.hook_engine is not None:
            soul.set_hook_engine(self._runtime.hook_engine)

        async def _ui_loop_fn(wire: Wire) -> None:
            wire_ui = wire.ui_side(merge=True)
            while True:
                msg = await wire_ui.receive()
                output.write_wire_message(msg)

        hook_engine = soul.hook_engine
        from kimo_cli.hooks import events as hook_events

        await hook_engine.trigger(
            "SubagentStart",
            matcher_value=self._subagent_type,
            input_data=hook_events.subagent_start(
                session_id=self._runtime.session.id,
                cwd=str(Path.cwd()),
                agent_name=self._subagent_type,
                prompt=self._prompt[:500],
            ),
        )

        output.stage("run_soul_start")
        final_response, failure = await run_with_summary_continuation(
            soul,
            prompt,
            _ui_loop_fn,
            self._runtime.subagent_store.wire_path(self._agent_id),
        )
        if failure is not None:
            self._manager._mark_task_failed(self._task_id, failure.message, brief=failure.brief)
            self._runtime.subagent_store.update_instance(self._agent_id, status="failed")
            output.stage(f"failed: {failure.brief}")
            self._manager.store.delete_wiki_evidence_manifest(self._task_id)
            return
        output.stage("run_soul_finished")

        if not final_response or not final_response.strip():
            self._manager._mark_task_failed(
                self._task_id, "Agent completed but produced no output.", brief="Empty agent output"
            )
            self._runtime.subagent_store.update_instance(self._agent_id, status="failed")
            output.stage("failed: empty output")
            self._manager.store.delete_wiki_evidence_manifest(self._task_id)
            return
        hook_engine.fire_and_forget_trigger(
            "SubagentStop",
            matcher_value=self._subagent_type,
            input_data=hook_events.subagent_stop(
                session_id=self._runtime.session.id,
                cwd=str(Path.cwd()),
                agent_name=self._subagent_type,
                response=(final_response or "")[:500],
            ),
        )
        output.summary(final_response)
        self._runtime.subagent_store.update_instance(self._agent_id, status="idle")
        # Seal before the task turns terminal: a manifest must never be
        # readable for a task the root can already see as completed.
        self._seal_wiki_evidence(soul.runtime, run_generation, final_response)
        self._manager._mark_task_completed(self._task_id)

    async def _stall_watchdog_loop(self, output_path: Path, wire_path: Path) -> None:
        """Watch subagent output/wire file growth as its liveness signal.

        Uses the separate (higher) agent stall thresholds because a subagent's
        own foreground Shell call can legitimately run silently up to 300s.
        Human approval waits pause the idle clock.
        """
        interval_s = max(self._manager._config.worker_heartbeat_interval_ms / 1000, 0.05)
        warn_s = self._manager._config.agent_stall_warn_s
        kill_s = self._manager._config.agent_stall_kill_s
        prev: tuple[int, int, int, int] | None = None
        last_progress = time.time()

        while True:
            await asyncio.sleep(interval_s)
            marker = _file_marker(output_path) + _file_marker(wire_path)
            now = time.time()
            runtime = self._manager.store.read_runtime(self._task_id)
            if runtime.status in {"completed", "failed", "killed", "lost"}:
                return

            store = self._manager.store
            if prev is None or marker != prev:
                prev = marker
                last_progress = now
                with store._runtime_lock(self._task_id):
                    runtime = store.read_runtime(self._task_id)
                    changed = False
                    if runtime.last_progress_at != now:
                        runtime.last_progress_at = now
                        changed = True
                    if runtime.stalled_at is not None:
                        runtime.stalled_at = None
                        runtime.stall_diagnostics = None
                        changed = True
                    if changed:
                        runtime.updated_at = now
                        store.write_runtime(self._task_id, runtime, fsync=False, _lock_held=True)
                continue

            if runtime.status == "awaiting_approval":
                last_progress = now
                with store._runtime_lock(self._task_id):
                    runtime = store.read_runtime(self._task_id)
                    if runtime.stalled_at is not None or runtime.stall_diagnostics is not None:
                        runtime.stalled_at = None
                        runtime.stall_diagnostics = None
                        runtime.updated_at = now
                        store.write_runtime(self._task_id, runtime, fsync=False, _lock_held=True)
                continue

            idle_s = now - last_progress
            if idle_s >= warn_s:
                with store._runtime_lock(self._task_id):
                    runtime = store.read_runtime(self._task_id)
                    if runtime.stalled_at is None:
                        runtime.stalled_at = now
                        runtime.stall_diagnostics = {
                            "idle_s": round(idle_s, 1),
                            "elapsed_s": round(now - (runtime.started_at or now), 1),
                            "last_progress_at": last_progress,
                            "output_size_bytes": marker[1] + marker[3],
                            "log_tail": _read_output_tail(output_path),
                        }
                        runtime.updated_at = now
                        store.write_runtime(self._task_id, runtime, fsync=False, _lock_held=True)
            if idle_s >= kill_s:
                raise _AgentStalledError(
                    f"Agent task stalled: no output/wire progress for {int(idle_s)}s; "
                    f"terminated by no-progress watchdog after {kill_s:.0f}s"
                )

    def _seal_wiki_evidence(
        self,
        subagent_runtime: Runtime,
        run_generation: int,
        final_response: str,
    ) -> None:
        from kimo_cli.background.models import WikiEvidenceManifest
        from kimo_cli.subagents.core import sealed_subagent_evidence
        from kimo_cli.wiki.schema import content_hash

        normalized = final_response.strip()
        if not normalized:
            return
        try:
            evidence = sealed_subagent_evidence(subagent_runtime)
            if not evidence:
                return
            self._manager.store.write_wiki_evidence_manifest(
                self._task_id,
                WikiEvidenceManifest(
                    agent_id=self._agent_id,
                    task_id=self._task_id,
                    run_generation=run_generation,
                    summary_hash=content_hash(normalized.encode("utf-8")),
                    evidence=evidence,
                ),
            )
        except Exception:
            logger.warning(
                "Failed to seal background Wiki evidence for task {task_id}; "
                "the result is delivered without a checkpoint",
                task_id=self._task_id,
            )
            self._manager.store.delete_wiki_evidence_manifest(self._task_id)

    def _on_approval_runtime_event(self, event: ApprovalRuntimeEvent) -> None:
        request = event.request
        if request.source.kind != "background_agent" or request.source.id != self._task_id:
            return
        task = asyncio.create_task(self._apply_approval_runtime_event(event))
        self._approval_update_tasks.add(task)
        task.add_done_callback(self._approval_update_tasks.discard)
        task.add_done_callback(self._log_approval_update_failure)

    async def _apply_approval_runtime_event(self, event: ApprovalRuntimeEvent) -> None:
        # Events arrive as separate tasks; holding a lock keeps their
        # to_thread state writes in dispatch order so a resolved request
        # cannot overwrite a newer awaiting_approval state (or vice versa).
        async with self._approval_update_lock:
            request = event.request
            if event.kind == "request_created":
                await asyncio.to_thread(
                    self._manager._mark_task_awaiting_approval,
                    self._task_id,
                    request.description,
                )
            elif event.kind == "request_resolved":
                assert self._runtime.approval_runtime is not None
                pending_for_task = [
                    pending
                    for pending in self._runtime.approval_runtime.list_pending()
                    if pending.source.kind == "background_agent"
                    and pending.source.id == self._task_id
                ]
                if pending_for_task:
                    return
                await asyncio.to_thread(
                    self._manager._mark_task_running,
                    self._task_id,
                )

    @staticmethod
    def _log_approval_update_failure(task: asyncio.Task[None]) -> None:
        with contextlib.suppress(asyncio.CancelledError):
            exc = task.exception()
            if exc is not None:
                logger.opt(exception=exc).error("Failed to apply background approval state update")
