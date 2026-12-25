"""Regression tests for OCR fix package pkg_028."""

from __future__ import annotations

import asyncio
import json
import os
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from kaos.path import KaosPath
from kosong.message import Message, TextPart, ToolCall

from kimo_cli.soul.approval import ApprovalResult
from kimo_cli.soul.compaction import (
    _carried_details,
    _user_request_text,
    should_auto_compact,
)
from kimo_cli.subagents import git_context
from kimo_cli.subagents.git_context import _parse_project_name, _run_git
from kimo_cli.tools.computer import shared as computer_shared
from kimo_cli.tools.computer.act import ComputerAct
from kimo_cli.tools.computer.act import Params as ActParams
from kimo_cli.tools.display import ShellDisplayBlock
from kimo_cli.tools.file.glob import Glob
from kimo_cli.tools.file.glob import Params as GlobParams
from kimo_cli.ui import theme as theme_mod
from kimo_cli.ui.shell.keyboard import KeyEvent
from kimo_cli.ui.shell.visualize import _live_view as live_view_mod
from kimo_cli.ui.shell.visualize._live_view import _keyboard_listener, _LiveView
from kimo_cli.utils import logging as logging_mod
from kimo_cli.utils.diff import _build_diff_blocks_sync, format_unified_diff
from kimo_cli.utils.logging import StderrRedirector
from kimo_cli.wire.types import StatusUpdate, ToolCallPart


def _write_call(call_id: str, path: str) -> Message:
    return Message(
        role="assistant",
        content=[TextPart(text="writing")],
        tool_calls=[
            ToolCall(
                id=call_id,
                function=ToolCall.FunctionBody(
                    name="WriteFile", arguments=json.dumps({"path": path})
                ),
            )
        ],
    )


def test_duplicate_tool_call_ids_pair_results_in_order() -> None:
    """A reused tool_call_id must pair calls with their own results, not the last one."""
    to_compact: list[Message] = [
        Message(role="user", content=[TextPart(text="do it")]),
        _write_call("dup", "a.py"),
        Message(role="tool", tool_call_id="dup", content=[TextPart(text="<system>ERROR: boom")]),
        _write_call("dup", "b.py"),
        Message(role="tool", tool_call_id="dup", content=[TextPart(text="ok")]),
    ]
    details = _carried_details(to_compact, [])
    modified = details.split("<files_modified>\n", 1)[1].split("\n</files_modified>", 1)[0]
    assert "- b.py" in modified
    assert "a.py" not in modified


def test_reserved_context_larger_than_window_does_not_always_trigger() -> None:
    assert not should_auto_compact(0, 32_000, trigger_ratio=0.95, reserved_context_size=50_000)
    assert should_auto_compact(32_000, 32_000, trigger_ratio=0.95, reserved_context_size=50_000)
    # Reservation fits in the window: the reserved-based trigger still applies.
    assert should_auto_compact(7_000, 32_000, trigger_ratio=0.95, reserved_context_size=25_000)


def test_background_task_snapshot_is_not_a_user_request() -> None:
    snapshot = Message(
        role="user",
        content=[
            TextPart(text="<system>compacted</system>"),
            TextPart(text="<active-background-tasks>\n- task 1\n</active-background-tasks>"),
        ],
    )
    assert _user_request_text(snapshot) == ""
    details = _carried_details(
        [
            Message(role="user", content=[TextPart(text="please refactor the parser")]),
            snapshot,
        ],
        [],
    )
    assert "<latest_user_request>\nplease refactor the parser\n</latest_user_request>" in details


# --- git_context (C0963 / C0964 / C0965) ---


def test_project_name_ignores_userinfo_and_port() -> None:
    assert _parse_project_name("https://user:secret@git.local/repo.git") is None
    assert _parse_project_name("http://git.local:8080/repo.git") is None
    assert _parse_project_name("https://github.com/repo.git") is None
    assert _parse_project_name("https://user:secret@git.local/o/repo.git") == "o/repo"
    assert _parse_project_name("git@github.com:user/repo.git") == "user/repo"


class _FakeProc:
    def __init__(self, *, kill_error: Exception | None = None) -> None:
        self.returncode: int | None = None
        self.killed = False
        self._kill_error = kill_error
        self.stdin = _FakeStdin()
        self.stdout = _FakeStream(b"")
        self.stderr = _FakeStream(b"")

    async def kill(self) -> None:
        if self._kill_error is not None:
            raise self._kill_error
        self.killed = True

    async def wait(self) -> int:
        return 0


