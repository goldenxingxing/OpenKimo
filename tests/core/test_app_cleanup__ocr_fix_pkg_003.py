"""Regression tests for KimoCLI startup/cleanup (OCR pkg_003).

Covers:

- startup abort reaps the managed-model refresh task and cleans the toolset
  (C0770, C0771);
- ``shutdown_background_tasks`` no longer swallows cancellation (C0772);
- ``await_bg_tasks_shutdown`` propagates caller cancellation (C0773);
- the approval bridge logs its own failure instead of leaving an unretrieved
  task exception (C0774);
- ``close()`` is the one idempotent place that releases the refresh task, the
  MCP toolset and the runtime (C1984);
- ``_env`` scopes its warning filter to dateparser and restores the process
  filters (C0769).
"""

from __future__ import annotations

import asyncio
import contextlib
import re
import warnings
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from kaos.path import KaosPath

from kimo_cli.app import KimoCLI, _abort_startup, _deliver_approval_answer


def _make_cli(*, toolset: Any = None, runtime_close: Any = None) -> KimoCLI:
    runtime = MagicMock()
    runtime.close = runtime_close if runtime_close is not None else AsyncMock()
    runtime.config.background.keep_alive_on_exit = False

    cli = KimoCLI.__new__(KimoCLI)
    cli._soul = MagicMock()
    cli._soul.agent.toolset = toolset if toolset is not None else AsyncMock()
    cli._runtime = runtime
    cli._env_overrides = {}
    cli._bg_refresh_task = None
    return cli


@pytest.mark.asyncio
async def test_close_releases_refresh_task_toolset_and_runtime() -> None:
    # C1984: close() used to leave the refresh task, the MCP toolset and its
    # background loading running for ACP / IM callers.
    toolset = MagicMock()
    toolset.cleanup = AsyncMock()
    cli = _make_cli(toolset=toolset)

    async def _forever() -> None:
        await asyncio.sleep(60)

    task = asyncio.create_task(_forever())
    cli._bg_refresh_task = task
    await asyncio.sleep(0)

    await cli.close()
    # Idempotent: a second call (e.g. shutdown after an explicit close) is safe.
    await cli.close()

    assert task.done()
    assert task.cancelled()
    assert toolset.cleanup.await_count == 2
    cast(AsyncMock, cli._runtime.close).assert_awaited()


@pytest.mark.asyncio
async def test_close_reaps_the_refresh_task_before_returning() -> None:
    # C1984: cancelling without awaiting left config.toml writes in flight.
    finished: list[bool] = []

    async def _refresh() -> None:
        try:
            await asyncio.sleep(60)
        finally:
            await asyncio.sleep(0.01)
            finished.append(True)

    cli = _make_cli()
    cli._bg_refresh_task = asyncio.create_task(_refresh())
    await asyncio.sleep(0)

    await cli.close()

    assert finished == [True]


@pytest.mark.asyncio
async def test_abort_startup_reaps_refresh_task_and_cleans_toolset() -> None:
    # C0770 + C0771: the task was cancelled but never awaited, and the toolset
    # built by load_agent was never cleaned up.
    finished: list[bool] = []

    async def _refresh() -> None:
        try:
            await asyncio.sleep(60)
        finally:
            await asyncio.sleep(0.01)
            finished.append(True)

    task = asyncio.create_task(_refresh())
    await asyncio.sleep(0)

    toolset = MagicMock()
    toolset.cleanup = AsyncMock()
    runtime = MagicMock()
    runtime.close = AsyncMock()
    runtime.startup_toolset = toolset

    await _abort_startup(runtime, task)

    assert finished == [True]
    assert task.done()
    toolset.cleanup.assert_awaited_once()
    runtime.close.assert_awaited_once()
    assert runtime.startup_toolset is None


@pytest.mark.asyncio
async def test_abort_startup_does_not_swallow_cleanup_cancellation() -> None:
    # C0770: `except BaseException` hid cancellation of the abort itself.
    toolset = MagicMock()
    toolset.cleanup = AsyncMock(side_effect=asyncio.CancelledError())
    runtime = MagicMock()
    runtime.close = AsyncMock()
    runtime.startup_toolset = toolset

    with pytest.raises(asyncio.CancelledError):
        await _abort_startup(runtime, None)

    runtime.close.assert_not_awaited()


