"""Regression tests for container.py items of OCR fix package pkg_001.

Covers: C1280 (container share root / explicit KIMO_SHARE_DIR), C1281
(per-generation expected-exit), C2106 (start cancels the previous read loop)
and C2224 (session lookup in <work_dir>/session-data).
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest


def _share(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, work_dir: Path | None = None
) -> Path:
    share = tmp_path / "share"
    share.mkdir()
    monkeypatch.setenv("KIMO_SHARE_DIR", str(share))
    monkeypatch.delenv("KIMO_SESSION_DATA_DIR", raising=False)
    if work_dir is not None:
        (share / "kimo.json").write_text(
            json.dumps({"work_dirs": [{"path": str(work_dir), "kaos": "local"}]}),
            encoding="utf-8",
        )
    return share


# ------------------------------------------------------------------- C2224


def test_c2224_session_in_work_dir_session_data_is_found(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kimo_cli.web.runner.container import _read_session_security_context
    from kimo_cli.web.session_owner import write_session_owner

    work_dir = tmp_path / "work"
    session_id = uuid4()
    session_dir = work_dir / "session-data" / str(session_id)
    session_dir.mkdir(parents=True)
    (session_dir / "state.json").write_text(json.dumps({"owner_id": "u1"}), encoding="utf-8")
    share = _share(tmp_path, monkeypatch, work_dir=work_dir)
    write_session_owner(share, session_id, "u1")

    ctx = _read_session_security_context(session_id)

    assert ctx.session_dir == session_dir
    assert ctx.owner_id == "u1"


def test_c2224_unknown_session_stays_anonymous(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kimo_cli.web.runner.container import _read_session_security_context

    _share(tmp_path, monkeypatch, work_dir=tmp_path / "empty-work")

    ctx = _read_session_security_context(uuid4())

    assert ctx.session_dir is None
    assert ctx.owner_id is None


# ------------------------------------------------------------------- C1280


def test_c1280_container_share_root_env_matches_mounts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kimo_cli.web.runner import container as container_mod
    from kimo_cli.web.runner.container import ContainerSessionProcess

    share = _share(tmp_path, monkeypatch)
    monkeypatch.delenv("KIMO_SHARE_DIR", raising=False)
    monkeypatch.setattr(container_mod, "get_share_dir", lambda: share)
    (share / "kimo.json").write_text("{}", encoding="utf-8")

    proc = ContainerSessionProcess(uuid4())
    proc._container_name = "kimo-session-x"  # noqa: SLF001
    cmd, env = proc._build_docker_launch()  # noqa: SLF001

    # Explicitly forwarded so the sandbox does not fall back to ~/.kimo.
    assert "KIMO_SHARE_DIR" in cmd
    assert env["KIMO_SHARE_DIR"] == "/data/sessions"
    mounts = [cmd[i + 1] for i, arg in enumerate(cmd) if arg == "-v"]
    assert any(m.endswith(":/data/sessions/kimo.json:ro") for m in mounts)
    assert any(str(share) in m.split(":")[0] and "users/" in m for m in mounts)


# ------------------------------------------------------------------- C1281


@pytest.mark.asyncio
async def test_c1281_other_generations_stop_does_not_suppress_cleanup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from kimo_cli.web.runner.container import ContainerSessionProcess
    from kimo_cli.web.runner.process import SessionProcess

    proc = ContainerSessionProcess(uuid4())
    proc._expected_exit_containers.add("kimo-session-new")  # noqa: SLF001
    docker = AsyncMock()
    docker.wait = AsyncMock(return_value=0)
    create_exec = AsyncMock(return_value=docker)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", create_exec)

    async def finish(_self: Any) -> None:
        return

    monkeypatch.setattr(SessionProcess, "_read_loop", finish)

    await proc._read_loop("kimo-session-old")  # noqa: SLF001

    names = [call.args for call in create_exec.await_args_list]
    assert names == [
        ("docker", "stop", "--time", "5", "kimo-session-old"),
        ("docker", "rm", "--force", "kimo-session-old"),
    ]


@pytest.mark.asyncio
async def test_c1281_own_generation_stop_is_honoured(monkeypatch: pytest.MonkeyPatch) -> None:
    from kimo_cli.web.runner.container import ContainerSessionProcess
    from kimo_cli.web.runner.process import SessionProcess

    proc = ContainerSessionProcess(uuid4())
    proc._expected_exit_containers.add("kimo-session-old")  # noqa: SLF001
    create_exec = AsyncMock()
    monkeypatch.setattr(asyncio, "create_subprocess_exec", create_exec)

    async def finish(_self: Any) -> None:
        return

    monkeypatch.setattr(SessionProcess, "_read_loop", finish)

    await proc._read_loop("kimo-session-old")  # noqa: SLF001

    assert create_exec.await_count == 0


# ------------------------------------------------------------------- C2106


@pytest.mark.asyncio
async def test_c2106_start_cancels_previous_read_task(monkeypatch: pytest.MonkeyPatch) -> None:
    from kimo_cli.web.runner.container import ContainerSessionProcess

    proc = ContainerSessionProcess(uuid4())
    old_task = asyncio.create_task(asyncio.sleep(60))
    proc._read_task = old_task  # noqa: SLF001
    proc._process = None  # noqa: SLF001 - previous docker CLI already exited

    new_process = AsyncMock()

    async def fake_exec(*args: Any, **kwargs: Any) -> Any:
        return new_process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(
        ContainerSessionProcess,
        "_build_docker_launch",
        lambda self: (["docker", "run", "-i", "--rm", "img"], {}),
    )
    monkeypatch.setattr(ContainerSessionProcess, "_replay_initialize", AsyncMock())
    monkeypatch.setattr(ContainerSessionProcess, "_emit_status", AsyncMock())

    await proc.start()

    assert old_task.cancelled() or old_task.done()
    assert proc._read_task is not old_task  # noqa: SLF001
    # Do not leave the new read task pending.
    proc._read_task.cancel()  # noqa: SLF001
    with pytest.raises(asyncio.CancelledError):
        await proc._read_task  # noqa: SLF001
