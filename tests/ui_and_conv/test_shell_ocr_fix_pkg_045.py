"""Regression tests for OCR fix package pkg_045 (src/kimo_cli/ui/shell/__init__.py)."""

from __future__ import annotations

import asyncio
import os
import time
from collections import deque
from types import SimpleNamespace
from typing import Any, cast

import pytest

import kimo_cli.ui.shell as shell_module
from kimo_cli.soul import Soul
from kimo_cli.ui.shell.prompt import CwdLostError, PromptMode, UserInput
from kimo_cli.wire.types import ApprovalRequest, ApprovalResponse, TextPart


def _make_shell_soul() -> Any:
    return SimpleNamespace(
        name="Test Soul",
        available_slash_commands=[],
        model_capabilities=set(),
        model_name=None,
        thinking=False,
    )


def _make_user_input(command: str) -> UserInput:
    return UserInput(
        mode=PromptMode.AGENT,
        command=command,
        resolved_command=command,
        content=[TextPart(text=command)],
    )


def _make_kimo_shell(runtime: Any, tmp_path: Any) -> shell_module.Shell:
    from kosong.tooling.empty import EmptyToolset

    from kimo_cli.soul.agent import Agent
    from kimo_cli.soul.context import Context
    from kimo_cli.soul.kimosoul import KimoSoul

    agent = Agent(name="Test", system_prompt="test", toolset=EmptyToolset(), runtime=runtime)
    soul = KimoSoul(agent, context=Context(file_backend=tmp_path / "h.jsonl"))
    return shell_module.Shell(soul)


class _FakePromptSession:
    def __init__(
        self,
        responses: list[tuple[bool, UserInput | BaseException]] | None = None,
    ) -> None:
        self._responses = deque(responses or [])
        self.last_submission_was_running = False
        self.attached: list[Any] = []
        self.detached: list[Any] = []
        self.invalidated = 0

    async def prompt_next(self) -> UserInput:
        was_running, response = self._responses.popleft()
        self.last_submission_was_running = was_running
        if isinstance(response, BaseException):
            raise response
        return response

    def running_prompt_accepts_submission(self) -> bool:
        return True

    def attach_modal(self, modal: Any) -> None:
        self.attached.append(modal)

    def detach_modal(self, modal: Any) -> None:
        self.detached.append(modal)

    def invalidate(self) -> None:
        self.invalidated += 1


class _ScriptedPromptSession:
    """Prompt session whose prompt_next runs a scripted coroutine factory."""

    def __init__(self, prompt_next: Any) -> None:
        self._prompt_next = prompt_next
        self.attached: list[Any] = []
        self.detached: list[Any] = []
        self.invalidated = 0

    async def prompt_next(self) -> Any:
        return await self._prompt_next()

    def attach_modal(self, modal: Any) -> None:
        self.attached.append(modal)

    def detach_modal(self, modal: Any) -> None:
        self.detached.append(modal)

    def invalidate(self) -> None:
        self.invalidated += 1


class _FakePromptActivity:
    def __init__(self, *, pending: bool, recent: bool, remaining: float = 0.0) -> None:
        self._pending = pending
        self._recent = recent
        self._remaining = remaining

    def has_pending_input(self) -> bool:
        return self._pending

    def had_recent_input_activity(self, *, within_s: float) -> bool:
        return self._recent

    def recent_input_activity_remaining(self, *, within_s: float) -> float:
        return self._remaining


class _FakeSink:
    def __init__(self) -> None:
        self.messages: list[Any] = []

    def enqueue_external_message(self, msg: Any) -> None:
        self.messages.append(msg)