class _FakeStdin:
    def close(self) -> None:
        pass


class _FakeStream:
    def __init__(self, data: bytes, *, block: bool = False) -> None:
        self._data = data
        self._block = block

    async def read(self, _n: int) -> bytes:
        if self._block:
            await asyncio.Event().wait()
        return self._data


@pytest.mark.asyncio
async def test_run_git_cleanup_failure_does_not_escape() -> None:
    """A failing kill() in cleanup must not escape _run_git."""
    proc = _FakeProc(kill_error=OSError("ssh channel closed"))
    proc.stdout = _FakeStream(b"", block=True)

    async def fake_exec(*_args: object, **_kwargs: object) -> _FakeProc:
        return proc

    with patch.object(git_context.kaos, "exec", fake_exec):
        result = await _run_git(["status"], ".", timeout=0.05)
    assert result is None
    assert proc.killed is False


@pytest.mark.asyncio
async def test_run_git_drains_stderr_concurrently() -> None:
    """stderr is read to EOF alongside stdout instead of being left unread."""
    proc = _FakeProc()
    proc.stdout = _FakeStream(b"main\n")
    proc.stderr = _FakeStream(b"warning: x\n" * 10)
    stderr_reads: list[int] = []
    original_read = proc.stderr.read

    async def tracking_read(n: int) -> bytes:
        stderr_reads.append(n)
        return await original_read(n)

    proc.stderr.read = tracking_read  # type: ignore[method-assign]
    proc.returncode = 0

    async def fake_exec(*_args: object, **_kwargs: object) -> _FakeProc:
        return proc

    with patch.object(git_context.kaos, "exec", fake_exec):
        result = await _run_git(["branch"], ".")
    assert result == "main"
    assert stderr_reads == [-1]


# --- computer/act.py (C0993 / C0994 / C2037) ---


class _DriverResult:
    def __init__(self, text: str, *, error: bool = False) -> None:
        self.text = text
        self.is_error = error
        self.images: list[object] = []
        self.structured_json = None
        self.raw_json = None


class _RecordingApproval:
    def __init__(self, approved: bool = True) -> None:
        self.calls: list[dict[str, object]] = []
        self._approved = approved

    async def request(self, *args: object, **kwargs: object) -> ApprovalResult:
        self.calls.append({"args": args, "kwargs": kwargs})
        return ApprovalResult(self._approved)


def _output_text(result: object) -> str:
    output = result.output  # type: ignore[attr-defined]
    if isinstance(output, str):
        return output
    return "".join(p.text for p in output if isinstance(p, TextPart))


def _act(approval: object, *, require_approval: bool = True) -> ComputerAct:
    tool = object.__new__(ComputerAct)
    tool._approval = approval  # type: ignore[assignment]
    tool._require_approval = require_approval
    tool._capabilities = set()
    tool._max_dim = 768
    tool._delivery_mode = "background"
    return tool


@pytest.mark.asyncio
async def test_approval_shows_full_script_and_steps() -> None:
    tail = "/* tail marker */"
    script = "// " + "a" * 200 + "\n" + tail
    approval = _RecordingApproval()
    await _act(approval)._maybe_approve(ActParams(script=script))
    display = approval.calls[0]["kwargs"]["display"]  # type: ignore[index]
    assert isinstance(display, list) and len(display) == 1
    assert isinstance(display[0], ShellDisplayBlock)
    assert display[0].command == script

    steps = [{"tool": "click", "args": {"role": "AXButton", "name": f"b{i}"}} for i in range(8)]
    approval = _RecordingApproval()
    await _act(approval)._maybe_approve(ActParams(steps=steps))
    display = approval.calls[0]["kwargs"]["display"]  # type: ignore[index]
    assert tail not in display[0].command
    for i in range(8):
        assert f"b{i}" in display[0].command


@pytest.mark.asyncio
async def test_script_rejects_steps_only_options() -> None:
    approval = _RecordingApproval()
    result = await _act(approval)(ActParams(script="return 1", delivery_mode="foreground"))
    assert result.is_error
    assert approval.calls == []
    result = await _act(approval)(ActParams(script="return 1", foreground_fallback=True))
    assert result.is_error
    assert approval.calls == []


