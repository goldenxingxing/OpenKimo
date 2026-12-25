"""Regression tests for OCR fix package pkg_005 (uvicorn supervisor)."""

from __future__ import annotations

import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from packaging.app_main import server as srv

ROOT = Path(__file__).resolve().parents[1]


class FakeProc:
    def __init__(self, rc: int | None = None) -> None:
        self._rc = rc
        self.pid = 4242

    def poll(self) -> int | None:
        return self._rc


def _supervisor() -> srv.UvicornSupervisor:
    s = object.__new__(srv.UvicornSupervisor)
    s._lock = threading.Lock()
    s._spawn_serial = threading.Lock()
    s._pending_plan = None
    s._proc = None
    s._explicit_stop = False
    s._restart_requested = False
    s._stop_supervisor = threading.Event()
    s._restart_attempts = 0
    s._state = srv.ServerState.RUNNING
    s._port = 5494
    s.spawns: list[int] = []
    s.states: list[srv.ServerState] = []
    # start() prepares outside _lock; the stub has no paths to build env from.
    s._prepare_spawn = lambda: None
    s._spawn_locked = lambda: s.spawns.append(1)
    s._set_state = lambda st, **kw: s.states.append(st)
    return s


def test_c0041_start_drops_a_dead_child_handle() -> None:
    sup = _supervisor()
    sup._proc = FakeProc(rc=1)

    sup.start()

    assert sup.spawns == [1]
    assert sup._proc is None


def test_c0667_invalid_ports_fall_back_to_the_default() -> None:
    assert srv._resolve_port({}) == 5494
    assert srv._resolve_port({"KIMO_WEB_PORT": "8080"}) == 8080
    assert srv._resolve_port({"KIMO_WEB_PORT": "65535"}) == 65535
    for bad in ("abc", "0", "-1", "70000", ""):
        assert srv._resolve_port({"KIMO_WEB_PORT": bad}) == 5494
    # an out-of-range port is "nothing listening", never an exception
    assert srv._port_is_listening(70000) is False


def _netstat_output() -> str:
    return (
        "  Proto  Local Address          Foreign Address        State           PID\n"
        "  TCP    127.0.0.1:5494         0.0.0.0:0              LISTENING       4242\n"
    )


def _install_windows_fakes(
    monkeypatch: pytest.MonkeyPatch, info: str, parent: str, killed: list[int]
) -> None:
    calls: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        joined = " ".join(cmd)
        if cmd[0] == "netstat":
            return SimpleNamespace(stdout=_netstat_output(), stderr="", returncode=0)
        if cmd[0] == "powershell":
            if "ParentProcessId" in joined and "CommandLine" in joined:
                return SimpleNamespace(stdout=info, stderr="", returncode=0)
            return SimpleNamespace(stdout=parent, stderr="", returncode=0)
        if cmd[0] == "taskkill":
            killed.append(int(cmd[2]))
            return SimpleNamespace(stdout="", stderr="", returncode=0)
        raise AssertionError(f"unexpected command {cmd!r}")

    monkeypatch.setattr(srv.subprocess, "run", fake_run)
    monkeypatch.setattr(srv, "_port_owner_pid", lambda port: None)


def test_c0668_windows_reaper_kills_an_orphan(monkeypatch: pytest.MonkeyPatch) -> None:
    killed: list[int] = []
    cmdline = (
        r"C:\Programs\OpenKimo\runtime\python\python.exe -m uvicorn kimo_cli.web.app:create_app"
    )
    _install_windows_fakes(monkeypatch, f"1\t{cmdline}", "", killed)

    srv._reap_orphan_listener_windows(5494)

    assert killed == [4242]


def test_c0668_windows_reaper_leaves_a_child_with_a_live_parent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    killed: list[int] = []
    cmdline = (
        r"C:\Programs\OpenKimo\runtime\python\python.exe -m uvicorn kimo_cli.web.app:create_app"
    )
    _install_windows_fakes(monkeypatch, f"999\t{cmdline}", "999", killed)

    srv._reap_orphan_listener_windows(5494)

    assert killed == []