@pytest.mark.asyncio
async def test_abort_startup_logs_ordinary_cleanup_errors() -> None:
    runtime = MagicMock()
    runtime.close = AsyncMock(side_effect=RuntimeError("close boom"))
    runtime.startup_toolset = None

    # An ordinary failure is logged and contained, the original startup error
    # is what the caller sees.
    await _abort_startup(runtime, None)
    runtime.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_shutdown_propagates_cancellation_from_toolset_cleanup() -> None:
    # C0772: `except (Exception, asyncio.CancelledError)` turned cancellation
    # into "continuing exit".
    toolset = MagicMock()
    toolset.cleanup = AsyncMock(side_effect=asyncio.CancelledError())
    cli = _make_cli(toolset=toolset)

    with pytest.raises(asyncio.CancelledError):
        await cli.shutdown_background_tasks()


@pytest.mark.asyncio
async def test_shutdown_contains_ordinary_cleanup_errors() -> None:
    toolset = MagicMock()
    toolset.cleanup = AsyncMock(side_effect=RuntimeError("cleanup boom"))
    cli = _make_cli(toolset=toolset)

    await cli.shutdown_background_tasks()

    toolset.cleanup.assert_awaited_once()
    cast(AsyncMock, cli._runtime.close).assert_awaited()


@pytest.mark.asyncio
async def test_await_bg_tasks_shutdown_lets_caller_cancellation_through() -> None:
    # C0773: wait_for(shield(task)) swallowed cancellation of the caller.
    async def _forever() -> None:
        await asyncio.sleep(60)

    cli = _make_cli()
    cli._bg_refresh_task = asyncio.create_task(_forever())

    waiter = asyncio.create_task(cli.await_bg_tasks_shutdown(timeout=10))
    await asyncio.sleep(0.01)
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter

    # A timeout is still just "stop waiting", not an error.
    await cli.await_bg_tasks_shutdown(timeout=0.01)
    assert not cli._bg_refresh_task.done()
    cli._bg_refresh_task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await cli._bg_refresh_task


class _FakeRequest:
    def __init__(self, request_id: str = "req-1", answer: Any = None) -> None:
        self.id = request_id
        self.feedback = None
        self._answer = answer

    async def wait(self) -> Any:
        return self._answer


@pytest.mark.asyncio
async def test_approval_bridge_logs_failure_and_untracks() -> None:
    # C0774: an escaping exception was never retrieved and the dicts were
    # dropped in a `finally` that ran before the task was reaped.
    untracked: list[bool] = []

    def _resolve(*_args: Any, **_kwargs: Any) -> bool:
        raise RuntimeError("resolve boom")

    await _deliver_approval_answer(
        cast(Any, _FakeRequest()),
        resolve=_resolve,
        untrack=lambda: untracked.append(True),
    )

    assert untracked == [True]


@pytest.mark.asyncio
async def test_approval_bridge_delivers_answer_and_untracks() -> None:
    untracked: list[bool] = []
    calls: list[tuple[Any, ...]] = []

    def _resolve(*args: Any, **kwargs: Any) -> bool:
        calls.append((*args, kwargs))
        return True

    await _deliver_approval_answer(
        cast(Any, _FakeRequest("req-2", answer="yes")),
        resolve=_resolve,
        untrack=lambda: untracked.append(True),
    )

    assert untracked == [True]
    assert calls and calls[0][0] == "req-2"


@pytest.mark.asyncio
async def test_approval_bridge_untracks_on_cancellation_and_reraises() -> None:
    untracked: list[bool] = []

    class _Cancelled:
        id = "req-3"
        feedback = None

        async def wait(self) -> Any:
            raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await _deliver_approval_answer(
            cast(Any, _Cancelled()),
            resolve=lambda *_a, **_k: True,
            untrack=lambda: untracked.append(True),
        )
    assert untracked == [True]


@pytest.mark.asyncio
async def test_env_scopes_warning_filter_and_restores_it(tmp_path) -> None:
    # C0769: the filter was global and never removed.
    cli = _make_cli()
    cli._runtime.session.work_dir = KaosPath(str(tmp_path))
    cli._runtime.oauth.refreshing = MagicMock(side_effect=lambda _runtime: _nullcontext())

    before = list(warnings.filters)
    async with cli._env():
        added = [f for f in warnings.filters if f not in before]
        assert len(added) >= 1
        assert all(f[0] == "ignore" and f[2] is DeprecationWarning for f in added)
        # The module is stored as a compiled pattern; it must match dateparser
        # submodules only, not every DeprecationWarning in the process.
        modules = [f[3] for f in added if isinstance(f[3], re.Pattern)]
        assert len(modules) == len(added)
        assert all(m.pattern == r"dateparser(\.|$)" for m in modules)
        assert all(m.match("dateparser.date") for m in modules)
        assert not any(m.match("json") for m in modules)

    assert warnings.filters == before


@contextlib.asynccontextmanager
async def _nullcontext():
    yield
