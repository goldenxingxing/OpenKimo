"""Regression tests for OCR fix pkg_022: ui/print stdin cancellation and wait loop."""

from __future__ import annotations

import asyncio
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from kimo_cli.cli import ExitCode
from kimo_cli.soul import MaxStepsReached
from kimo_cli.soul.kimosoul import KimoSoul
from kimo_cli.ui.print import Print


def _make_print(tmp_path: Path, *, input_format: str = "text") -> Print:
    return Print(
        soul=SimpleNamespace(runtime=None),
        input_format=input_format,  # type: ignore[arg-type]
        output_format="text",
        context_file=tmp_path / "context.json",
    )


def _capture_sigint(monkeypatch) -> list:
    handlers: list = []
    monkeypatch.setattr(
        "kimo_cli.ui.print.install_sigint_handler",
        lambda loop, handler: (handlers.append(handler), lambda: None)[1],
    )
    return handlers


class _FakeState:
    def __init__(self, *, active: bool, pending: bool = False, views: list | None = None):
        self.active = active
        self.pending = pending
        self.views = list(views or [])
        self.reconcile_count = 0
        self.kill_reasons: list[str] = []


def _fake_view(task_id: str, *, status: str = "running") -> MagicMock:
    view = MagicMock()
    view.spec.id = task_id
    view.spec.description = f"{task_id} desc"
    view.spec.timeout_s = 30
    view.runtime.status = status
    view.control.kill_requested_at = None
    return view


def _wire(state: _FakeState) -> tuple[MagicMock, MagicMock]:
    manager = MagicMock()
    manager.has_active_tasks = MagicMock(side_effect=lambda: state.active or bool(state.views))

    def _reconcile() -> None:
        state.reconcile_count += 1

    manager.reconcile = MagicMock(side_effect=_reconcile)
    manager.list_tasks = MagicMock(side_effect=lambda **kwargs: list(state.views))

    def _kill_all(*, reason: str = "Killed") -> list[str]:
        state.kill_reasons.append(reason)
        ids = [v.spec.id for v in state.views]
        state.views = []
        state.active = False
        return ids

    manager.kill_all_active = MagicMock(side_effect=_kill_all)

    notifications = MagicMock()
    notifications.has_pending_for_sink = MagicMock(side_effect=lambda sink: state.pending)
    notifications.claim_for_sink = MagicMock(return_value=[])
    notifications.ack = MagicMock()
    return manager, notifications


def _make_print_with_runtime(
    tmp_path: Path, manager: MagicMock, notifications: MagicMock, *, ceiling: int = 3600
) -> Print:
    soul = AsyncMock(spec=KimoSoul)
    soul.runtime = MagicMock()
    soul.runtime.role = "root"
    soul.runtime.background_tasks = manager
    soul.runtime.notifications = notifications
    soul.runtime.config.background.keep_alive_on_exit = False
    soul.runtime.config.background.print_wait_ceiling_s = ceiling
    soul.runtime.config.background.agent_task_timeout_s = 900
    soul.runtime.session.wire_file = tmp_path / "wire.jsonl"
    return Print(
        soul=soul,
        input_format="text",
        output_format="text",
        context_file=tmp_path / "context.json",
    )


# ---- C1072 / C1073: SIGINT must interrupt a blocked stdin read ----


async def test_sigint_interrupts_blocked_stdin_read(tmp_path: Path, monkeypatch) -> None:
    handlers = _capture_sigint(monkeypatch)
    gate = threading.Event()

    class BlockingStdin:
        def isatty(self) -> bool:
            return False

        def read(self) -> str:
            gate.wait(5)
            return "late command"

    monkeypatch.setattr(sys, "stdin", BlockingStdin())
    run_soul = AsyncMock()
    monkeypatch.setattr("kimo_cli.ui.print.run_soul", run_soul)

    p = _make_print(tmp_path)
    task = asyncio.create_task(p.run())
    await asyncio.sleep(0.05)
    handlers[0]()
    try:
        code = await asyncio.wait_for(task, 2)
    finally:
        gate.set()

    assert code == ExitCode.FAILURE
    run_soul.assert_not_called()


async def test_sigint_interrupts_stream_json_idle_read(tmp_path: Path, monkeypatch) -> None:
    handlers = _capture_sigint(monkeypatch)
    gate = threading.Event()

    class BlockingStdin:
        def isatty(self) -> bool:
            return True

        def readline(self) -> str:
            gate.wait(5)
            return ""

    monkeypatch.setattr(sys, "stdin", BlockingStdin())
    run_soul = AsyncMock()
    monkeypatch.setattr("kimo_cli.ui.print.run_soul", run_soul)

    p = _make_print(tmp_path, input_format="stream-json")
    task = asyncio.create_task(p.run())
    await asyncio.sleep(0.05)
    handlers[0]()
    try:
        code = await asyncio.wait_for(task, 2)
    finally:
        gate.set()

    assert code != ExitCode.SUCCESS, "an interrupted idle read must not report success"
    run_soul.assert_not_called()


