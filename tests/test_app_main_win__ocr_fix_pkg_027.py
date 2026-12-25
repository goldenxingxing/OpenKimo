"""Regression tests for the OCR fix package pkg_027 (Windows tray app lifecycle)."""

from __future__ import annotations

import importlib
import sys
import threading
import time
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _load_main():
    """Import ``packaging.app_main_win.__main__`` without pystray/PIL installed."""
    if "pystray" not in sys.modules:
        stub = types.ModuleType("pystray")

        class _Icon:
            def __init__(self, *args: object, **kwargs: object) -> None:
                pass

        stub.Icon = _Icon  # type: ignore[attr-defined]
        stub.Menu = SimpleNamespace(SEPARATOR=None, Item=object)  # type: ignore[attr-defined]
        stub.MenuItem = object  # type: ignore[attr-defined]
        sys.modules["pystray"] = stub
    if "PIL" not in sys.modules:
        pil = types.ModuleType("PIL")
        image_mod = types.ModuleType("PIL.Image")
        image_mod.Image = object  # type: ignore[attr-defined]
        pil.Image = image_mod  # type: ignore[attr-defined]
        sys.modules["PIL"] = pil
        sys.modules["PIL.Image"] = image_mod
    return importlib.import_module("packaging.app_main_win.__main__")


main = _load_main()


class _FakeSupervisor:
    def __init__(self) -> None:
        self.state = main.ServerState.STOPPED
        self.port = 9999
        self.calls: list[str] = []
        self.shutdown_started = threading.Event()
        self.release_shutdown = threading.Event()

    def start(self) -> None:
        self.calls.append("start")

    def stop(self) -> None:
        self.calls.append("stop")

    def restart(self) -> None:
        self.calls.append("restart")

    def shutdown(self) -> None:
        self.calls.append("shutdown")
        self.shutdown_started.set()
        self.release_shutdown.wait(5)


class _FakeIcon:
    def __init__(self) -> None:
        self.stopped = threading.Event()
        self.order: list[str] = []

    def stop(self) -> None:
        self.stopped.set()


class _FakeProc:
    def __init__(self, rc: int = 0) -> None:
        self._rc = rc
        self.terminated = False
        self._done = threading.Event()

    def poll(self) -> int | None:
        return self._rc if self._done.is_set() else None

    def wait(self) -> int:
        self._done.set()
        return self._rc

    def terminate(self) -> None:
        self.terminated = True
        self._done.set()


def _make_app(tmp_path: Path) -> object:
    app = object.__new__(main.OpenKimoApp)
    bundled = tmp_path / "python" / "python.exe"
    bundled.parent.mkdir(parents=True, exist_ok=True)
    bundled.write_text("")
    app.paths = SimpleNamespace(
        env_file=tmp_path / ".env",
        bundled_python=bundled,
        install_root=tmp_path,
        app_support=tmp_path,
    )
    app.supervisor = _FakeSupervisor()
    app.icon = _FakeIcon()
    app._closing = threading.Event()
    app._quit_started = threading.Event()
    app._settings_lock = threading.Lock()
    app._settings_proc = None
    app._last_reason = None
    return app