def test_c0668_windows_reaper_needs_uvicorn_in_the_command_line(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    killed: list[int] = []
    _install_windows_fakes(monkeypatch, "1\tC:\\tools\\kimo_cli.web.app\\helper.exe", "", killed)

    srv._reap_orphan_listener_windows(5494)

    assert killed == []


def _fake_paths(tmp_path: Path) -> SimpleNamespace:
    return SimpleNamespace(
        app_name="OpenKimo",
        static_dir=tmp_path / "static",
        work_dir=tmp_path / "work",
        sessions_dir=tmp_path / "sessions",
        output_dir=tmp_path / "output",
        skill_dir=tmp_path / "skills",
        app_support=tmp_path,
        wiki_dir=tmp_path / "wiki",
        kimo_cli=tmp_path / "kimo_cli",
        env_file=tmp_path / ".env",
    )


def test_c0669_env_always_wins_on_local_owner_and_utf8_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PYTHONUTF8", "1")
    monkeypatch.setattr(srv.userenv, "env_overlay", lambda _paths: {})
    monkeypatch.setattr(
        srv.dotenv_io,
        "read_env",
        lambda _path: {"KIMO_WEB_LOCAL_OWNER": "0", "PYTHONUTF8": "1"},
    )

    env = srv._build_env(_fake_paths(tmp_path))

    assert env["KIMO_WEB_LOCAL_OWNER"] == "1"
    assert "PYTHONUTF8" not in env


def test_c0670_stop_publishes_stopped_while_holding_the_lock() -> None:
    sup = _supervisor()
    sup._terminate_locked = lambda: None
    locked: dict[str, bool] = {}

    def set_state(st, **kw):
        acquired = sup._lock.acquire(blocking=False)
        locked["held"] = not acquired
        if acquired:
            sup._lock.release()
        sup.states.append(st)

    sup._set_state = set_state

    sup.stop()

    assert locked["held"] is True, "STOPPED must be published inside the lock"
    assert sup.states[-1] is srv.ServerState.STOPPED


def test_c0671_watcher_death_terminates_the_child_under_the_lock() -> None:
    sup = _supervisor()
    child = FakeProc()
    sup._proc = child
    seen: list[object] = []

    def terminate() -> None:
        acquired = sup._lock.acquire(blocking=False)
        seen.append(("locked", not acquired))
        if acquired:
            sup._lock.release()
        sup._proc = None

    sup._terminate_locked = terminate

    def boom() -> None:
        raise FileNotFoundError("app_layer_python")

    sup._watch_forever = boom

    with pytest.raises(FileNotFoundError):
        sup._watch_loop()

    assert seen == [("locked", True)]
    assert sup._proc is None
    assert sup.states[-1] is srv.ServerState.CRASHED


def test_c0671_a_failing_terminate_still_marks_crashed() -> None:
    sup = _supervisor()
    sup._proc = FakeProc()

    def terminate() -> None:
        raise OSError("cannot signal")

    sup._terminate_locked = terminate

    def boom() -> None:
        raise RuntimeError("watcher exploded")

    sup._watch_forever = boom

    with pytest.raises(RuntimeError):
        sup._watch_loop()

    assert sup._proc is None
    assert sup.states[-1] is srv.ServerState.CRASHED


def test_c1943_health_timeout_claims_the_child_under_one_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sup = _supervisor()
    sup._state = srv.ServerState.STARTING
    sup._healthcheck_deadline = 0.0
    sup._proc = FakeProc()
    claimed: dict[str, bool] = {}

    def terminate() -> None:
        acquired = sup._lock.acquire(blocking=False)
        claimed["under_lock"] = not acquired
        if acquired:
            sup._lock.release()
        sup._proc = None

    sup._terminate_locked = terminate

    def respawn() -> None:
        sup.spawns.append(1)
        sup._stop_supervisor.set()

    sup._respawn = respawn
    monkeypatch.setattr(srv, "_check_health", lambda *a, **k: False)
    monkeypatch.setattr(srv.time, "sleep", lambda *_: None)

    sup._watch_forever()

    assert claimed["under_lock"] is True
    assert sup.spawns == [1], "a timed-out child still goes through the crash path"
    assert sup._restart_attempts == 1


def test_c1944_clean_exit_is_a_stop_not_a_crash() -> None:
    for rc in (0, -15, 143):
        sup = _supervisor()
        sup._proc = FakeProc(rc=rc)

        sup._handle_exit(rc=rc, proc=sup._proc)

        assert sup.spawns == [], f"rc={rc} must not respawn"
        assert sup.states[-1] is srv.ServerState.STOPPED


def test_c1944_requested_restart_still_respawns() -> None:
    sup = _supervisor()
    sup._proc = FakeProc()
    sup._send_graceful_signal = lambda proc: None

    sup.request_restart_via_exit_code()
    sup._proc = FakeProc(rc=0)
    sup._handle_exit(rc=0, proc=sup._proc)

    assert sup.spawns == [1]
    assert sup._restart_attempts == 0
