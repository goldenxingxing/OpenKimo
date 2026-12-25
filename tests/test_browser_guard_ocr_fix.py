"""stop_async() must reap the browser child process before dropping its handle."""

from __future__ import annotations

import asyncio
import subprocess
import sys
import types
from pathlib import Path

APP = Path(__file__).resolve().parents[1] / "app"
if str(APP) not in sys.path:
    sys.path.insert(0, str(APP))

# Match tests/test_cdp_protocol.py: browser_guard imports playwright at module
# scope, which is not installed in every unit-test environment. No browser runs here.
if "playwright" not in sys.modules:  # pragma: no cover - env dependent
    pw = types.ModuleType("playwright")
    aio = types.ModuleType("playwright.async_api")
    aio.async_playwright = lambda: None
    aio.Browser = object
    aio.BrowserContext = object
    aio.Page = object
    pw.async_api = aio
    sys.modules["playwright"] = pw
    sys.modules["playwright.async_api"] = aio

import browser_guard  # noqa: E402


class _FakeAsyncProcess:
    """Minimal asyncio.subprocess.Process-shaped fake (async wait, sync signals)."""

    def __init__(self, ignores_terminate: bool = False) -> None:
        self.returncode: int | None = None
        self.ignores_terminate = ignores_terminate
        self.terminate_calls = 0
        self.kill_calls = 0
        self.wait_calls = 0

    def terminate(self) -> None:
        self.terminate_calls += 1
        if not self.ignores_terminate:
            self.returncode = -15

    def kill(self) -> None:
        self.kill_calls += 1
        self.returncode = -9

    async def wait(self) -> int:
        self.wait_calls += 1
        assert self.returncode is not None
        return self.returncode


class _FakeWS:
    def __init__(self) -> None:
        self.closed = False

    async def close(self) -> None:
        self.closed = True


async def test_stop_async_waits_for_async_process_interface() -> None:
    guard = browser_guard.BrowserCDPGuard()
    proc = _FakeAsyncProcess(ignores_terminate=True)
    ws = _FakeWS()
    guard.running = True
    guard.browser_process = proc
    guard.ws_connections["ws://tab"] = ws

    await guard.stop_async()

    assert proc.terminate_calls == 1
    assert proc.kill_calls == 1
    assert proc.wait_calls == 1, "wait() must be awaited to reap the child"
    assert guard.browser_process is None
    assert guard.ws_connections == {}
    assert ws.closed is True
    assert guard.running is False


async def test_stop_async_waits_for_terminating_async_process() -> None:
    guard = browser_guard.BrowserCDPGuard()
    proc = _FakeAsyncProcess(ignores_terminate=False)
    guard.browser_process = proc

    await guard.stop_async()

    assert proc.terminate_calls == 1
    assert proc.kill_calls == 0
    assert proc.wait_calls == 1
    assert guard.browser_process is None


async def test_stop_async_reaps_real_subprocess_on_term_and_sigkill() -> None:
    for ignore_sigterm in (False, True):
        if ignore_sigterm:
            script = (
                "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(30)"
            )
        else:
            script = "import time; time.sleep(30)"
        proc = subprocess.Popen([sys.executable, "-c", script])
        guard = browser_guard.BrowserCDPGuard()
        guard.browser_process = proc
        try:
            # Give the child time to install SIG_IGN before testing the kill path.
            await asyncio.sleep(0.2)
            await guard.stop_async()
            assert guard.browser_process is None
            # returncode is populated only by poll()/wait(); poll() ran before the
            # SIGKILL, so non-None here proves stop_async waited for termination.
            assert proc.returncode is not None
            assert proc.poll() == proc.returncode
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
