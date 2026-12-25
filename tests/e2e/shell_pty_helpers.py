from __future__ import annotations

import contextlib
import errno
import fcntl
import hashlib
import json
import os
import pty
import re
import select
import signal
import struct
import subprocess
import sys
import termios
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from tests_e2e.wire_helpers import TRACE_ENV, make_env, repo_root
from tests_e2e.wire_helpers import make_home_dir as _make_home_dir
from tests_e2e.wire_helpers import make_work_dir as _make_work_dir
from tests_e2e.wire_helpers import write_scripted_config as write_scripted_config

DEFAULT_TIMEOUT = 15.0
PROMPT_SYMBOL = "── input"
OSC_RE = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
CSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
OTHER_ESCAPE_RE = re.compile(r"\x1b[@-_]")


def _print_trace(label: str, text: str) -> None:
    if os.getenv(TRACE_ENV) == "1":
        print("-----")
        print(f"{label}: {text}")


def make_home_dir(tmp_path: Path) -> Path:
    return _make_home_dir(tmp_path)


def make_work_dir(tmp_path: Path) -> Path:
    return _make_work_dir(tmp_path)


def _strip_incomplete_tail(text: str) -> str:
    """Drop an unterminated escape sequence still being received at the end.

    A half-arrived CSI/OSC sequence would otherwise leave a few payload bytes
    in one snapshot that vanish from the next, shrinking the normalized text
    under any offset a caller took with ``mark()`` in between.
    """
    index = len(text)
    while True:
        esc = text.rfind("\x1b", 0, index)
        if esc == -1:
            return text[:index]
        tail = text[esc:]
        if tail.startswith("\x1b["):
            complete = CSI_RE.match(tail) is not None
        elif tail.startswith("\x1b]"):
            complete = OSC_RE.match(tail) is not None
        else:
            complete = OTHER_ESCAPE_RE.match(tail) is not None
        if complete:
            return text[:index]
        index = esc


def _normalize_terminal_text(text: str) -> str:
    text = _strip_incomplete_tail(text)
    text = text.replace("\r\n", "\n")
    text = text.replace("\r", "\n")
    text = OSC_RE.sub("", text)
    text = CSI_RE.sub("", text)
    text = OTHER_ESCAPE_RE.sub("", text)
    text = text.replace("\x00", "")
    text = text.replace("\x08", "")
    return text


def _set_window_size(fd: int, *, columns: int, lines: int) -> None:
    packed = struct.pack("HHHH", lines, columns, 0, 0)
    fcntl.ioctl(fd, termios.TIOCSWINSZ, packed)


def _preexec_for_tty(slave_fd: int):
    def _run() -> None:
        # ``start_new_session=True`` has already made this child a session
        # leader; acquiring the controlling terminal is all that is left.
        fcntl.ioctl(slave_fd, termios.TIOCSCTTY, 0)

    return _run