# ---------------------------------------------------------------------------
# C0149: dismiss_task must be reclaimed when the btw modal exits
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_btw_modal_reclaims_all_child_tasks_after_llm_finishes(
    runtime, tmp_path, monkeypatch
) -> None:
    async def _fast_answer(soul, question, on_text_chunk=None):
        await asyncio.sleep(0.01)
        return ("answer", None)

    monkeypatch.setattr("kimo_cli.soul.btw.execute_side_question", _fast_answer)

    async def _prompt_next() -> Any:
        await asyncio.sleep(0.05)
        raise EOFError

    session = _ScriptedPromptSession(_prompt_next)
    shell = _make_kimo_shell(runtime, tmp_path)

    before = asyncio.all_tasks()
    await asyncio.wait_for(shell._run_btw_modal("why?", session), timeout=5.0)  # type: ignore[arg-type]
    await asyncio.sleep(0)

    leaked = [t for t in asyncio.all_tasks() - before if not t.done()]
    assert leaked == []
    assert session.detached


@pytest.mark.asyncio
async def test_btw_modal_cancellation_reclaims_dismiss_task(runtime, tmp_path, monkeypatch) -> None:
    async def _slow_answer(soul, question, on_text_chunk=None):
        await asyncio.sleep(5)
        return ("late", None)

    monkeypatch.setattr("kimo_cli.soul.btw.execute_side_question", _slow_answer)

    async def _prompt_next() -> Any:
        await asyncio.sleep(5)
        raise EOFError

    session = _ScriptedPromptSession(_prompt_next)
    shell = _make_kimo_shell(runtime, tmp_path)

    before = asyncio.all_tasks()
    modal_task = asyncio.create_task(
        shell._run_btw_modal("why?", session)  # type: ignore[arg-type]
    )
    await asyncio.sleep(0.02)
    modal_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await modal_task
    await asyncio.sleep(0)

    # Cancelling mid-wait must not leave a pending dismiss-event waiter behind.
    leaked = [t for t in asyncio.all_tasks() - before if not t.done()]
    assert leaked == []
    assert session.detached


# ---------------------------------------------------------------------------
# C0150: teardown waits for background tasks to finish their finally blocks
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cancel_background_tasks_and_wait_awaits_cleanup() -> None:
    shell = shell_module.Shell(cast(Soul, _make_shell_soul()))
    cleaned = asyncio.Event()

    async def _worker() -> None:
        try:
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0.01)
            cleaned.set()

    shell._start_background_task(_worker())
    await asyncio.sleep(0)
    await shell._cancel_background_tasks_and_wait()

    assert cleaned.is_set()
    assert shell._background_tasks == set()


@pytest.mark.asyncio
async def test_cancel_background_tasks_sync_variant_still_returns_tasks() -> None:
    shell = shell_module.Shell(cast(Soul, _make_shell_soul()))
    task = shell._start_background_task(asyncio.sleep(60))
    cancelled = shell._cancel_background_tasks()

    assert cancelled == [task]
    assert shell._background_tasks == set()
    with pytest.raises(asyncio.CancelledError):
        await task


# ---------------------------------------------------------------------------
# C1077: wait_for_next cancellation must reclaim its idle reader
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_wait_for_next_cancellation_does_not_orphan_idle_reader() -> None:
    watcher = shell_module._BackgroundCompletionWatcher.__new__(
        shell_module._BackgroundCompletionWatcher
    )
    watcher._event = asyncio.Event()
    watcher._notifications = None
    watcher._can_auto_trigger_pending = lambda: True

    queue: asyncio.Queue[shell_module._PromptEvent] = asyncio.Queue()
    task = asyncio.create_task(watcher.wait_for_next(queue))
    await asyncio.sleep(0)
    assert not task.done()

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0)

    sentinel = shell_module._PromptEvent(kind="input")
    queue.put_nowait(sentinel)
    await asyncio.sleep(0)
    assert queue.qsize() == 1
    assert queue.get_nowait() is sentinel


# ---------------------------------------------------------------------------
# C1078: approval grace window is wired into background auto-trigger deferral
# ---------------------------------------------------------------------------


