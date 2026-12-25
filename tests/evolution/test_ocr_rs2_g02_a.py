"""Regression test for V031: Windows verify timeout must kill whole process tree."""

from __future__ import annotations

import subprocess
from types import SimpleNamespace

import pytest

from kimo_cli.evolution import verify


class _FakeProc:
    def __init__(self, pid: int = 4242) -> None:
        self.pid = pid
        self.killed = False

    def kill(self) -> None:
        self.killed = True


def test_v031_windows_kill_uses_taskkill_tree(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(verify, "os", SimpleNamespace(name="nt"))
    calls: list[tuple[list[str], dict]] = []

    def fake_run(cmd: list[str], **kwargs):
        calls.append((cmd, kwargs))
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(verify.subprocess, "run", fake_run)
    proc = _FakeProc(9876)

    verify._kill_process_group(proc)

    assert len(calls) == 1
    assert calls[0][0] == ["taskkill", "/F", "/T", "/PID", "9876"]
    assert calls[0][1].get("check") is True
    assert proc.killed is False


@pytest.mark.parametrize(
    "error",
    [
        OSError("taskkill missing"),
        subprocess.CalledProcessError(1, ["taskkill"]),
        subprocess.TimeoutExpired(["taskkill"], 10),
    ],
)
def test_v031_windows_taskkill_failure_falls_back_to_proc_kill(
    monkeypatch: pytest.MonkeyPatch, error: Exception
):
    monkeypatch.setattr(verify, "os", SimpleNamespace(name="nt"))

    def fake_run(cmd: list[str], **kwargs):
        raise error

    monkeypatch.setattr(verify.subprocess, "run", fake_run)
    proc = _FakeProc(1357)

    verify._kill_process_group(proc)

    assert proc.killed is True
