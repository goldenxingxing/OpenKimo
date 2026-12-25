"""C2103: the sandbox cannot choose its own owner by rewriting state.json.

``session_dir`` is bind-mounted read-write into the worker container, so a
worker can edit ``state.json``. The owner that picks the ``users/<owner>/memory``
mount and ``KIMO_USER_ID`` must therefore come from a gateway-only record that
is never mounted into the container.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID, uuid4

import pytest

from kimo_cli.memory import ANONYMOUS_USER_SENTINEL
from kimo_cli.web.api import sessions as sessions_api
from kimo_cli.web.api.sessions import CreateSessionRequest
from kimo_cli.web.runner import container as container_mod
from kimo_cli.web.runner.container import ContainerSessionProcess, _read_session_security_context
from kimo_cli.web.session_owner import read_session_owner, write_session_owner


class _FakeLogger:
    def __init__(self) -> None:
        self.warnings: list[str] = []

    def info(self, message: str, **kwargs: Any) -> None:
        pass

    def debug(self, message: str, **kwargs: Any) -> None:
        pass

    def warning(self, message: str, **kwargs: Any) -> None:
        self.warnings.append(message.format(**kwargs))


def _configure_share(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> tuple[Path, Path]:
    share = tmp_path / "gateway-share"
    host_share = tmp_path / "host-share"
    share.mkdir()
    host_share.mkdir()
    monkeypatch.setenv("KIMO_SHARE_DIR", str(share))
    monkeypatch.setenv("KIMO_SESSION_DATA_DIR", str(host_share))
    return share, host_share


def _write_session(
    share: Path,
    host_share: Path,
    session_id: UUID,
    *,
    state_owner: str | None,
    authoritative_owner: str | None | object = ...,
) -> Path:
    """Create a session dir; by default the authoritative owner matches state."""
    relative = Path("sessions") / "work" / str(session_id)
    session_dir = share / relative
    session_dir.mkdir(parents=True)
    (host_share / relative).mkdir(parents=True)
    state = json.dumps({"owner_id": state_owner})
    (session_dir / "state.json").write_text(state, encoding="utf-8")
    (host_share / relative / "state.json").write_text(state, encoding="utf-8")
    if authoritative_owner is ...:
        write_session_owner(share, session_id, state_owner)
    elif authoritative_owner is not None:
        write_session_owner(share, session_id, cast(str, authoritative_owner))
    return session_dir


def _volumes(cmd: list[str]) -> list[str]:
    return [cmd[index + 1] for index, arg in enumerate(cmd) if arg == "-v"]


def test_tampered_state_owner_cannot_change_memory_mount_or_user_id(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    share, host_share = _configure_share(monkeypatch, tmp_path)
    session_id = uuid4()
    session_dir = _write_session(
        share, host_share, session_id, state_owner="alice", authoritative_owner="alice"
    )
    # The worker rewrites the sandbox-writable state.json to claim bob.
    (session_dir / "state.json").write_text(json.dumps({"owner_id": "bob"}), encoding="utf-8")
    fake_logger = _FakeLogger()
    monkeypatch.setattr(container_mod, "logger", fake_logger)

    cmd, env = ContainerSessionProcess(session_id)._build_docker_launch()  # noqa: SLF001

    volumes = _volumes(cmd)
    alice_memory = Path("users") / "alice" / "memory"
    bob_memory = Path("users") / "bob" / "memory"
    assert f"{host_share / alice_memory}:{share / alice_memory}" in volumes
    assert str(bob_memory) not in repr(volumes)
    assert env["KIMO_USER_ID"] == "alice"
    assert any("disagrees with authoritative owner" in w for w in fake_logger.warnings)


def test_legacy_session_without_authoritative_record_falls_back_to_anonymous(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    share, host_share = _configure_share(monkeypatch, tmp_path)
    session_id = uuid4()
    session_dir = _write_session(
        share, host_share, session_id, state_owner="alice", authoritative_owner=None
    )
    assert session_dir.exists()
    fake_logger = _FakeLogger()
    monkeypatch.setattr(container_mod, "logger", fake_logger)

    ctx = _read_session_security_context(session_id)
    cmd, env = ContainerSessionProcess(session_id)._build_docker_launch()  # noqa: SLF001

    assert ctx.owner_id is None
    assert env["KIMO_USER_ID"] == ANONYMOUS_USER_SENTINEL
    anonymous_memory = Path("users") / ANONYMOUS_USER_SENTINEL / "memory"
    assert f"{host_share / anonymous_memory}:{share / anonymous_memory}" in _volumes(cmd)
    assert "alice" not in repr(_volumes(cmd))
    assert any("no authoritative owner record" in w for w in fake_logger.warnings)


def test_matching_authoritative_owner_keeps_normal_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    share, host_share = _configure_share(monkeypatch, tmp_path)
    session_id = uuid4()
    _write_session(share, host_share, session_id, state_owner="alice", authoritative_owner="alice")
    fake_logger = _FakeLogger()
    monkeypatch.setattr(container_mod, "logger", fake_logger)

    ctx = _read_session_security_context(session_id)
    cmd, env = ContainerSessionProcess(session_id)._build_docker_launch()  # noqa: SLF001

    assert ctx.owner_id == "alice"
    assert env["KIMO_USER_ID"] == "alice"
    alice_memory = Path("users") / "alice" / "memory"
    assert f"{host_share / alice_memory}:{share / alice_memory}" in _volumes(cmd)
    assert fake_logger.warnings == []
    # The authoritative index is never exposed to the sandbox.
    assert "session-owners" not in repr(_volumes(cmd))


def test_anonymous_authoritative_record_ignores_tampered_state_owner(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    share, host_share = _configure_share(monkeypatch, tmp_path)
    session_id = uuid4()
    _write_session(share, host_share, session_id, state_owner="bob", authoritative_owner=None)
    # Even an explicit anonymous record must exist for the session to be known
    # as anonymous; without it the session is legacy and treated the same way.
    write_session_owner(share, session_id, None)
    assert read_session_owner(share, session_id) is not None

    ctx = _read_session_security_context(session_id)
    cmd, env = ContainerSessionProcess(session_id)._build_docker_launch()  # noqa: SLF001

    assert ctx.owner_id is None
    assert env["KIMO_USER_ID"] == ANONYMOUS_USER_SENTINEL
    assert "bob" not in repr(_volumes(cmd))


# ---------------------------------------------------------------- sessions.py


@pytest.fixture
def isolated_share(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    share_dir = tmp_path / "share"
    share_dir.mkdir()
    monkeypatch.setenv("KIMO_SHARE_DIR", str(share_dir))
    monkeypatch.delenv("KIMO_SESSION_DATA_DIR", raising=False)

    def _get_share_dir() -> Path:
        share_dir.mkdir(parents=True, exist_ok=True)
        return share_dir

    monkeypatch.setattr("kimo_cli.share.get_share_dir", _get_share_dir)
    monkeypatch.setattr("kimo_cli.metadata.get_share_dir", _get_share_dir)
    monkeypatch.setattr(sessions_api, "get_share_dir", _get_share_dir)
    return share_dir


def _request() -> Any:
    return cast("Any", SimpleNamespace(cookies={}, headers={}))


@pytest.mark.anyio
async def test_create_session_writes_gateway_authoritative_owner(
    monkeypatch: pytest.MonkeyPatch, isolated_share: Path, tmp_path: Path
) -> None:
    allowed = tmp_path / "allowed"
    work_dir = allowed / "project"
    work_dir.mkdir(parents=True)
    monkeypatch.setenv("KIMO_WEB_ALLOWED_WORK_DIRS", str(allowed))
    monkeypatch.setattr(
        "kimo_cli.web.user_auth.get_current_user",
        lambda _request: {"id": "user-1", "role": "user"},
    )

    result = await sessions_api.create_session(
        _request(), CreateSessionRequest(work_dir=str(work_dir))
    )

    session_id = result.session_id
    record = read_session_owner(isolated_share, session_id)
    assert record is not None
    assert record.owner_id == "user-1"
    assert result.session_dir is not None

    # A container-side rewrite of state.json still resolves to the creator.
    state_file = Path(result.session_dir) / "state.json"
    state_file.write_text(json.dumps({"owner_id": "victim"}), encoding="utf-8")
    ctx = _read_session_security_context(session_id)
    assert ctx.owner_id == "user-1"


@pytest.mark.anyio
async def test_create_anonymous_session_records_explicit_anonymous_owner(
    monkeypatch: pytest.MonkeyPatch, isolated_share: Path, tmp_path: Path
) -> None:
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    monkeypatch.setattr("kimo_cli.web.user_auth.get_current_user", lambda _request: None)

    result = await sessions_api.create_session(
        _request(), CreateSessionRequest(work_dir=str(work_dir))
    )

    record = read_session_owner(isolated_share, result.session_id)
    assert record is not None
    assert record.owner_id is None