@dataclass
class ShellPTYProcess:
    process: subprocess.Popen[bytes]
    master_fd: int
    _raw_chunks: list[bytes] = field(default_factory=list)
    _pending: bytearray = field(default_factory=bytearray)
    _data_condition: threading.Condition = field(default_factory=threading.Condition)
    _reader_stop: threading.Event = field(default_factory=threading.Event)
    _reader_thread: threading.Thread | None = None
    _reader_done: bool = False
    #: Process group to signal on teardown; ``None`` when the shell was not
    #: started as its own session leader.
    pgid: int | None = None

    def normalized_text(self) -> str:
        return _normalize_terminal_text(self.raw_text())

    def raw_text(self) -> str:
        with self._data_condition:
            chunks = list(self._raw_chunks)
        return b"".join(chunks).decode("utf-8", errors="replace")

    def mark(self) -> int:
        return len(self.normalized_text())

    def _append_output(self, chunk: bytes) -> None:
        if not chunk:
            return
        with self._data_condition:
            self._raw_chunks.append(chunk)
            self._pending.extend(chunk)
            self._data_condition.notify_all()
        _print_trace("STDOUT", chunk.decode("utf-8", errors="replace"))

    def start_reader(self) -> None:
        """Drain the PTY in the background, the way a terminal does.

        The shell redraws its whole UI on every change. When nobody reads the
        pty, the tty buffer fills and the CLI blocks inside ``flush()`` — its
        event loop stops, so even the keys the test sends are never processed.
        That is what made the approval modal look unconfirmable.
        """
        if self._reader_thread is not None:
            return
        self._reader_thread = threading.Thread(target=self._read_loop, daemon=True)
        self._reader_thread.start()

    def _read_loop(self) -> None:
        try:
            while not self._reader_stop.is_set():
                try:
                    ready, _, _ = select.select([self.master_fd], [], [], 0.05)
                except (OSError, ValueError):
                    break
                if not ready:
                    continue
                try:
                    chunk = os.read(self.master_fd, 65536)
                except OSError as exc:
                    if exc.errno == errno.EIO:
                        break
                    continue
                if not chunk:
                    break
                self._append_output(chunk)
        finally:
            # Announce completion so drain loops can stop on that signal instead
            # of guessing with a single short empty read.
            with self._data_condition:
                self._reader_done = True
                self._data_condition.notify_all()

    def read_available(self, timeout: float = 0.1) -> bytes:
        """Return output buffered by the reader thread, waiting up to *timeout*."""
        deadline = time.monotonic() + timeout
        with self._data_condition:
            while not self._pending:
                if self._reader_done:
                    return b""
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return b""
                self._data_condition.wait(remaining)
            chunk = bytes(self._pending)
            self._pending.clear()
            return chunk

    def _drain_until_quiet(self, deadline: float) -> None:
        """Consume buffered output until the reader finishes or *deadline* passes.

        Used after the process exits: the reader thread may still be appending
        the last bytes sitting in the kernel buffer, while a surviving
        descendant that keeps the slave pty open can keep writing forever. Both
        cases are resolved by waiting for the reader's completion signal, bounded
        by the caller's deadline.
        """
        while not self._reader_done:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            self.read_available(timeout=min(0.05, remaining))
        while self.read_available(timeout=0):
            pass

    def read_until_contains(
        self, text: str, *, timeout: float = DEFAULT_TIMEOUT, after: int = 0
    ) -> str:
        deadline = time.monotonic() + timeout
        while True:
            normalized = self.normalized_text()
            if text in normalized[after:]:
                return normalized
            if self.process.poll() is not None:
                # Drain any final PTY output before failing: the reader reports
                # when it is done, and the wait is bounded by the deadline.
                self._drain_until_quiet(deadline)
                normalized = self.normalized_text()
                if text in normalized[after:]:
                    return normalized
                raise AssertionError(
                    f"Missing {text!r} before process exit.\n"
                    f"Return code: {self.process.returncode}\n"
                    f"Normalized transcript:\n{self.normalized_text()}\n"
                    f"Raw transcript:\n{self.raw_text()}"
                )
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AssertionError(
                    f"Timed out waiting for {text!r}.\n"
                    f"Normalized transcript:\n{self.normalized_text()}\n"
                    f"Raw transcript:\n{self.raw_text()}"
                )
            self.read_available(timeout=min(0.2, remaining))

    def _write_all(self, data: bytes) -> None:
        """Write *data* to the non-blocking master fd, retrying until drained."""
        while data:
            try:
                written = os.write(self.master_fd, data)
            except BlockingIOError:
                select.select([], [self.master_fd], [], 0.05)
                continue
            if written <= 0:
                break
            data = data[written:]

    def send_text(self, text: str) -> None:
        _print_trace("STDIN", text)
        self._write_all(text.encode("utf-8"))

    def send_key(self, key: str) -> None:
        key_map = {
            "enter": b"\r",
            "escape": b"\x1b",
            "tab": b"\t",
            "s_tab": b"\x1b[Z",
            "up": b"\x1b[A",
            "down": b"\x1b[B",
            "left": b"\x1b[D",
            "right": b"\x1b[C",
            "ctrl_c": b"\x03",
            "ctrl_d": b"\x04",
            "ctrl_x": b"\x18",
        }
        payload = key_map.get(key)
        if payload is None:
            if len(key) != 1:
                raise ValueError(f"Unsupported key: {key}")
            payload = key.encode("utf-8")
        _print_trace("STDIN", repr(payload))
        self._write_all(payload)

    def send_line(self, text: str) -> None:
        if text:
            self.send_text(text)
        self.send_key("enter")

    def wait(self, timeout: float = DEFAULT_TIMEOUT) -> int:
        deadline = time.monotonic() + timeout
        while True:
            result = self.process.poll()
            if result is not None:
                self._drain_until_quiet(min(deadline, time.monotonic() + 2.0))
                return result
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AssertionError(
                    "Timed out waiting for shell process to exit.\n"
                    f"Normalized transcript:\n{self.normalized_text()}\n"
                    f"Raw transcript:\n{self.raw_text()}"
                )
            self.read_available(timeout=min(0.2, remaining))

    def wait_for_quiet(
        self, *, timeout: float = 1.0, quiet_period: float = 0.2, after: int = 0
    ) -> str:
        deadline = time.monotonic() + timeout
        while True:
            if time.monotonic() >= deadline:
                raise AssertionError(
                    "Timed out waiting for terminal output to settle.\n"
                    f"Normalized transcript:\n{self.normalized_text()}\n"
                    f"Raw transcript:\n{self.raw_text()}"
                )
            chunk = self.read_available(timeout=quiet_period)
            if not chunk:
                return self.normalized_text()[after:]

    def close(self) -> None:
        self._reader_stop.set()
        reader = self._reader_thread
        if reader is not None:
            reader.join(timeout=1)
            self._reader_thread = None
        master_fd = self.master_fd
        self.master_fd = -1
        if master_fd >= 0:
            with contextlib.suppress(OSError):
                os.close(master_fd)
        self._terminate()

    def _terminate(self) -> None:
        """Stop the shell and everything it started.

        ``start_shell_pty`` runs the shell in its own session, so its pid is
        also the id of the process group its tool subprocesses and background
        jobs belong to. Signalling only the leader left those alive after
        ``close()`` — and the leader may already have exited by then — so signal
        the whole group, escalating to SIGKILL on timeout.
        """
        pgid = self.pgid
        if pgid is not None:
            self._signal_group(pgid, signal.SIGTERM)
        elif self.process.poll() is None:
            self.process.terminate()
        try:
            self.process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            if pgid is not None:
                self._signal_group(pgid, signal.SIGKILL)
            self.process.kill()
            self.process.wait(timeout=2)
        if pgid is not None:
            # Members that outlived the leader (or ignored SIGTERM) are still
            # in the group, with no leader left to reap them.
            self._signal_group(pgid, signal.SIGKILL)

    @staticmethod
    def _signal_group(pgid: int, sig: int) -> None:
        if pgid == os.getpgid(0):
            # Never signal the test runner's own group.
            return
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            os.killpg(pgid, sig)


