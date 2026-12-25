"""Regression tests for OCR fix package pkg_023 (shell PTY e2e helpers)."""

from __future__ import annotations

import errno
import os
import pty
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

import tests.e2e.shell_pty_helpers as helpers
from tests.e2e.shell_pty_helpers import ShellPTYProcess


def _exited_process() -> subprocess.Popen[bytes]:
    process = subprocess.Popen([sys.executable, "-c", "pass"])
    process.wait(timeout=10)
    return process


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _spawn_group_leader(*, exits_early: bool) -> tuple[subprocess.Popen[bytes], int]:
    body = (
        "import subprocess, sys, time\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        "print(child.pid, flush=True)\n" + ("sys.exit(0)\n" if exits_early else "child.wait()\n")
    )
    process = subprocess.Popen(
        [sys.executable, "-c", body],
        stdout=subprocess.PIPE,
        start_new_session=True,
    )
    assert process.stdout is not None
    line = process.stdout.readline()
    return process, int(line)


# --------------------------------------------------------------------------
# mark() stability while escape sequences are still arriving
# --------------------------------------------------------------------------


def test_mark_stays_valid_when_escape_sequence_completes() -> None:
    shell = ShellPTYProcess(process=_exited_process(), master_fd=-1)
    shell._append_output(b"a\x1b[?20")
    mark = shell.mark()
    shell._append_output(b"04hTARGET")

    assert shell.normalized_text()[mark:].startswith("TARGET")


def test_mark_stays_valid_while_osc_sequence_completes() -> None:
    shell = ShellPTYProcess(process=_exited_process(), master_fd=-1)
    shell._append_output(b"a\x1b]0;window title")
    mark = shell.mark()
    shell._append_output(b"\x07TARGET")

    assert shell.normalized_text()[mark:].startswith("TARGET")


# --------------------------------------------------------------------------
# Bounded drain after the process exits
# --------------------------------------------------------------------------


def test_read_until_contains_sees_output_arriving_after_exit() -> None:
    shell = ShellPTYProcess(process=_exited_process(), master_fd=-1)

    def delayed_reader() -> None:
        time.sleep(0.05)
        shell._append_output(b"late target")
        with shell._data_condition:
            shell._reader_done = True
            shell._data_condition.notify_all()

    thread = threading.Thread(target=delayed_reader, daemon=True)
    thread.start()
    try:
        text = shell.read_until_contains("target", timeout=2)
    finally:
        thread.join(timeout=2)

    assert "target" in text


def test_read_until_contains_drain_is_bounded_despite_endless_output() -> None:
    shell = ShellPTYProcess(process=_exited_process(), master_fd=-1)
    stop = threading.Event()
    outcome: dict[str, object] = {}

    def chatty_reader() -> None:
        while not stop.is_set():
            shell._append_output(b"noise\n")
            time.sleep(0.005)

    def run() -> None:
        try:
            shell.read_until_contains("NEVER", timeout=0.3)
        except AssertionError as exc:
            outcome["message"] = str(exc)
        except BaseException as exc:  # pragma: no cover - surfaced below
            outcome["error"] = exc

    reader = threading.Thread(target=chatty_reader, daemon=True)
    runner = threading.Thread(target=run, daemon=True)
    reader.start()
    runner.start()
    try:
        runner.join(timeout=5)
    finally:
        stop.set()
        reader.join(timeout=2)

    assert not runner.is_alive()
    assert "Missing" in str(outcome.get("message", ""))
    assert "error" not in outcome


# --------------------------------------------------------------------------
# Non-blocking writes from send_key
# --------------------------------------------------------------------------


def test_send_key_retries_blocking_write(monkeypatch: pytest.MonkeyPatch) -> None:
    read_fd, write_fd = os.pipe()
    try:
        shell = ShellPTYProcess(process=_exited_process(), master_fd=write_fd)
        real_write = os.write
        calls = {"n": 0}

        def flaky_write(fd: int, data: bytes) -> int:
            calls["n"] += 1
            if calls["n"] == 1:
                raise BlockingIOError(errno.EAGAIN, "try again")
            return real_write(fd, data)

        monkeypatch.setattr(os, "write", flaky_write)
        shell.send_key("enter")
        monkeypatch.undo()

        assert calls["n"] == 2
        assert os.read(read_fd, 16) == b"\r"
    finally:
        os.close(write_fd)
        os.close(read_fd)


# --------------------------------------------------------------------------
# Teardown of the shell's process group
# --------------------------------------------------------------------------


@pytest.mark.parametrize("exits_early", [False, True])
def test_close_signals_the_whole_process_group(exits_early: bool) -> None:
    process, child_pid = _spawn_group_leader(exits_early=exits_early)
    if exits_early:
        process.wait(timeout=5)
    shell = ShellPTYProcess(process=process, master_fd=-1, pgid=process.pid)
    try:
        shell.close()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and _pid_alive(child_pid):
            time.sleep(0.05)
        assert not _pid_alive(child_pid)
    finally:
        if _pid_alive(child_pid):
            os.kill(child_pid, 9)


def test_close_is_idempotent() -> None:
    process, child_pid = _spawn_group_leader(exits_early=False)
    shell = ShellPTYProcess(process=process, master_fd=-1, pgid=process.pid)
    try:
        shell.close()
        shell.close()
    finally:
        if _pid_alive(child_pid):
            os.kill(child_pid, 9)


# --------------------------------------------------------------------------
# Descriptor cleanup when start_shell_pty fails part-way
# --------------------------------------------------------------------------


def test_start_shell_pty_closes_descriptors_when_spawn_fails(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    opened: list[int] = []
    real_openpty = pty.openpty

    def fake_openpty() -> tuple[int, int]:
        pair = real_openpty()
        opened.extend(pair)
        return pair

    def boom(*args: object, **kwargs: object) -> subprocess.Popen[bytes]:
        raise OSError("spawn failed")

    monkeypatch.setattr(helpers.pty, "openpty", fake_openpty)
    monkeypatch.setattr(helpers.subprocess, "Popen", boom)

    with pytest.raises(OSError, match="spawn failed"):
        helpers.start_shell_pty(
            config_path=tmp_path / "config.toml",
            work_dir=tmp_path,
            home_dir=tmp_path,
            yolo=True,
        )

    assert len(opened) == 2
    for fd in opened:
        with pytest.raises(OSError):
            os.fstat(fd)


def test_start_shell_pty_closes_spawned_process_when_reader_fails(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    real_process = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        start_new_session=True,
    )
    opened: list[int] = []
    real_openpty = pty.openpty

    def fake_openpty() -> tuple[int, int]:
        pair = real_openpty()
        opened.extend(pair)
        return pair

    def fake_popen(*args: object, **kwargs: object) -> subprocess.Popen[bytes]:
        return real_process

    def broken_start_reader(self: ShellPTYProcess) -> None:
        raise RuntimeError("reader failed")

    monkeypatch.setattr(helpers.pty, "openpty", fake_openpty)
    monkeypatch.setattr(helpers.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(ShellPTYProcess, "start_reader", broken_start_reader)

    try:
        with pytest.raises(RuntimeError, match="reader failed"):
            helpers.start_shell_pty(
                config_path=tmp_path / "config.toml",
                work_dir=tmp_path,
                home_dir=tmp_path,
                yolo=True,
            )
        assert real_process.poll() is not None
        for fd in opened:
            with pytest.raises(OSError):
                os.fstat(fd)
    finally:
        if real_process.poll() is None:
            real_process.kill()
            real_process.wait(timeout=5)
