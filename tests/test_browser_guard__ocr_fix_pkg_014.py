"""Regression tests for the pkg_014 OCR findings in app/browser_guard.py."""

from __future__ import annotations

import asyncio
import importlib
import json
import sys
import time
import types
import urllib.parse
from pathlib import Path

APP = Path(__file__).resolve().parents[1] / "app"
if str(APP) not in sys.path:
    sys.path.insert(0, str(APP))

# Same stub as tests/test_browser_guard_ocr_fix.py: playwright is not installed
# in every unit-test environment and no browser is launched here.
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


class _OpenWS:
    def __init__(self) -> None:
        self.closed = False
        self.close_calls = 0

    async def close(self) -> None:
        self.close_calls += 1
        self.closed = True


class _SyncProc:
    """Popen-shaped fake with sync kill/wait."""

    def __init__(self) -> None:
        self.returncode: int | None = None
        self.killed = False
        self.waited = False

    def poll(self):
        return self.returncode

    def terminate(self):
        self.returncode = -15

    def kill(self):
        self.killed = True
        self.returncode = -9

    def wait(self, timeout=None):
        self.waited = True
        return self.returncode


# ── C0023: importing the module must not reset the host's loguru sinks ──────


def test_import_does_not_clear_loguru_sinks() -> None:
    from loguru import logger

    seen: list[str] = []
    sink_id = logger.add(lambda msg: seen.append(str(msg)))
    try:
        importlib.reload(browser_guard)
        logger.info("still-logged-after-reload")
        assert seen, "importing browser_guard must not remove the host's loguru sinks"
    finally:
        logger.remove(sink_id)


# ── C0548: /json/new takes the URL in the query string ──────────────────────


def test_open_new_tab_puts_url_in_query_string(monkeypatch) -> None:
    calls: list[tuple[tuple, dict]] = []

    class _Resp:
        status_code = 200
        text = ""

        def json(self):
            return {"id": "T1"}

    def fake_put(url, **kwargs):
        calls.append(((url,), kwargs))
        return _Resp()

    monkeypatch.setattr(browser_guard.requests, "put", fake_put)
    guard = browser_guard.BrowserCDPGuard()
    target = "https://example.org/a?b=1#frag"
    ok = asyncio.run(guard.open_new_tab(target))

    assert ok is True
    assert len(calls) == 1
    (url,), kwargs = calls[0]
    assert url == f"{guard.cdp_url}/json/new?{urllib.parse.quote(target, safe='')}"
    assert "json" not in kwargs


# ── C0547: concurrent _connect_to_tab must create a single connection ───────


def test_connect_to_tab_is_serialized(monkeypatch) -> None:
    created: list[_OpenWS] = []

    async def fake_connect(ws_url, **kwargs):
        await asyncio.sleep(0.01)
        ws = _OpenWS()
        created.append(ws)
        return ws

    monkeypatch.setattr(browser_guard.websockets, "connect", fake_connect)

    async def scenario():
        guard = browser_guard.BrowserCDPGuard()
        a, b = await asyncio.gather(
            guard._connect_to_tab("ws://tab-1"),
            guard._connect_to_tab("ws://tab-1"),
        )
        return guard, a, b

    guard, a, b = asyncio.run(scenario())
    assert len(created) == 1, "concurrent callers must not leak a second socket"
    assert a is b is created[0]
    assert guard.ws_connections["ws://tab-1"] is created[0]


# ── C0554: BrowserGuard.set_screen_resolution handles an empty page list ────


def test_browser_guard_set_screen_resolution_creates_page_and_stores_size() -> None:
    class _Page:
        def __init__(self) -> None:
            self.viewport = None

        async def set_viewport_size(self, size):
            self.viewport = size

    class _Browser:
        def __init__(self) -> None:
            self.pages: list[_Page] = []
            self.created = 0

        async def new_page(self):
            self.created += 1
            page = _Page()
            self.pages.append(page)
            return page

    guard = browser_guard.BrowserGuard()
    guard.browser = _Browser()
    asyncio.run(guard.set_screen_resolution(1280, 720))

    page = guard.browser.pages[0]
    assert page.viewport == {"width": 1280, "height": 720}
    assert (guard.width, guard.height) == (1280, 720)

    try:
        asyncio.run(guard.set_screen_resolution(0, 720))
    except ValueError:
        pass
    else:  # pragma: no cover - assertion branch
        raise AssertionError("non-positive resolution must be rejected")


# ── C0550 / C0549: set_screen_resolution checks the CDP result and records bounds


def _tab() -> dict:
    return {"type": "page", "id": "T1", "webSocketDebuggerUrl": "ws://tab-1"}


def test_set_screen_resolution_raises_when_cdp_fails(monkeypatch) -> None:
    async def fake_tabs():
        return [_tab()]

    guard = browser_guard.BrowserCDPGuard()
    guard.ws_connections["ws://tab-1"] = _OpenWS()
    responses = {"Browser.getWindowForTarget": {"windowId": 7}, "Browser.setWindowBounds": None}

    async def fake_send(ws, command, params=None, timeout=5.0):
        return responses[command]

    monkeypatch.setattr(guard, "get_cdp_tabs", fake_tabs)
    monkeypatch.setattr(guard, "_send_cdp_command", fake_send)

    try:
        asyncio.run(guard.set_screen_resolution(1024, 768))
    except RuntimeError:
        pass
    else:  # pragma: no cover - assertion branch
        raise AssertionError("a failed setWindowBounds must not report success")
    assert guard._custom_bounds is None

    responses["Browser.setWindowBounds"] = {}
    asyncio.run(guard.set_screen_resolution(1024, 768))
    assert guard._custom_bounds == (1024, 768)


