"""Regression tests for F17 fixes (slash, hooks, fs_checkpoint, git_context)."""

from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from kaos import reset_current_kaos, set_current_kaos
from kaos.local import LocalKaos
from kaos.path import KaosPath
from kosong.message import Message

import kimo_cli.hooks.runner as hook_runner
from kimo_cli.hooks.engine import _cancel_and_reap
from kimo_cli.soul import slash
from kimo_cli.soul.fs_checkpoint import FsCheckpointer
from kimo_cli.subagents.git_context import collect_git_context


@pytest.mark.asyncio
async def test_init_handles_none_agents_md(monkeypatch: pytest.MonkeyPatch) -> None:
    appended: list[Message] = []

    class _FakeContext:
        async def append_message(self, msg: Message) -> None:
            appended.append(msg)

    class _FakeTmpSoul:
        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            pass

        async def run(self, _prompt: Any) -> None:
            pass

    async def _none_agents_md(_path: Any) -> None:
        return None

    monkeypatch.setattr("kimo_cli.soul.kimosoul.KimoSoul", _FakeTmpSoul)
    monkeypatch.setattr(slash, "load_agents_md", _none_agents_md)
    monkeypatch.setattr("kimo_cli.telemetry.track", lambda *_a, **_k: None)

    soul = SimpleNamespace(
        agent=object(),
        runtime=SimpleNamespace(builtin_args=SimpleNamespace(KIMO_WORK_DIR=KaosPath.cwd())),
        context=_FakeContext(),
        rebind_plan_mode_tools=lambda: None,
    )
    await slash.init(soul, "")

    assert len(appended) == 1
    text = appended[0].content[0].text  # type: ignore[union-attr]
    assert "(AGENTS.md was not generated)" in text
    assert "\nNone" not in text


@pytest.mark.asyncio
async def test_add_dir_rejects_not_readable_listing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "outside"
    target.mkdir()
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    saved: list[bool] = []
    sent: list[Any] = []

    async def _not_readable(_path: Any) -> str:
        return "[not readable]"

    monkeypatch.setattr("kimo_cli.utils.path.list_directory", _not_readable)
    monkeypatch.setattr(slash, "wire_send", lambda part: sent.append(part))

    session = SimpleNamespace(
        state=SimpleNamespace(additional_dirs=[]),
        save_state=lambda: saved.append(True),
    )
    runtime = SimpleNamespace(
        additional_dirs=[],
        builtin_args=SimpleNamespace(KIMO_WORK_DIR=KaosPath.unsafe_from_local_path(work_dir)),
        session=session,
    )
    soul = SimpleNamespace(
        runtime=runtime,
        context=SimpleNamespace(append_message=_async_noop),
    )

    await slash.add_dir(soul, str(target))

    assert runtime.additional_dirs == []
    assert session.state.additional_dirs == []
    assert saved == []
    assert any("Cannot read directory" in getattr(p, "text", "") for p in sent)


async def _async_noop(*_args: Any, **_kwargs: Any) -> None:
    return None


@pytest.mark.asyncio
async def test_cancel_and_reap_propagates_outer_cancellation() -> None:
    started = asyncio.Event()

    async def _stubborn() -> None:
        started.set()
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            # Keep running past cancellation to force the grace wait.
            await asyncio.sleep(0.5)

    inner = asyncio.create_task(_stubborn())
    await started.wait()

    outer = asyncio.create_task(_cancel_and_reap(inner))
    await asyncio.sleep(0.05)
    outer.cancel()
    with pytest.raises(asyncio.CancelledError):
        await outer


@pytest.mark.asyncio
async def test_cancel_and_reap_swallows_inner_cancellation() -> None:
    async def _self_cancelling() -> None:
        raise asyncio.CancelledError

    inner = asyncio.create_task(_self_cancelling())
    # Must return normally without raising CancelledError.
    await _cancel_and_reap(inner)
    assert inner.cancelled()


@pytest.mark.asyncio
async def test_run_hook_windows_timeout_kills_process_tree(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[list[str]] = []

    class _FakeProc:
        pid = 43210
        returncode: int | None = None

        async def communicate(self, input: bytes | None = None) -> tuple[bytes, bytes]:
            await asyncio.sleep(5)
            return b"", b""

        async def wait(self) -> int:
            self.returncode = -9
            return self.returncode

        def kill(self) -> None:
            self.returncode = -9

    async def _fake_shell(*_args: Any, **_kwargs: Any) -> _FakeProc:
        return _FakeProc()

    def _fake_run(args: list[str], **_kwargs: Any) -> SimpleNamespace:
        calls.append(args)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(hook_runner.os, "name", "nt")
    monkeypatch.setattr(hook_runner.asyncio, "create_subprocess_shell", _fake_shell)
    monkeypatch.setattr(hook_runner.subprocess, "run", _fake_run)

    result = await hook_runner.run_hook("echo hi", {}, timeout=0)
    assert result.timed_out
    assert calls == [["taskkill", "/F", "/T", "/PID", "43210"]]


@pytest.mark.asyncio
async def test_restore_ignores_planted_snapshot_file_in_user_repo(tmp_path: Path) -> None:
    def git(*args: str) -> str:
        out = subprocess.run(
            ["git", *args], cwd=tmp_path, capture_output=True, text=True, check=True
        )
        return out.stdout.strip()

    git("init", "-q")
    git("config", "user.email", "test@test.com")
    git("config", "user.name", "Test")
    (tmp_path / "tracked.txt").write_text("original", encoding="utf-8")
    git("add", "tracked.txt")
    git("commit", "-q", "-m", "init")
    head = git("rev-parse", "HEAD")

    # Simulate user edits after HEAD, and plant a kimo-checkpoints.json file.
    (tmp_path / "tracked.txt").write_text("user edit", encoding="utf-8")
    (tmp_path / ".git" / "kimo-checkpoints.json").write_text(
        json.dumps({"1": head}), encoding="utf-8"
    )

    cp = FsCheckpointer(tmp_path)
    assert await cp.restore(1) is False
    assert (tmp_path / "tracked.txt").read_text(encoding="utf-8") == "user edit"


@pytest.mark.asyncio
async def test_git_context_preserves_porcelain_leading_space(tmp_path: Path) -> None:
    token = set_current_kaos(LocalKaos())
    try:
        subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
        subprocess.run(["git", "config", "user.email", "t@t"], cwd=tmp_path, check=True)
        subprocess.run(["git", "config", "user.name", "t"], cwd=tmp_path, check=True)
        (tmp_path / "a.txt").write_text("v1", encoding="utf-8")
        subprocess.run(["git", "add", "a.txt"], cwd=tmp_path, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=tmp_path, check=True)
        (tmp_path / "a.txt").write_text("v2", encoding="utf-8")

        ctx = await collect_git_context(KaosPath.unsafe_from_local_path(tmp_path))
        assert "   M a.txt" in ctx
    finally:
        reset_current_kaos(token)