def start_shell_pty(
    *,
    config_path: Path,
    work_dir: Path,
    home_dir: Path,
    yolo: bool,
    extra_args: list[str] | None = None,
    columns: int = 120,
    lines: int = 40,
) -> ShellPTYProcess:
    master_fd, slave_fd = pty.openpty()
    try:
        _set_window_size(master_fd, columns=columns, lines=lines)
        _set_window_size(slave_fd, columns=columns, lines=lines)
        os.set_blocking(master_fd, False)

        env = make_env(home_dir)
        env["KIMO_CLI_NO_AUTO_UPDATE"] = "1"
        env["COLUMNS"] = str(columns)
        env["LINES"] = str(lines)
        env["TERM"] = "xterm-256color"
        env["PYTHONUTF8"] = "1"
        env["PROMPT_TOOLKIT_NO_CPR"] = "1"
        env.pop("NO_COLOR", None)

        cmd = [sys.executable, "-m", "kimo_cli.cli"]
        if yolo:
            cmd.append("--yolo")
        cmd.extend(["--config-file", str(config_path), "--work-dir", str(work_dir)])
        if extra_args:
            cmd.extend(extra_args)

        process = subprocess.Popen(
            cmd,
            cwd=repo_root(),
            stdin=slave_fd,
            stdout=slave_fd,
            stderr=slave_fd,
            env=env,
            start_new_session=True,
            preexec_fn=_preexec_for_tty(slave_fd),
            close_fds=True,
        )
    except BaseException:
        # Nothing owns the descriptor pair yet, so nothing else would close it.
        for fd in (slave_fd, master_fd):
            with contextlib.suppress(OSError):
                os.close(fd)
        raise
    os.close(slave_fd)
    shell = ShellPTYProcess(
        process=process,
        master_fd=master_fd,
        # ``start_new_session=True`` made the child a session leader, so its pid
        # is also the id of the group holding every tool subprocess it starts.
        pgid=process.pid,
    )
    try:
        shell.start_reader()
    except BaseException:
        shell.close()
        raise
    return shell


def find_session_dir(home_dir: Path, work_dir: Path) -> Path:
    """The session a run under *work_dir* wrote.

    Two locations, because sessions moved into the work directory and the
    share directory still holds the ones written before that. Looking in only
    the old one raised FileNotFoundError on every run of these tests, which
    reads as a broken harness rather than as the move it actually was.
    """
    path_md5 = hashlib.md5(str(work_dir.resolve()).encode("utf-8")).hexdigest()
    roots = [
        work_dir / "session-data",
        home_dir / ".kimo" / "sessions" / path_md5,
    ]

    session_dirs = [
        path for root in roots if root.is_dir() for path in root.iterdir() if path.is_dir()
    ]
    if len(session_dirs) != 1:
        raise AssertionError(
            f"Expected exactly one session dir under {[str(r) for r in roots]}, "
            f"got {session_dirs!r}"
        )
    return session_dirs[0]