def test_approval_grace_window_defers_background_auto_trigger() -> None:
    shell = shell_module.Shell(cast(Soul, _make_shell_soul()))
    assert shell._approval_grace_remaining_s() == 0.0

    shell._note_approval_activity()
    grace = shell._approval_grace_remaining_s()
    assert 0.0 < grace <= shell_module._BG_AUTO_TRIGGER_APPROVAL_GRACE_S

    prompt = _FakePromptActivity(pending=False, recent=False)
    assert shell_module.Shell._should_defer_background_auto_trigger(prompt, False, grace) is True
    timeout = shell_module.Shell._background_auto_trigger_timeout_s(prompt, grace)
    assert timeout == pytest.approx(grace, abs=0.05)

    # Once the grace window has expired, deferral returns to normal behaviour.
    shell._last_approval_activity_at = time.monotonic() - 1000.0
    assert shell._approval_grace_remaining_s() == 0.0
    assert (
        shell_module.Shell._should_defer_background_auto_trigger(
            prompt, False, shell._approval_grace_remaining_s()
        )
        is False
    )


# ---------------------------------------------------------------------------
# C1080: router failures are reported as error events, not unhandled crashes
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_route_prompt_events_reports_tty_failure_as_error_event(monkeypatch) -> None:
    def _boom() -> None:
        raise RuntimeError("tty gone")

    monkeypatch.setattr(shell_module, "ensure_tty_sane", _boom)
    shell = shell_module.Shell(cast(Soul, _make_shell_soul()))
    prompt_session = _FakePromptSession()
    idle_events: asyncio.Queue[shell_module._PromptEvent] = asyncio.Queue()
    resume_prompt = asyncio.Event()
    resume_prompt.set()

    await asyncio.wait_for(
        shell._route_prompt_events(prompt_session, idle_events, resume_prompt),  # type: ignore[arg-type]
        timeout=2.0,
    )

    event = idle_events.get_nowait()
    assert event.kind == "error"
    assert not resume_prompt.is_set()


@pytest.mark.asyncio
async def test_route_prompt_events_reports_running_handler_failure_as_error_event(
    monkeypatch,
) -> None:
    monkeypatch.setattr(shell_module, "ensure_tty_sane", lambda: None)
    monkeypatch.setattr(shell_module, "ensure_new_line", lambda: None)
    shell = shell_module.Shell(cast(Soul, _make_shell_soul()))
    prompt_session = _FakePromptSession([(True, _make_user_input("hello"))])
    idle_events: asyncio.Queue[shell_module._PromptEvent] = asyncio.Queue()
    resume_prompt = asyncio.Event()
    resume_prompt.set()

    def _boom(user_input: UserInput) -> None:
        raise RuntimeError("handler failed")

    shell._bind_running_input(_boom, lambda: None)

    await asyncio.wait_for(
        shell._route_prompt_events(prompt_session, idle_events, resume_prompt),  # type: ignore[arg-type]
        timeout=2.0,
    )

    event = idle_events.get_nowait()
    assert event.kind == "error"
    assert not resume_prompt.is_set()


# ---------------------------------------------------------------------------
# C1081: shell commands are stopped and reaped when the task is cancelled
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_run_shell_command_terminates_process_group_on_cancel(monkeypatch) -> None:
    if os.name != "posix":
        pytest.skip("process-group teardown is POSIX specific")

    real_create = asyncio.create_subprocess_shell
    created: list[asyncio.subprocess.Process] = []

    async def _spy(*args: Any, **kwargs: Any) -> asyncio.subprocess.Process:
        proc = await real_create(*args, **kwargs)
        created.append(proc)
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_shell", _spy)

    shell = shell_module.Shell(cast(Soul, _make_shell_soul()))
    task = asyncio.create_task(shell._run_shell_command("sleep 30"))

    for _ in range(300):
        if created:
            break
        await asyncio.sleep(0.01)
    assert created, "shell command never started"
    proc = created[0]

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    # The command was terminated and reaped instead of outliving the task.
    assert proc.returncode is not None

    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        try:
            os.killpg(proc.pid, 0)
        except ProcessLookupError:
            break
        await asyncio.sleep(0.02)
    else:
        pytest.fail("shell command process group survived cancellation")


