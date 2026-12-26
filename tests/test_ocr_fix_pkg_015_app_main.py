"""Regression tests for OCR fix package pkg_015 (menu-bar app items).

Covers: C0648, C0649, C0650, C0651, C0652, C1932, C1933, C1934, C1935.
"""

from __future__ import annotations

import logging
import os
import signal
import sys
import threading
import time
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "packaging") not in sys.path:
    sys.path.insert(0, str(ROOT / "packaging"))


if "rumps" not in sys.modules:
    # rumps is a macOS-only menu-bar binding and is not installed in the test
    # venv; the module under test only touches it at UI boundaries.
    _rumps = types.ModuleType("rumps")

    class _MenuStub:
        def __init__(self, *args, **kwargs) -> None:
            pass

    _rumps.App = _MenuStub
    _rumps.MenuItem = _MenuStub
    _rumps.Window = _MenuStub
    _rumps.alert = lambda *args, **kwargs: None
    _rumps.notification = lambda *args, **kwargs: None
    _rumps.quit_application = lambda: None
    _rumps.events = types.SimpleNamespace(
        before_quit=types.SimpleNamespace(register=lambda fn: None)
    )
    sys.modules["rumps"] = _rumps

import app_main.__main__ as app_mod  # noqa: E402


class _MenuHandle:
    def __init__(self) -> None:
        self.enabled: list[bool] = []

    def setEnabled_(self, value: bool) -> None:  # noqa: N802 - ObjC selector
        self.enabled.append(bool(value))


class _Item:
    def __init__(self) -> None:
        self._menuitem = _MenuHandle()

    @property
    def enabled(self) -> list[bool]:
        return self._menuitem.enabled