def find_tool_result_output(home_dir: Path, work_dir: Path, tool_call_id: str) -> Any:
    session_dir = find_session_dir(home_dir, work_dir)
    wire_path = session_dir / "wire.jsonl"
    with wire_path.open(encoding="utf-8") as handle:
        for raw_line in handle:
            line = raw_line.strip()
            if not line:
                continue
            record = json.loads(line)
            if record.get("type") == "metadata":
                continue
            message = record.get("message")
            if not isinstance(message, dict):
                continue
            if message.get("type") != "ToolResult":
                continue
            payload = message.get("payload", {})
            if not isinstance(payload, dict):
                continue
            if payload.get("tool_call_id") != tool_call_id:
                continue
            return_value = payload.get("return_value", {})
            if not isinstance(return_value, dict):
                continue
            return return_value.get("output")
    raise AssertionError(f"Missing ToolResult output for tool call {tool_call_id!r}")


def list_turn_begin_inputs(home_dir: Path, work_dir: Path) -> list[str]:
    session_dir = find_session_dir(home_dir, work_dir)
    wire_path = session_dir / "wire.jsonl"
    inputs: list[str] = []
    with wire_path.open(encoding="utf-8") as handle:
        for raw_line in handle:
            line = raw_line.strip()
            if not line:
                continue
            record = json.loads(line)
            if record.get("type") == "metadata":
                continue
            message = record.get("message")
            if not isinstance(message, dict) or message.get("type") != "TurnBegin":
                continue
            payload = message.get("payload", {})
            if not isinstance(payload, dict):
                continue
            user_input = payload.get("user_input")
            if isinstance(user_input, str):
                inputs.append(user_input)
                continue
            if isinstance(user_input, list):
                text_parts = []
                for part in user_input:
                    if isinstance(part, dict) and part.get("type") == "text":
                        text = part.get("text")
                        if isinstance(text, str):
                            text_parts.append(text)
                inputs.append("".join(text_parts))
    return inputs


def count_wire_messages(home_dir: Path, work_dir: Path, message_type: str) -> int:
    session_dir = find_session_dir(home_dir, work_dir)
    wire_path = session_dir / "wire.jsonl"
    count = 0
    with wire_path.open(encoding="utf-8") as handle:
        for raw_line in handle:
            line = raw_line.strip()
            if not line:
                continue
            record = json.loads(line)
            if record.get("type") == "metadata":
                continue
            message = record.get("message")
            if isinstance(message, dict) and message.get("type") == message_type:
                count += 1
    return count


def wait_for_wire_message_count(
    home_dir: Path,
    work_dir: Path,
    *,
    message_type: str,
    expected_count: int,
    timeout: float = DEFAULT_TIMEOUT,
) -> None:
    deadline = time.monotonic() + timeout
    last_count = 0
    while True:
        with contextlib.suppress(FileNotFoundError):
            last_count = count_wire_messages(home_dir, work_dir, message_type)
            if last_count >= expected_count:
                return
        if time.monotonic() >= deadline:
            raise AssertionError(
                f"Timed out waiting for {message_type} count >= {expected_count}. "
                f"Observed count: {last_count}."
            )
        time.sleep(0.05)


def read_until_prompt_ready(
    shell: ShellPTYProcess,
    *,
    after: int,
    timeout: float = DEFAULT_TIMEOUT,
    quiet_period: float = 0.2,
) -> str:
    """Wait until the shell has stopped drawing and is showing an input prompt.

    The prompt is deliberately not required to appear *after* the caller's
    mark. The shell redraws its input box while a turn runs, so whether the
    redraw that follows the turn lands before or after the caller takes its
    mark is a race the caller cannot win — and it started losing consistently
    once `wait_for_wire_message_count` stopped timing out on a session path
    that no longer existed and began returning in milliseconds.

    What this gives up: with no position requirement, a shell that hung
    silently mid-turn would satisfy this, because an earlier prompt is still
    in the transcript and silence reads as settled. The proof that the shell
    is really ready is the next thing each caller does — send a line and wait
    for its output — so what is checked here is the weaker, race-free claim.
    """
    shell.read_until_contains(PROMPT_SYMBOL, timeout=timeout)
    shell.wait_for_quiet(timeout=timeout, quiet_period=quiet_period, after=after)
    return shell.normalized_text()