def test_maximize_window_skips_when_custom_bounds_are_set(monkeypatch) -> None:
    async def fake_tabs():
        return [_tab()]

    guard = browser_guard.BrowserCDPGuard()
    guard.ws_connections["ws://tab-1"] = _OpenWS()
    guard._custom_bounds = (1024, 768)
    commands: list[str] = []

    async def fake_send(ws, command, params=None, timeout=5.0):
        commands.append(command)
        return {"windowId": 7, "bounds": {"windowState": "normal"}}

    monkeypatch.setattr(guard, "get_cdp_tabs", fake_tabs)
    monkeypatch.setattr(guard, "_send_cdp_command", fake_send)

    asyncio.run(guard.maximize_window("T1"))
    assert "Browser.setWindowBounds" not in commands


# ── C1908: concurrent _send_cdp_command calls must not steal responses ──────


class _OutOfOrderWS:
    """Replies to the first command slowly and the second quickly.

    With two recv() loops running at once the first caller receives (and
    discards) the second command's response, so both eventually time out.
    """

    def __init__(self) -> None:
        self.sent: list[dict] = []
        self._ready: list[str] = []
        self._tasks: list[asyncio.Task] = []

    async def send(self, data: str) -> None:
        msg = json.loads(data)
        self.sent.append(msg)
        delay = 0.03 if len(self.sent) == 1 else 0.01
        self._tasks.append(asyncio.create_task(self._reply_later(msg, delay)))

    async def _reply_later(self, msg: dict, delay: float) -> None:
        await asyncio.sleep(delay)
        self._ready.append(json.dumps({"id": msg["id"], "result": {"method": msg["method"]}}))

    async def recv(self) -> str:
        while not self._ready:
            await asyncio.sleep(0.001)
        return self._ready.pop(0)


def test_concurrent_cdp_commands_are_serialized() -> None:
    async def scenario():
        guard = browser_guard.BrowserCDPGuard()
        ws = _OutOfOrderWS()
        return await asyncio.gather(
            guard._send_cdp_command(ws, "cmd1", timeout=0.5),
            guard._send_cdp_command(ws, "cmd2", timeout=0.5),
        )

    first, second = asyncio.run(scenario())
    assert first == {"method": "cmd1"}
    assert second == {"method": "cmd2"}


# ── C0551: stop_async snapshots the connection dict before awaiting ─────────


def test_stop_async_survives_concurrent_changes_and_reaps_process() -> None:
    guard = browser_guard.BrowserCDPGuard()

    class _AddingWS(_OpenWS):
        async def close(self) -> None:
            # Another task inserting a connection mid-loop used to raise
            # RuntimeError and skip the browser-process cleanup below.
            guard.ws_connections["ws://late"] = _OpenWS()
            await super().close()

    proc = _SyncProc()
    guard.ws_connections["ws://tab"] = _AddingWS()
    guard.browser_process = proc

    asyncio.run(guard.stop_async())

    assert guard.ws_connections == {}
    assert guard.browser_process is None
    assert proc.waited is True
    assert guard.running is False


# ── C0552: a failed restart keeps the monitor loop alive ───────────────────


def test_monitor_loop_retries_after_failed_restart(monkeypatch) -> None:
    async def scenario():
        guard = browser_guard.BrowserCDPGuard(check_interval=0.005)
        guard.running = True
        restarts = 0

        async def failing_tabs():
            raise RuntimeError("no CDP")

        async def failing_start(**kwargs):
            nonlocal restarts
            restarts += 1
            return False

        monkeypatch.setattr(guard, "get_cdp_tabs", failing_tabs)
        monkeypatch.setattr(guard, "start", failing_start)

        task = asyncio.create_task(guard._monitor_loop())
        await asyncio.sleep(0.08)
        still_running = guard.running
        guard.running = False
        await asyncio.wait_for(task, timeout=1.0)
        return restarts, still_running, task.done()

    restarts, still_running, done = asyncio.run(scenario())
    assert still_running is True, "a failed start() must not clear self.running"
    assert restarts >= 2, "the monitor loop must keep retrying instead of returning"
    assert done is True


# ── C0553: --display is exported to child processes ────────────────────────


def test_main_exports_display_env() -> None:
    source = Path(browser_guard.__file__).read_text(encoding="utf-8")
    assert 'os.environ["DISPLAY"] = args.display' in source


# ── C1910: stop() from the event loop thread must not block the loop ───────


def test_stop_from_event_loop_thread_does_not_block() -> None:
    async def scenario():
        guard = browser_guard.BrowserCDPGuard()
        proc = _SyncProc()
        guard.ws_connections["ws://tab"] = _OpenWS()
        guard.browser_process = proc
        t0 = time.monotonic()
        guard.stop()
        return time.monotonic() - t0, proc

    elapsed, proc = asyncio.run(scenario())
    assert elapsed < 1.0, "stop() must not block the loop thread for the 5s timeout"
    assert proc.killed is True
    assert proc.waited is True, "the forced kill must still reap the child"