@pytest.mark.asyncio
async def test_act_masks_secure_rows_in_observe_text(monkeypatch: pytest.MonkeyPatch) -> None:
    tree = 'AXWindow "Sign in"\nAXSecureTextField "Password" value="hunter2"\nAXButton "Continue"'

    async def fake_call(_tool: str, _args: dict[str, object]) -> _DriverResult:
        return _DriverResult(tree)

    monkeypatch.setattr(computer_shared, "call", fake_call)
    result = await _act(_RecordingApproval(), require_approval=False)(
        ActParams(steps=[{"tool": "click", "args": {"name": "Continue"}}])
    )
    text = _output_text(result)
    assert "hunter2" not in text
    assert "[secure fields omitted]" in text

    async def failing_call(_tool: str, _args: dict[str, object]) -> _DriverResult:
        return _DriverResult(tree, error=True)

    monkeypatch.setattr(computer_shared, "call", failing_call)
    result = await _act(_RecordingApproval(), require_approval=False)(
        ActParams(steps=[{"tool": "click", "args": {"name": "Continue"}}])
    )
    assert result.is_error
    text = _output_text(result)
    assert "hunter2" not in text


# --- tools/file/glob.py (C1007 / C1009) ---


@pytest.mark.asyncio
async def test_glob_dot_prefixed_recursive_pattern_is_rejected(
    glob_tool: Glob, temp_work_dir: KaosPath
) -> None:
    for pattern in ("**/*.py", "./**/*.py", ".//**/*.py"):
        result = await glob_tool(GlobParams(pattern=pattern))
        assert result.is_error, pattern
        assert result.brief == "Unsafe pattern"
    ok = await glob_tool(GlobParams(pattern="src/**/*.py"))
    assert not ok.is_error


@pytest.mark.asyncio
async def test_glob_relative_path_falls_back_to_canonical_root(
    glob_tool: Glob, temp_work_dir: KaosPath, monkeypatch: pytest.MonkeyPatch
) -> None:
    await (temp_work_dir / "sub").mkdir()
    await (temp_work_dir / "foo.py").write_text("x")
    real_match = temp_work_dir / "foo.py"

    async def fake_glob(_self: KaosPath, _pattern: str, *, case_sensitive: bool = True):  # noqa: ANN202
        yield real_match

    monkeypatch.setattr(KaosPath, "glob", fake_glob)
    result = await glob_tool(GlobParams(pattern="*.py", directory=f"{temp_work_dir}/sub/.."))
    assert not result.is_error, result.message
    assert result.output == "foo.py"


# --- ui/shell/visualize/_live_view.py (C1139 / C1141 / C2073) ---


class _FakeListener:
    def __init__(self, events: asyncio.Queue[object], *, fail_at: int | None = None) -> None:
        self.events = events
        self.fail_at = fail_at
        self.reads = 0
        self.stopped = False

    async def start(self) -> None:
        pass

    async def get(self) -> object:
        self.reads += 1
        if self.fail_at is not None and self.reads >= self.fail_at:
            raise RuntimeError("listener read failed")
        return await self.events.get()

    async def stop(self) -> None:
        self.stopped = True


@pytest.mark.asyncio
async def test_keyboard_handler_failure_keeps_reading_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: asyncio.Queue[object] = asyncio.Queue()
    handled: list[object] = []
    listeners: list[_FakeListener] = []

    def make_listener() -> _FakeListener:
        listener = _FakeListener(events)
        listeners.append(listener)
        return listener

    monkeypatch.setattr(live_view_mod, "KeyboardListener", make_listener)

    async def handler(_listener: object, event: object) -> None:
        handled.append(event)
        if len(handled) == 1:
            raise OSError("pager failed")

    async with _keyboard_listener(handler):  # type: ignore[arg-type]
        await events.put(KeyEvent.CTRL_E)
        await events.put(KeyEvent.ESCAPE)
        for _ in range(100):
            if len(handled) >= 2:
                break
            await asyncio.sleep(0.01)
    assert handled == [KeyEvent.CTRL_E, KeyEvent.ESCAPE]
    assert listeners[0].stopped


