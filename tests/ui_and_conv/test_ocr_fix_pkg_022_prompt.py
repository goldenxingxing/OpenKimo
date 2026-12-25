"""Regression tests for OCR fix pkg_022: ui/shell/prompt.py."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from kimo_cli.ui.shell import prompt as prompt_mod
from kimo_cli.ui.shell.prompt import (
    _GitBranchState,
    _GitStatusState,
    _load_history_entries,
    _toast_queues,
    toast,
)


class _FakeProc:
    def __init__(self, *, returncode: int | None = None, stdout_text: str = "") -> None:
        self.returncode = returncode
        self.stdout_text = stdout_text
        self.stdout = None
        self.terminated = False
        self.waited = False

    def poll(self) -> int | None:
        return self.returncode

    def communicate(self) -> tuple[str, str]:
        return self.stdout_text, ""

    def terminate(self) -> None:
        self.terminated = True
        self.returncode = -15

    def wait(self, timeout: float | None = None) -> int:
        self.waited = True
        return self.returncode if self.returncode is not None else 0


@pytest.fixture(autouse=True)
def _reset_toast_queues():
    _toast_queues["left"].clear()
    _toast_queues["right"].clear()
    yield
    _toast_queues["left"].clear()
    _toast_queues["right"].clear()


# ---- C1102: raw history lines are never logged ----


def test_history_parse_warning_does_not_leak_prompt_text(tmp_path: Path) -> None:
    history = tmp_path / "history.jsonl"
    secret = "sk-super-secret-key-123456"
    history.write_text(f'{{"content": "{secret}"\n', encoding="utf-8")

    warnings: list[str] = []
    with patch.object(
        prompt_mod.logger, "warning", side_effect=lambda m, **kw: warnings.append(m.format(**kw))
    ):
        entries = _load_history_entries(history)

    assert entries == []
    assert warnings
    assert all(secret not in w for w in warnings)
    assert any("history.jsonl" in w for w in warnings)


def test_history_validation_warning_does_not_leak_prompt_text(tmp_path: Path) -> None:
    history = tmp_path / "history.jsonl"
    secret = "sk-super-secret-key-123456"
    history.write_text(json.dumps({"wrong": secret}) + "\n", encoding="utf-8")

    warnings: list[str] = []
    with patch.object(
        prompt_mod.logger, "warning", side_effect=lambda m, **kw: warnings.append(m.format(**kw))
    ):
        entries = _load_history_entries(history)

    assert entries == []
    assert warnings
    assert all(secret not in w for w in warnings)


# ---- C1101: a queued toast starts its clock when it is shown ----


def test_queued_toast_does_not_expire_while_hidden(monkeypatch) -> None:
    clock = [100.0]
    monkeypatch.setattr(prompt_mod.time, "monotonic", lambda: clock[0])

    toast("first", duration=10.0)
    toast("second", duration=3.0)

    clock[0] = 100.0
    head = prompt_mod._current_toast("left")
    assert head is not None and head.message == "first"

    # The first toast expires at 110; the second is promoted and only now
    # starts its own 3s clock (valid until 113).
    clock[0] = 111.0
    head = prompt_mod._current_toast("left")
    assert head is not None and head.message == "second"

    clock[0] = 112.0
    head = prompt_mod._current_toast("left")
    assert head is not None and head.message == "second"

    clock[0] = 115.0
    assert prompt_mod._current_toast("left") is None


# ---- C1100: branch probe lifecycle ----


def test_stuck_branch_probe_is_terminated_and_cleared(monkeypatch) -> None:
    stuck = _FakeProc(returncode=None)
    clock = [prompt_mod.time.monotonic()]
    monkeypatch.setattr(prompt_mod.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(
        prompt_mod, "_git_branch_state", _GitBranchState(timestamp=0.0, branch="main", proc=stuck)
    )
    spawned: list[Any] = []

    def fake_popen(*args: Any, **kwargs: Any) -> _FakeProc:
        proc = _FakeProc(returncode=None)
        spawned.append(proc)
        return proc

    monkeypatch.setattr(prompt_mod.subprocess, "Popen", fake_popen)

    prompt_mod._get_git_branch()

    assert stuck.terminated
    assert prompt_mod._git_branch_state.proc is None
    assert spawned == [], "the next probe waits one TTL"

    clock[0] += 10.0
    prompt_mod._get_git_branch()
    assert spawned, "a fresh probe must be launched after the TTL"


def test_branch_change_discards_status_process(monkeypatch) -> None:
    branch_proc = _FakeProc(returncode=0, stdout_text="feature\n")
    status_proc = _FakeProc(returncode=None)
    monkeypatch.setattr(
        prompt_mod,
        "_git_branch_state",
        _GitBranchState(timestamp=0.0, branch="main", proc=branch_proc),
    )
    monkeypatch.setattr(
        prompt_mod,
        "_git_status_state",
        _GitStatusState(timestamp=1.0, dirty=True, ahead=3, behind=1, proc=status_proc),
    )
    monkeypatch.setattr(prompt_mod.subprocess, "Popen", lambda *a, **k: _FakeProc(returncode=None))

    assert prompt_mod._get_git_branch() == "feature"

    assert status_proc.terminated
    status_state = prompt_mod._git_status_state
    assert status_state.proc is None
    assert status_state.timestamp == 0.0
    assert (status_state.dirty, status_state.ahead, status_state.behind) == (False, 0, 0)


# ---- C2061: git status stdout goes to a file, not a pipe ----


def test_git_status_stdout_is_not_a_pipe(monkeypatch) -> None:
    monkeypatch.setattr(prompt_mod, "_git_status_state", _GitStatusState())
    captured: dict[str, Any] = {}

    def fake_popen(*args: Any, **kwargs: Any) -> _FakeProc:
        captured.update(kwargs)
        out = kwargs["stdout"]
        out.write("## main...origin/main [ahead 2, behind 1]\n?? new.txt\n")
        out.flush()
        return _FakeProc(returncode=0)

    monkeypatch.setattr(prompt_mod.subprocess, "Popen", fake_popen)

    prompt_mod._get_git_status()
    assert captured["stdout"] is not subprocess.PIPE

    dirty, ahead, behind = prompt_mod._get_git_status()
    assert (dirty, ahead, behind) == (True, 2, 1)
    assert prompt_mod._git_status_state.proc is None
