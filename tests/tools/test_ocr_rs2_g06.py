"""Regression tests for V069: Windows taskkill timeout/OSError must not abort shell cleanup."""

from __future__ import annotations

import asyncio
import subprocess
from typing import Any

import pytest

from kimo_cli.tools.shell import Shell


class _BlockingStream:
    async def read(self, _size: int = -1) -> bytes:
        await asyncio.Event().wait()
        return b""


class _FakeStdin:
    def close(self) -> None:
        pass


class _FakeProcess:
    def __init__(self) -> None:
        self.pid = 4242
        self.stdin = _FakeStdin()
        self.stdout = _BlockingStream()
        self.stderr = _BlockingStream()
        self.returncode: int | None = None
        self.wait_calls = 0
        self.allow_finish = False

    async def wait(self) -> int:
        self.wait_calls += 1
        if not self.allow_finish:
            await asyncio.Event().wait()
        self.returncode = 0
        return 0


@pytest.mark.asyncio
@pytest.mark.parametrize("exc", [subprocess.TimeoutExpired(["taskkill"], 5.0), OSError("boom")])
async def test_windows_taskkill_failure_preserves_original_timeout(
    shell_tool: Shell,
    monkeypatch: pytest.MonkeyPatch,
    exc: BaseException,
) -> None:
    fake_process = _FakeProcess()

    async def fake_spawn(_self: Shell, _command: str, _env: dict[str, str]):
        return fake_process, False

    calls: list[list[str]] = []

    def fake_run(args: list[str], **_kwargs: Any) -> None:
        calls.append(args)
        fake_process.allow_finish = True
        raise exc

    monkeypatch.setattr(Shell, "_spawn_process", fake_spawn)
    monkeypatch.setattr("kimo_cli.tools.shell.os.name", "nt")
    monkeypatch.setattr("kimo_cli.tools.shell.subprocess.run", fake_run)

    with pytest.raises(TimeoutError):
        await shell_tool._run_shell_command(
            "sleep 10", lambda _b: None, lambda _b: None, timeout=0.05
        )

    # Both graceful and forced taskkill were attempted despite each raising.
    assert len(calls) == 2
    assert calls[0] == ["taskkill", "/PID", "4242", "/T"]
    assert calls[1] == ["taskkill", "/PID", "4242", "/T", "/F"]
    # Bounded process.wait() still ran to reap the process.
    assert fake_process.returncode == 0