# ---------------------------------------------------------------------------
# C1082: closing the view retires forwarded per-view requests and bridges
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_clear_active_view_retires_forwarded_requests_and_bridges(runtime, tmp_path) -> None:
    from kimo_cli.approval_runtime import ApprovalSource

    shell = _make_kimo_shell(runtime, tmp_path)
    runtime.approval_runtime.create_request(
        request_id="req-view-1",
        tool_call_id="c1",
        sender="Shell",
        action="run command",
        description="cmd",
        display=[],
        source=ApprovalSource(kind="background_agent", id="t1"),
    )
    request = ApprovalRequest(
        id="req-view-1",
        tool_call_id="c1",
        sender="Shell",
        action="run command",
        description="cmd",
        source_kind="background_agent",
        source_id="t1",
    )
    sink = _FakeSink()
    shell._set_active_view(sink)
    shell._forward_approval_to_sink(request)
    await asyncio.sleep(0)

    bridge = shell._sink_approval_bridge_tasks["req-view-1"]
    assert not bridge.done()

    shell._clear_active_view()
    await asyncio.sleep(0)

    assert bridge.cancelled()
    assert shell._sink_forwarded_requests == {}
    assert shell._sink_approval_bridge_tasks == {}

    requeued = list(shell._pending_approval_requests)
    assert [r.id for r in requeued] == ["req-view-1"]
    assert requeued[0] is not request


# ---------------------------------------------------------------------------
# C2055: a CwdLostError in the btw modal prompt surfaces instead of hanging
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_btw_modal_cwd_lost_error_propagates_without_hanging(
    runtime, tmp_path, monkeypatch
) -> None:
    async def _slow_answer(soul, question, on_text_chunk=None):
        await asyncio.sleep(10)
        return ("never", None)

    monkeypatch.setattr("kimo_cli.soul.btw.execute_side_question", _slow_answer)

    async def _prompt_next() -> Any:
        raise CwdLostError("working directory vanished")

    session = _ScriptedPromptSession(_prompt_next)
    shell = _make_kimo_shell(runtime, tmp_path)

    with pytest.raises(CwdLostError):
        await asyncio.wait_for(
            shell._run_btw_modal("why?", session),
            timeout=5.0,  # type: ignore[arg-type]
        )
    assert session.detached


# ---------------------------------------------------------------------------
# C2056: external ApprovalResponse resolves requests forwarded to the sink
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_external_approval_response_resolves_forwarded_sink_request(
    runtime, tmp_path
) -> None:
    from kimo_cli.approval_runtime import ApprovalSource

    shell = _make_kimo_shell(runtime, tmp_path)
    runtime.approval_runtime.create_request(
        request_id="req-ext-1",
        tool_call_id="c1",
        sender="Shell",
        action="run command",
        description="cmd",
        display=[],
        source=ApprovalSource(kind="background_agent", id="t1"),
    )
    request = ApprovalRequest(
        id="req-ext-1",
        tool_call_id="c1",
        sender="Shell",
        action="run command",
        description="cmd",
        source_kind="background_agent",
        source_id="t1",
    )
    sink = _FakeSink()
    shell._set_active_view(sink)
    shell._forward_approval_to_sink(request)
    await asyncio.sleep(0)
    bridge = shell._sink_approval_bridge_tasks["req-ext-1"]

    # External resolution (e.g. web UI) resolves in the runtime and the
    # resulting ApprovalResponse reaches the shell from the root hub.
    runtime.approval_runtime.resolve("req-ext-1", "approve", feedback="ok")
    await shell._handle_root_hub_message(
        ApprovalResponse(request_id="req-ext-1", response="approve", feedback="ok")
    )

    assert request.resolved is True
    assert any(isinstance(m, ApprovalResponse) for m in sink.messages)

    # The bridging task finishes instead of waiting forever on the old future.
    await asyncio.wait_for(bridge, timeout=2.0)
    await asyncio.sleep(0)
    assert "req-ext-1" not in shell._sink_approval_bridge_tasks
    assert "req-ext-1" not in shell._sink_forwarded_requests