# ---- C1075: a drain failure must not escape the recovery path ----


async def test_drain_failure_does_not_escape_recovery(tmp_path: Path) -> None:
    from kosong.chat_provider import ChatProviderError

    state = _FakeState(active=True, views=[_fake_view("b-early"), _fake_view("b-other")])
    manager, notifications = _wire(state)

    def claim_fails(sink, *, limit=8):
        # Storage fails while draining, and the notification is still cleared so
        # the test does not model an infinite retry loop.
        state.pending = False
        raise OSError("disk full")

    notifications.claim_for_sink.side_effect = claim_fails
    p = _make_print_with_runtime(tmp_path, manager, notifications)

    reconcile_orig = manager.reconcile.side_effect

    def first_reconcile() -> None:
        reconcile_orig()
        if state.reconcile_count == 1:
            state.pending = True

    manager.reconcile.side_effect = first_reconcile

    calls: list[str] = []

    async def fake_run_soul(soul_arg, user_input, *args, **kwargs) -> None:
        calls.append(user_input)
        if len(calls) == 2:
            raise ChatProviderError("provider outage")

    real_sleep = asyncio.sleep

    async def fake_sleep(duration: float) -> None:
        state.views = []
        state.active = False
        await real_sleep(0)

    with (
        patch("kimo_cli.ui.print.run_soul", side_effect=fake_run_soul),
        patch("kimo_cli.ui.print.asyncio.sleep", side_effect=fake_sleep),
    ):
        code = await p.run(command="original")

    assert code == ExitCode.SUCCESS
    assert len(calls) == 2


# ---- C2053: non-transient re-entry failures keep their failure exit code ----


async def test_non_transient_reentry_failure_is_not_swallowed(tmp_path: Path) -> None:
    state = _FakeState(active=True, views=[_fake_view("b-early"), _fake_view("b-other")])
    manager, notifications = _wire(state)
    p = _make_print_with_runtime(tmp_path, manager, notifications)

    reconcile_orig = manager.reconcile.side_effect

    def first_reconcile() -> None:
        reconcile_orig()
        if state.reconcile_count == 1:
            state.pending = True

    manager.reconcile.side_effect = first_reconcile

    calls: list[str] = []

    async def fake_run_soul(soul_arg, user_input, *args, **kwargs) -> None:
        calls.append(user_input)
        if len(calls) == 2:
            raise MaxStepsReached(n_steps=5)

    with patch("kimo_cli.ui.print.run_soul", side_effect=fake_run_soul):
        code = await p.run(command="original")

    assert code == ExitCode.FAILURE


# ---- C1076: tasks killed on timeout are not labelled "already finished" ----


async def test_killed_on_timeout_is_not_labelled_already_finished(tmp_path: Path) -> None:
    state = _FakeState(active=True, views=[_fake_view("b-agent")])
    manager, notifications = _wire(state)
    p = _make_print_with_runtime(tmp_path, manager, notifications, ceiling=2)

    def kill_and_mark(*, reason: str = "Killed") -> list[str]:
        state.kill_reasons.append(reason)
        # Agent kill() records the terminal status synchronously.
        state.views[0].runtime.status = "killed"
        ids = [v.spec.id for v in state.views]
        state.views = []
        state.active = False
        return ids

    manager.kill_all_active.side_effect = kill_and_mark

    calls: list[str] = []

    async def fake_run_soul(soul_arg, user_input, *args, **kwargs) -> None:
        calls.append(user_input)

    clock = [0.0]
    real_sleep = asyncio.sleep

    def fake_monotonic() -> float:
        return clock[0]

    async def fake_sleep(duration: float) -> None:
        clock[0] += duration
        await real_sleep(0)

    with (
        patch("kimo_cli.ui.print.run_soul", side_effect=fake_run_soul),
        patch("kimo_cli.ui.print.asyncio.sleep", side_effect=fake_sleep),
        patch("kimo_cli.ui.print.time.monotonic", side_effect=fake_monotonic),
    ):
        code = await p.run(command="work")

    assert code == ExitCode.FAILURE
    prompt = calls[1]
    assert "b-agent: b-agent desc (killed on timeout)" in prompt
    assert "already finished" not in prompt