@pytest.mark.asyncio
async def test_listener_is_stopped_even_if_keyboard_task_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: asyncio.Queue[object] = asyncio.Queue()
    listeners: list[_FakeListener] = []

    def make_listener() -> _FakeListener:
        listener = _FakeListener(events, fail_at=1)
        listeners.append(listener)
        return listener

    monkeypatch.setattr(live_view_mod, "KeyboardListener", make_listener)

    async def handler(_listener: object, _event: object) -> None:
        pass

    async with _keyboard_listener(handler):  # type: ignore[arg-type]
        await asyncio.sleep(0.05)
    assert listeners[0].stopped


def test_tool_call_part_is_routed_by_tool_call_id() -> None:
    view = _LiveView(StatusUpdate())
    view.append_tool_call(
        ToolCall(id="a", function=ToolCall.FunctionBody(name="Shell", arguments=""))
    )
    view.append_tool_call(
        ToolCall(id="b", function=ToolCall.FunctionBody(name="Shell", arguments=""))
    )
    view.append_tool_call_part(
        ToolCallPart(tool_call_id="a", arguments_part='{"command": "echo a"}')
    )
    assert view._tool_call_blocks["a"]._argument == "echo a"  # type: ignore[attr-defined]
    assert view._tool_call_blocks["b"]._argument is None  # type: ignore[attr-defined]
    # Without an id, fall back to the last opened call.
    view.append_tool_call_part(ToolCallPart(arguments_part='{"command": "echo b"}'))
    assert view._tool_call_blocks["b"]._argument == "echo b"  # type: ignore[attr-defined]


# --- ui/theme.py (C1148 / C2076 / C2077) ---


@pytest.fixture
def _reset_theme():  # noqa: ANN202
    theme_mod.clear_custom_theme()
    theme_mod.set_active_theme("dark")
    yield
    theme_mod.clear_custom_theme()
    theme_mod.set_active_theme("dark")


def test_active_theme_matches_custom_base(_reset_theme: object) -> None:
    theme_mod.set_active_theme("dark")
    theme_mod.set_custom_theme(theme_mod.CustomTheme(name="t", base="light"))
    assert theme_mod.get_active_theme() == "light"


def test_dunder_keys_in_custom_theme_are_ignored(_reset_theme: object) -> None:
    theme_mod.set_custom_theme(
        theme_mod.CustomTheme(
            name="t",
            toolbar={"__doc__": "bold", "cwd": "fg:#abcdef"},
            mcp={"__class__": "fg:#ffffff", "connected": "fg:#00ff00"},
        )
    )
    toolbar = theme_mod.get_toolbar_colors()
    assert toolbar.cwd == "fg:#abcdef"
    mcp = theme_mod.get_mcp_prompt_colors()
    assert mcp.connected == "fg:#00ff00"


# --- utils/diff.py (C0166 / C1157 / C1158) ---


def test_unified_diff_does_not_split_on_form_feed() -> None:
    out = format_unified_diff("a\fb\n", "a\nb\n", "f.py")
    assert "\x0c" in out
    # form feed must stay inside its line, not become a line break
    assert "\x0c\n" not in out
    assert out.count("\n-") == 1


def test_line_ending_only_change_still_produces_blocks() -> None:
    assert _build_diff_blocks_sync("f.py", "a\nb", "a\nb\n")
    assert _build_diff_blocks_sync("f.py", "a\nb\n", "a\r\nb\r\n")


def test_form_feed_and_unicode_separators_are_real_changes() -> None:
    blocks = _build_diff_blocks_sync("f.py", "a\x0cb\n", "a\nb\n")
    assert blocks
    assert "\x0c" in blocks[0].old_text
    assert "\x0c\n" not in blocks[0].old_text
    assert _build_diff_blocks_sync("f.py", "a\u2028b\n", "a\nb\n")


# --- utils/logging.py (C1173 / C1174 / C2081) ---


class _FakeOS:
    def __init__(self, **overrides: object) -> None:
        self._overrides = overrides

    def __getattr__(self, name: str) -> object:
        if name in self._overrides:
            return self._overrides[name]
        return getattr(os, name)