def _wait_until(predicate, timeout: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


# --------------------------------------------------------------------------- #
# C0679: a failing _needs_setup() or supervisor.start() must not kill startup
# --------------------------------------------------------------------------- #


def test_startup_survives_env_read_failure(tmp_path, monkeypatch) -> None:
    app = _make_app(tmp_path)
    monkeypatch.setattr(main.userenv, "setup", lambda p: None)
    monkeypatch.setattr(main.seed_branding, "seed_if_needed", lambda p: None)

    def _boom() -> bool:
        raise PermissionError("locked .env")

    monkeypatch.setattr(app, "_needs_setup", _boom)

    app._startup()

    assert app.supervisor.calls == ["start"]


def test_startup_logs_and_survives_supervisor_start_failure(tmp_path, monkeypatch) -> None:
    app = _make_app(tmp_path)
    monkeypatch.setattr(main.userenv, "setup", lambda p: None)
    monkeypatch.setattr(main.seed_branding, "seed_if_needed", lambda p: None)
    monkeypatch.setattr(app, "_needs_setup", lambda: False)

    def _fail() -> None:
        raise FileNotFoundError("missing app layer python")

    monkeypatch.setattr(app.supervisor, "start", _fail)

    app._startup()  # must not propagate

    assert app.supervisor.calls == []


# --------------------------------------------------------------------------- #
# C1950: one Settings window, watcher bound to its own process
# --------------------------------------------------------------------------- #


def test_concurrent_settings_launch_spawns_a_single_window(tmp_path, monkeypatch) -> None:
    app = _make_app(tmp_path)
    spawns: list[int] = []
    first_spawn_started = threading.Event()
    release_first = threading.Event()

    class _LiveProc(_FakeProc):
        # A real Popen.wait() blocks until the child exits; the base fake
        # returns immediately, which lets the settings watcher mark the window
        # dead before the second _on_settings call checks poll() (flaky under
        # load).
        def wait(self) -> int:
            self._done.wait(5)
            return self._rc

    def _popen(*args: object, **kwargs: object) -> _FakeProc:
        spawns.append(1)
        if len(spawns) == 1:
            first_spawn_started.set()
            release_first.wait(5)
        return _LiveProc()

    monkeypatch.setattr(main.subprocess, "Popen", _popen)

    first = threading.Thread(target=app._on_settings, args=(None, None))
    first.start()
    assert first_spawn_started.wait(2)

    second = threading.Thread(target=app._on_settings, args=(None, None))
    second.start()
    time.sleep(0.1)
    release_first.set()
    first.join(2)
    second.join(2)

    assert len(spawns) == 1
    assert isinstance(app._settings_proc, _FakeProc)
    app._settings_proc.terminate()  # release the watcher thread


def test_watcher_uses_the_proc_it_was_given(tmp_path, monkeypatch) -> None:
    app = _make_app(tmp_path)
    stale = _FakeProc(rc=0)
    real = _FakeProc(rc=3)
    app._settings_proc = stale

    app._watch_settings(real)
    assert _wait_until(lambda: "restart" in app.supervisor.calls)
    assert stale.poll() is None  # untouched; only `real` was watched


# --------------------------------------------------------------------------- #
# C1951: quit closes the door and does not block the tray thread
# --------------------------------------------------------------------------- #


def test_quit_sets_closing_flag_and_runs_shutdown_off_the_ui_thread(tmp_path) -> None:
    app = _make_app(tmp_path)
    proc = _FakeProc()
    app._settings_proc = proc

    app._on_quit(None, None)

    assert app._closing.is_set()
    assert proc.terminated
    # shutdown is still blocked on the worker thread: _on_quit returned.
    assert app.supervisor.shutdown_started.wait(2)
    assert not app.icon.stopped.is_set()

    app.supervisor.release_shutdown.set()
    assert app.icon.stopped.wait(2)
    assert "shutdown" in app.supervisor.calls


def test_no_start_or_restart_after_quit(tmp_path) -> None:
    app = _make_app(tmp_path)
    app._closing.set()

    app._submit_supervisor("start")
    app._submit_supervisor("restart")
    app._run_supervisor("start")
    app._run_supervisor("restart")
    app._watch_settings(_FakeProc(rc=3))
    app._watch_settings(_FakeProc(rc=4))

    time.sleep(0.1)
    assert app.supervisor.calls == []


def test_second_quit_click_is_a_no_op(tmp_path) -> None:
    app = _make_app(tmp_path)
    app._on_quit(None, None)
    assert app.supervisor.shutdown_started.wait(2)
    app.supervisor.release_shutdown.set()

    app._on_quit(None, None)  # must not queue a second teardown

    time.sleep(0.05)
    assert app.supervisor.calls.count("shutdown") == 1
    assert app.icon.stopped.wait(2)


@pytest.mark.parametrize("action", ["stop", "start", "restart"])
def test_run_supervisor_swallows_errors(tmp_path, action: str) -> None:
    app = _make_app(tmp_path)

    def _fail() -> None:
        raise OSError("boom")

    setattr(app.supervisor, action, _fail)
    app._run_supervisor(action)  # must not propagate
