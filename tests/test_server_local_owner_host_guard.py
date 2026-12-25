"""Desktop local-owner mode must never bind a non-loopback host (C2112).

A desktop install has no login page: whoever reaches the port is the local
owner. A ``.env`` copied from a server deployment can still carry
``KIMO_WEB_HOST=0.0.0.0``; ``_build_env`` forces loopback back in and
``_spawn_locked`` refuses to start anything non-loopback unless a session token
(which disables local-owner auth in the server) is explicitly configured.
"""

from __future__ import annotations

import logging
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from packaging.app_main import server as srv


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


def _clean_desktop_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("KIMO_WEB_HOST", raising=False)
    monkeypatch.delenv("KIMO_WEB_SESSION_TOKEN", raising=False)
    monkeypatch.delenv("KIMO_WEB_LOCAL_OWNER", raising=False)
    monkeypatch.setattr(srv.userenv, "env_overlay", lambda _paths: {})


def _build_env_with(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    user_env: dict[str, str],
) -> dict[str, str]:
    _clean_desktop_env(monkeypatch)
    monkeypatch.setattr(srv.dotenv_io, "read_env", lambda _path: dict(user_env))
    return srv._build_env(_fake_paths(tmp_path))


def test_build_env_forces_loopback_when_dotenv_asks_for_a_network_bind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.ERROR, logger="packaging.app_main.server"):
        env = _build_env_with(
            tmp_path,
            monkeypatch,
            {"KIMO_WEB_LOCAL_OWNER": "1", "KIMO_WEB_HOST": "0.0.0.0"},
        )

    assert env["KIMO_WEB_HOST"] == "127.0.0.1"
    assert env["KIMO_WEB_LOCAL_OWNER"] == "1"
    assert "not loopback" in caplog.text


def test_build_env_forces_loopback_for_an_inherited_network_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Simulate the menu-bar app being launched from a shell that exported it.
    _clean_desktop_env(monkeypatch)
    monkeypatch.setenv("KIMO_WEB_HOST", "192.168.1.20")
    monkeypatch.setattr(srv.dotenv_io, "read_env", lambda _path: {})

    env = srv._build_env(_fake_paths(tmp_path))

    assert env["KIMO_WEB_HOST"] == "127.0.0.1"


def test_build_env_keeps_loopback_host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = _build_env_with(
        tmp_path, monkeypatch, {"KIMO_WEB_LOCAL_OWNER": "1", "KIMO_WEB_HOST": "localhost"}
    )

    assert env["KIMO_WEB_HOST"] == "localhost"


def test_build_env_allows_network_host_with_an_explicit_session_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A token disables local-owner auth in the server, so it is the escape hatch."""
    env = _build_env_with(
        tmp_path,
        monkeypatch,
        {
            "KIMO_WEB_LOCAL_OWNER": "1",
            "KIMO_WEB_HOST": "0.0.0.0",
            "KIMO_WEB_SESSION_TOKEN": "a-configured-token",
        },
    )

    assert env["KIMO_WEB_HOST"] == "0.0.0.0"


def _supervisor_for_spawn() -> tuple[srv.UvicornSupervisor, list[tuple[srv.ServerState, dict]]]:
    sup = object.__new__(srv.UvicornSupervisor)
    sup.paths = SimpleNamespace(logs=SimpleNamespace())
    sup._lock = threading.RLock()
    sup._state_lock = threading.Lock()
    sup._state = srv.ServerState.STOPPED
    sup._port = 5494
    sup._proc = None
    events: list[tuple[srv.ServerState, dict]] = []
    sup.on_state_change = lambda state, extra: events.append((state, extra))
    return sup, events


def test_spawn_refuses_a_non_loopback_local_owner_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Even if _build_env were bypassed, the spawn guard reports CRASHED."""
    sup, events = _supervisor_for_spawn()
    monkeypatch.setattr(
        srv,
        "_build_env",
        lambda _paths: {
            "KIMO_WEB_LOCAL_OWNER": "1",
            "KIMO_WEB_HOST": "0.0.0.0",
            "KIMO_WEB_PORT": "5494",
        },
    )
    spawned: list[object] = []
    monkeypatch.setattr(srv.subprocess, "Popen", lambda *a, **k: spawned.append(a))

    sup._spawn_locked()

    assert spawned == []
    assert sup._proc is None
    assert events and events[-1][0] is srv.ServerState.CRASHED
    assert events[-1][1]["reason"] == "non_loopback_host"
    assert events[-1][1]["host"] == "0.0.0.0"