def test_install_rolls_back_when_thread_start_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[object, ...]] = []

    class _BadThread:
        def __init__(self, *args: object, **kwargs: object) -> None:
            pass

        def start(self) -> None:
            raise RuntimeError("can't start new thread")

    fake_os = _FakeOS(
        dup=lambda _fd: 42,
        pipe=lambda: (100, 101),
        dup2=lambda src, dst: calls.append(("dup2", src, dst)),
        close=lambda fd: calls.append(("close", fd)),
    )
    redirector = StderrRedirector()
    monkeypatch.setattr(logging_mod, "os", fake_os)
    monkeypatch.setattr(logging_mod, "threading", SimpleNamespace(Thread=_BadThread))
    with pytest.raises(RuntimeError):
        redirector.install()
    assert ("dup2", 42, 2) in calls  # stderr restored
    assert ("close", 100) in calls  # read end closed
    assert ("close", 101) in calls  # write end closed
    assert redirector._installed is False
    assert redirector._read_fd is None
    assert redirector._thread is None


def test_install_aborts_when_original_fd_cannot_be_saved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail_dup(_fd: int) -> int:
        raise OSError("too many open files")

    calls: list[tuple[object, ...]] = []
    fake_os = _FakeOS(
        dup=fail_dup,
        pipe=lambda: calls.append(("pipe",)) or (100, 101),
        dup2=lambda src, dst: calls.append(("dup2", src, dst)),
        close=lambda fd: calls.append(("close", fd)),
    )
    monkeypatch.setattr(logging_mod, "os", fake_os)
    redirector = StderrRedirector()
    redirector.install()
    assert calls == []
    assert redirector._installed is False


def test_drain_failure_restores_stderr_and_closes_fd(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[object, ...]] = []

    def fail_read(_fd: int, _n: int) -> bytes:
        raise OSError("bad fd")

    fake_os = _FakeOS(
        read=fail_read,
        dup2=lambda src, dst: calls.append(("dup2", src, dst)),
        close=lambda fd: calls.append(("close", fd)),
    )
    monkeypatch.setattr(logging_mod, "os", fake_os)
    redirector = StderrRedirector()
    redirector._installed = True
    redirector._original_fd = 42
    redirector._read_fd = 100
    redirector._drain()
    assert ("dup2", 42, 2) in calls
    assert ("close", 100) in calls
    assert redirector._installed is False


def test_drain_flush_failure_still_closes_read_fd(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[object, ...]] = []
    chunks = [b"partial line", b""]

    def read(_fd: int, _n: int) -> bytes:
        return chunks.pop(0)

    class _FlushFails(StderrRedirector):
        def _log_line(self, line: str) -> None:
            raise RuntimeError("bad level")

    fake_os = _FakeOS(
        read=read,
        dup2=lambda src, dst: calls.append(("dup2", src, dst)),
        close=lambda fd: calls.append(("close", fd)),
    )
    monkeypatch.setattr(logging_mod, "os", fake_os)
    redirector = _FlushFails()
    redirector._read_fd = 100
    redirector._drain()
    assert ("close", 100) in calls


def test_drain_flushes_carriage_return_and_caps_buffer() -> None:
    redirector = StderrRedirector()
    lines: list[str] = []
    redirector._log_line = lines.append  # type: ignore[method-assign]
    remainder = redirector._flush_ready("a\nb\npart")
    assert lines == ["a", "b"]
    assert remainder == "part"
    assert redirector._flush_ready("10%\r20%\r") == ""
    assert lines[-2:] == ["10%", "20%"]
    huge = "x" * (StderrRedirector._MAX_BUFFER_CHARS + 1)
    assert redirector._flush_ready(huge) == ""
    assert lines[-1] == huge


# --- utils/rich/markdown.py (C1184 / C1185) ---


def _render_markdown(text: str, width: int = 80) -> str:
    from rich.console import Console  # noqa: PLC0415

    from kimo_cli.utils.rich.markdown import Markdown  # noqa: PLC0415

    console = Console(width=width, record=True, force_terminal=False)
    segments = list(console.render(Markdown(text)))
    return "".join(segment.text for segment in segments)


def test_html_block_directly_in_container_is_rendered() -> None:
    assert "keepme" in _render_markdown("> <div>keepme</div>\n")
    assert "keepme" in _render_markdown("- <div>keepme</div>\n")


def test_list_lines_respect_available_width() -> None:
    text = "- " + " ".join(["word"] * 20) + "\n\n1. " + " ".join(["item"] * 20) + "\n"
    width = 24
    for line in _render_markdown(text, width=width).split("\n"):
        assert len(line) <= width, (len(line), line)
