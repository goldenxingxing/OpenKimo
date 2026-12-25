"""Regression tests for OCR fix package pkg_008 (run_soul lifecycle / active wire)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from kimo_cli import soul as soul_module
from kimo_cli.soul import RunCancelled, get_active_wire, get_wire_or_none, run_soul
from kimo_cli.utils.aioqueue import QueueShutDown
from kimo_cli.wire import Wire

pytestmark = pytest.mark.asyncio


class _Soul:
    """Soul whose run() waits until released (or raises the given error)."""

    def __init__(self, *, release: asyncio.Event | None = None, error: BaseException | None = None):
        self.release = release
        self.error = error
        self.started = asyncio.Event()

    async def run(self, user_input, *, skip_user_prompt_hook: bool = False) -> None:
        self.started.set()
        if self.release is not None:
            await self.release.wait()
        if self.error is not None:
            raise self.error


async def _drain_ui(wire: Wire) -> None:
    wire_ui = wire.ui_side(merge=True)
    while True:
        try:
            await wire_ui.receive()
        except QueueShutDown:
            return


# C2019: overlapping run_soul calls must not clobber the root turn's wire.
async def test_active_wire_tracks_root_turn_and_restores_on_exit() -> None:
    root_release = asyncio.Event()
    sub_release = asyncio.Event()
    root_soul = _Soul(release=root_release)
    sub_soul = _Soul(release=sub_release)

    root_task = asyncio.create_task(
        run_soul(root_soul, "hi", _drain_ui, asyncio.Event())  # type: ignore[arg-type]
    )
    await asyncio.wait_for(root_soul.started.wait(), timeout=2)
    root_wire = get_active_wire()
    assert root_wire is not None

    sub_runtime = SimpleNamespace(role="subagent")
    sub_task = asyncio.create_task(
        run_soul(
            sub_soul,
            "sub",
            _drain_ui,
            asyncio.Event(),
            runtime=sub_runtime,  # type: ignore[arg-type]
        )
    )
    await asyncio.wait_for(sub_soul.started.wait(), timeout=2)
    # The subagent turn must not hide the root turn's wire.
    assert get_active_wire() is root_wire

    root_release.set()
    await asyncio.wait_for(root_task, timeout=2)
    # Root turn is over while the subagent is still running: no active root wire.
    assert get_active_wire() is None

    sub_release.set()
    await asyncio.wait_for(sub_task, timeout=2)
    assert get_active_wire() is None
    assert soul_module._active_wires == []


# C0926: a UI loop that stops early must abort the run instead of being ignored.
async def test_ui_loop_returning_early_aborts_the_run() -> None:
    release = asyncio.Event()
    soul = _Soul(release=release)

    async def _short_ui(_wire: Wire) -> None:
        await soul.started.wait()
        return

    with pytest.raises(RuntimeError, match="UI loop stopped"):
        await asyncio.wait_for(
            run_soul(soul, "hi", _short_ui, asyncio.Event()),  # type: ignore[arg-type]
            timeout=2,
        )
    assert soul_module._active_wires == []
    assert get_wire_or_none() is None


# C0927: a UI loop crash must surface, not be swallowed during cleanup.
async def test_ui_loop_crash_propagates() -> None:
    release = asyncio.Event()
    soul = _Soul(release=release)

    async def _crashing_ui(_wire: Wire) -> None:
        await soul.started.wait()
        raise ValueError("ui died")

    with pytest.raises(ValueError, match="ui died"):
        await asyncio.wait_for(
            run_soul(soul, "hi", _crashing_ui, asyncio.Event()),  # type: ignore[arg-type]
            timeout=2,
        )
    assert get_wire_or_none() is None


# C2016: the cancel branch always raises RunCancelled...
async def test_cancel_event_raises_run_cancelled() -> None:
    release = asyncio.Event()
    soul = _Soul(release=release)
    cancel_event = asyncio.Event()

    task = asyncio.create_task(
        run_soul(soul, "hi", _drain_ui, cancel_event)  # type: ignore[arg-type]
    )
    await asyncio.wait_for(soul.started.wait(), timeout=2)
    cancel_event.set()
    with pytest.raises(RunCancelled):
        await asyncio.wait_for(task, timeout=2)


# ...and a cancelled *caller* still sees its own CancelledError.
async def test_outer_cancellation_is_not_reported_as_run_cancelled() -> None:
    release = asyncio.Event()
    soul = _Soul(release=release)

    task = asyncio.create_task(
        run_soul(soul, "hi", _drain_ui, asyncio.Event())  # type: ignore[arg-type]
    )
    await asyncio.wait_for(soul.started.wait(), timeout=2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert get_wire_or_none() is None
    assert soul_module._active_wires == []


# C2017 / C2018: cleanup completes (and state is restored) when the soul fails.
async def test_failed_soul_restores_context_and_shuts_down_wire() -> None:
    soul = _Soul(error=RuntimeError("soul boom"))
    ui_shut_down = asyncio.Event()

    async def _ui(wire: Wire) -> None:
        await _drain_ui(wire)
        ui_shut_down.set()

    with pytest.raises(RuntimeError, match="soul boom"):
        await asyncio.wait_for(
            run_soul(soul, "hi", _ui, asyncio.Event()),  # type: ignore[arg-type]
            timeout=2,
        )
    assert ui_shut_down.is_set()
    assert get_wire_or_none() is None
    assert get_active_wire() is None
    assert soul_module._active_wires == []