class _Sup:
    """Records lifecycle calls instead of touching a real child process."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.state = app_mod.ServerState.STOPPED

    def start(self) -> None:
        self.calls.append("start")

    def stop(self) -> None:
        self.calls.append("stop")

    def restart(self) -> None:
        self.calls.append("restart")

    def shutdown(self) -> None:
        self.calls.append("shutdown")


def _app() -> app_mod.OpenKimoApp:
    app = object.__new__(app_mod.OpenKimoApp)
    app.supervisor = _Sup()
    app._env_ready = threading.Event()
    app._quitting = threading.Event()
    app._quit_started = threading.Event()
    app._stop_requested = threading.Event()
    app._overlay_on_server_path = True
    app.toggle_item = _Item()
    app.restart_item = _Item()
    app.install_item = _Item()
    app.paths = types.SimpleNamespace(
        app_name="OpenKimo",
        bundled_python=Path("/usr/bin/false"),
        pip_log=Path("/dev/null"),
        logs=Path("/tmp"),
    )
    return app


@pytest.fixture(autouse=True)
def _no_overlay_probe(monkeypatch):
    # The overlay probe stats the bundled runtime, which only exists in a
    # packaged app; the behaviour under test does not depend on its answer.
    monkeypatch.setattr(app_mod.userenv, "user_site_packages", lambda paths: [])


@pytest.fixture
def quiet_logging():
    root = logging.getLogger()
    saved = list(root.handlers)
    saved_level = root.level
    yield
    root.handlers[:] = saved
    root.setLevel(saved_level)


# ---------------------------------------------------------------------------
# C0648: one install at a time, Install item disabled while it runs
# ---------------------------------------------------------------------------


class _Resp:
    clicked = True
    text = "requests"


def test_c0648_second_install_is_refused_while_one_runs(monkeypatch):
    app = _app()
    app._env_ready.set()
    alerts: list[tuple] = []
    started: list = []

    class _FakeThread:
        def __init__(self, target=None, args=(), **kwargs) -> None:
            started.append((target, args))

        def start(self) -> None:
            pass

    monkeypatch.setattr(
        app_mod.rumps, "Window", lambda **kwargs: types.SimpleNamespace(run=lambda: _Resp())
    )
    monkeypatch.setattr(app_mod.rumps, "alert", lambda *a, **k: alerts.append((a, k)))
    monkeypatch.setattr(app_mod.threading, "Thread", _FakeThread)

    assert app_mod._INSTALL_LOCK.acquire(blocking=False)
    try:
        app._on_install_pkg(None)
        assert started == []
        assert alerts and "already running" in alerts[0][0][1]
    finally:
        app_mod._INSTALL_LOCK.release()

    app._on_install_pkg(None)
    assert len(started) == 1
    assert started[0][1] == (["requests"],)
    assert app.install_item.enabled[-1] is False, "Install item must be disabled while running"
    # The fake thread never ran the installer; release the lock for other tests.
    app_mod._INSTALL_LOCK.release()


# ---------------------------------------------------------------------------
# C0649: a first install restart the server instead of promising availability
# ---------------------------------------------------------------------------


class _FakeProc:
    def __init__(self, rc: int = 0, on_wait=None, seen=None) -> None:
        self._rc = rc
        self._on_wait = on_wait
        self.pid = 999999

    def wait(self, timeout=None) -> int:
        if self._on_wait is not None:
            self._on_wait()
        return self._rc

    def poll(self):
        return self._rc

    def terminate(self) -> None:
        pass

    def kill(self) -> None:
        pass


def _wire_install(monkeypatch, app, rc: int = 0):
    notes: list[tuple] = []
    spawned: dict = {}
    submitted: list[str] = []

    def fake_popen(cmd, **kwargs):
        spawned["cmd"] = cmd
        spawned["env"] = kwargs.get("env")
        proc = _FakeProc(rc)
        spawned["proc"] = proc
        return proc

    monkeypatch.setattr(app_mod.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(app_mod.userenv, "env_overlay", lambda paths: {})
    monkeypatch.setattr(app_mod.rumps, "notification", lambda *a, **k: notes.append((a, k)))
    monkeypatch.setattr(app_mod.rumps, "alert", lambda *a, **k: notes.append((a, k)))
    app._submit_lifecycle = lambda action: submitted.append(action)
    return notes, spawned, submitted


def test_c0649_first_install_restarts_the_server(monkeypatch, tmp_path, quiet_logging):
    app = _app()
    app.paths.pip_log = tmp_path / "pip.log"
    app._overlay_on_server_path = False
    notes, _spawned, submitted = _wire_install(monkeypatch, app)

    app._install(["requests"])

    assert submitted == ["restart"]
    assert "restarting the server" in notes[-1][0][2]


def test_c0649_later_install_needs_no_restart(monkeypatch, tmp_path, quiet_logging):
    app = _app()
    app.paths.pip_log = tmp_path / "pip.log"
    app._overlay_on_server_path = True
    notes, _spawned, submitted = _wire_install(monkeypatch, app)

    app._install(["requests"])

    assert submitted == []
    assert "no restart needed" in notes[-1][0][2]


# ---------------------------------------------------------------------------
# C0650: lifecycle actions are serialised; a queued stop cancels a restart
# ---------------------------------------------------------------------------


def test_c0650_lifecycle_runs_actions_in_order_on_one_thread():
    ran: list[tuple[str, str]] = []
    names: set[str] = set()
    done = threading.Event()

    def run(action: str) -> None:
        names.add(threading.current_thread().name)
        ran.append((action, threading.current_thread().name))
        if action == "restart":
            done.set()

    lifecycle = app_mod._ServerLifecycle(run)
    lifecycle.submit("start")
    lifecycle.submit("restart")
    lifecycle.submit("stop")
    assert done.wait(3)
    time.sleep(0.1)
    assert [a for a, _ in ran] == ["start", "restart", "stop"]
    assert len(names) == 1


def test_c0650_queued_stop_cancels_a_restart_spawn():
    app = _app()
    app._stop_requested.set()
    app._run_lifecycle("restart")
    assert app.supervisor.calls == ["stop"], "a stop requested meanwhile must win"


def test_c0650_toggle_and_restart_go_through_the_queue():
    app = _app()
    submitted: list[str] = []
    app._lifecycle = types.SimpleNamespace(submit=lambda action: submitted.append(action))

    app._on_restart(None)
    app.supervisor.state = app_mod.ServerState.RUNNING
    app._on_toggle(None)
    app.supervisor.state = app_mod.ServerState.STOPPED
    app._on_toggle(None)

    assert submitted == ["restart", "stop", "start"]
    assert app._stop_requested.is_set() is False


# ---------------------------------------------------------------------------
# C0651: quitting blocks start/restart and deduplicates the quit itself
# ---------------------------------------------------------------------------


def test_c0651_quit_guard_blocks_later_starts(monkeypatch):
    app = _app()
    threads: list = []

    class _FakeThread:
        def __init__(self, target=None, args=(), **kwargs) -> None:
            threads.append(target)

        def start(self) -> None:
            pass

    monkeypatch.setattr(app_mod.threading, "Thread", _FakeThread)

    app._on_quit(None)
    assert app._quitting.is_set()
    assert len(threads) == 1
    assert app.toggle_item.enabled[-1] is False
    assert app.restart_item.enabled[-1] is False
    assert app.install_item.enabled[-1] is False

    app._on_quit(None)
    assert len(threads) == 1, "a second Quit click must not queue another teardown"

    app._submit_lifecycle("start")
    app._submit_lifecycle("restart")
    submitted = app._lifecycle._queue.qsize() if hasattr(app, "_lifecycle") else 0
    assert submitted == 0
    app._run_lifecycle("start")
    app._run_lifecycle("restart")
    assert app.supervisor.calls == [], "nothing may start a server after quit"


# ---------------------------------------------------------------------------
# C0652: logging exists before ensure_dirs(), and its failure is surfaced
# ---------------------------------------------------------------------------


def test_c0652_ensure_dirs_failure_is_logged_and_alerted(monkeypatch, tmp_path, quiet_logging):
    logs = tmp_path / "Logs" / "OpenKimo"
    monkeypatch.setattr(
        app_mod.paths_mod,
        "app_paths",
        lambda: types.SimpleNamespace(logs=logs, app_name="OpenKimo"),
    )

    def boom():
        raise PermissionError("operation not permitted")

    monkeypatch.setattr(app_mod.paths_mod, "ensure_dirs", boom)
    alerts: list[tuple] = []
    monkeypatch.setattr(app_mod.rumps, "alert", lambda *a, **k: alerts.append((a, k)))

    assert app_mod.main() == 1
    assert alerts, "the failure must be surfaced to the user"
    file_handlers = [h for h in logging.getLogger().handlers if isinstance(h, logging.FileHandler)]
    assert file_handlers, "menubar.log must be configured before ensure_dirs() runs"
    assert Path(file_handlers[0].baseFilename) == logs / "menubar.log"


# ---------------------------------------------------------------------------
# C1932: --user is explicit, and inherited pip overrides are stripped
# ---------------------------------------------------------------------------


def test_c1932_install_passes_user_and_strips_env_overrides(monkeypatch, tmp_path, quiet_logging):
    app = _app()
    app.paths.pip_log = tmp_path / "pip.log"
    monkeypatch.setenv("PIP_USER", "0")
    monkeypatch.setenv("PIP_TARGET", str(tmp_path / "elsewhere"))
    monkeypatch.setenv("PIP_PREFIX", str(tmp_path / "prefix"))
    _notes, spawned, _submitted = _wire_install(monkeypatch, app)

    app._install(["requests"])

    cmd = spawned["cmd"]
    assert cmd[cmd.index("install") + 1] == "--user"
    env = spawned["env"]
    assert "PIP_USER" not in env
    assert "PIP_TARGET" not in env
    assert "PIP_PREFIX" not in env


def test_c1932_install_refused_until_userenv_setup_finished(monkeypatch):
    app = _app()  # _env_ready deliberately unset
    alerts: list[tuple] = []
    monkeypatch.setattr(app_mod.rumps, "alert", lambda *a, **k: alerts.append((a, k)))
    app._on_install_pkg(None)
    assert alerts and "preparing" in alerts[0][0][1].lower()


# ---------------------------------------------------------------------------
# C1933: the pip child is tracked and terminated on quit
# ---------------------------------------------------------------------------


def test_c1933_install_child_is_tracked_while_running(monkeypatch, tmp_path, quiet_logging):
    app = _app()
    app.paths.pip_log = tmp_path / "pip.log"
    seen: list[bool] = []
    holder: dict = {}

    def make_popen(cmd, **kwargs):
        proc = _FakeProc(0, on_wait=lambda: seen.append(proc in app_mod._PIP_PROCS))
        holder["proc"] = proc
        return proc

    monkeypatch.setattr(app_mod.subprocess, "Popen", make_popen)
    monkeypatch.setattr(app_mod.userenv, "env_overlay", lambda paths: {})
    monkeypatch.setattr(app_mod.rumps, "notification", lambda *a, **k: None)
    app._submit_lifecycle = lambda action: None

    app._install(["requests"])

    assert seen == [True], "the child must be registered while it runs"
    assert holder["proc"] not in app_mod._PIP_PROCS


def test_c1933_quit_terminates_running_installs():
    calls: list[str] = []

    class _Proc:
        pid = 12345

        def poll(self):
            return None

        def wait(self, timeout=None):
            calls.append("wait")
            return 0

        def terminate(self):
            calls.append("terminate")

    proc = _Proc()
    with app_mod._PIP_PROCS_LOCK:
        app_mod._PIP_PROCS.add(proc)
    try:
        app_mod._terminate_pip_children()
    finally:
        with app_mod._PIP_PROCS_LOCK:
            app_mod._PIP_PROCS.discard(proc)
    assert calls and calls[-1] == "wait"
    assert set() == app_mod._PIP_PROCS


# ---------------------------------------------------------------------------
# C1934: credentials are redacted before logging and notifications
# ---------------------------------------------------------------------------


def test_c1934_redacts_url_userinfo_and_secret_options():
    args = [
        "--index-url",
        "https://user:token@example.com/simple",
        "git+https://ghp_secret@github.com/org/repo.git",
        "--password=hunter2",
        "--token",
        "s3cr3t",
        "requests",
    ]
    redacted = app_mod._redact_args(args)
    for secret in ("token@", "ghp_secret", "hunter2", "s3cr3t"):
        assert secret not in redacted
    assert "https://***@example.com/simple" in redacted
    assert "git+https://***@github.com/org/repo.git" in redacted
    assert "requests" in redacted


def test_c1934_install_log_and_notification_are_redacted(monkeypatch, tmp_path, caplog):
    app = _app()
    app.paths.pip_log = tmp_path / "pip.log"
    notes, _spawned, _submitted = _wire_install(monkeypatch, app)
    logger = logging.getLogger("app_main.__main__")
    logger.addHandler(caplog.handler)
    try:
        with caplog.at_level(logging.INFO, logger=logger.name):
            app._install(["--index-url", "https://user:token@example.com/simple", "requests"])
    finally:
        logger.removeHandler(caplog.handler)
    assert "token" not in caplog.text
    assert "token" not in notes[-1][0][2]


# ---------------------------------------------------------------------------
# C1935: the SIGTERM handler only signals; teardown runs off the main thread
# ---------------------------------------------------------------------------


def test_c1935_sigterm_handler_does_not_run_teardown_inline(monkeypatch):
    old_handler = signal.getsignal(signal.SIGTERM)
    exit_codes: list[int] = []
    shutdown: list[tuple[int, str]] = []
    finished = threading.Event()

    def fake_exit(code: int) -> None:
        exit_codes.append(code)
        finished.set()

    monkeypatch.setattr(os, "_exit", fake_exit)

    def do_shutdown() -> None:
        shutdown.append((threading.get_ident(), threading.current_thread().name))

    try:
        app_mod._install_sigterm_backstop(do_shutdown)
        handler = signal.getsignal(signal.SIGTERM)

        returned = threading.Event()

        def fire() -> None:
            handler(signal.SIGTERM, None)
            returned.set()

        t = threading.Thread(target=fire, name="signal-sender", daemon=True)
        t.start()
        assert returned.wait(1.0), "the handler must not block on teardown"
        assert finished.wait(2.0), "the watchdog must still complete the shutdown"
    finally:
        signal.signal(signal.SIGTERM, old_handler)

    assert exit_codes == [128 + signal.SIGTERM]
    assert shutdown and shutdown[0][1] == "kimo-sigterm"
    assert shutdown[0][0] != threading.get_ident()
    assert shutdown[0][1] != "signal-sender"


def test_c1935_sigterm_watchdog_waits_for_a_signal(monkeypatch):
    old_handler = signal.getsignal(signal.SIGTERM)
    exit_codes: list[int] = []
    shutdown: list[tuple[int, str]] = []

    def fake_exit(code: int) -> None:
        exit_codes.append(code)

    monkeypatch.setattr(os, "_exit", fake_exit)
    try:
        app_mod._install_sigterm_backstop(
            lambda: shutdown.append((threading.get_ident(), threading.current_thread().name))
        )
        # Give the watchdog time to run. It must stay blocked on the pipe,
        # not treat an empty non-blocking read as a SIGTERM.
        threading.Event().wait(0.3)
    finally:
        signal.signal(signal.SIGTERM, old_handler)

    assert shutdown == []
    assert exit_codes == []
