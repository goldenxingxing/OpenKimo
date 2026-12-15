"""Tests for per-session foreground shell cwd tracking.

The Shell tool runs each command in the agent's tracked ``runtime.shell_cwd``
and captures the real shell's final ``$PWD`` via a stripped sentinel line. It
must preserve exact shell semantics (short-circuit, subshells, quotes) and must
never mutate the worker process's global cwd or the history message objects.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

from kosong.message import TextPart

from kimo_cli.soul.agent import Runtime
from kimo_cli.tools.shell import Params, Shell


async def test_cd_persists_across_foreground_calls(
    shell_tool: Shell, runtime: Runtime, tmp_path: Path
) -> None:
    sub = tmp_path / "sub"
    sub.mkdir()
    (sub / "marker.txt").write_text("found", encoding="utf-8")
    worker_cwd = Path.cwd()

    first = await shell_tool(Params(command=f'cd "{sub}" && pwd'))
    assert not first.is_error
    assert _normalize_pwd(first.output) == os.path.normpath(str(sub))
    assert "__KIMO_CWD_" not in first.output
    assert str(sub) in first.message
    assert runtime.shell_cwd == str(sub)

    # Next call starts in the persisted cwd without another cd.
    second = await shell_tool(Params(command="cat marker.txt"))
    assert not second.is_error
    assert second.output == "found"

    # The worker process's own cwd is untouched.
    assert Path.cwd() == worker_cwd


async def test_short_circuited_cd_does_not_change_cwd(
    shell_tool: Shell, runtime: Runtime, tmp_path: Path
) -> None:
    sub = tmp_path / "sub"
    sub.mkdir()
    runtime.shell_cwd = str(tmp_path)

    result = await shell_tool(Params(command=f'false && cd "{sub}"'))
    assert result.is_error
    assert runtime.shell_cwd == str(tmp_path)


async def test_subshell_and_quoted_cd_do_not_change_cwd(
    shell_tool: Shell, runtime: Runtime, tmp_path: Path
) -> None:
    sub = tmp_path / "sub"
    sub.mkdir()
    runtime.shell_cwd = str(tmp_path)

    subshell = await shell_tool(Params(command=f'( cd "{sub}" )'))
    assert not subshell.is_error
    assert runtime.shell_cwd == str(tmp_path)

    quoted = await shell_tool(Params(command=f'echo "cd {sub}"'))
    assert not quoted.is_error
    assert quoted.output == f"cd {sub}\n"
    assert runtime.shell_cwd == str(tmp_path)


async def test_failing_cd_reports_error_and_keeps_cwd(
    shell_tool: Shell, runtime: Runtime, tmp_path: Path
) -> None:
    runtime.shell_cwd = str(tmp_path)
    result = await shell_tool(Params(command="cd /no/such/dir && pwd"))
    assert result.is_error
    assert "No such file or directory" in result.output
    assert runtime.shell_cwd == str(tmp_path)


async def test_exit_code_preserved_when_cwd_changes(
    shell_tool: Shell, runtime: Runtime, tmp_path: Path
) -> None:
    sub = tmp_path / "sub"
    sub.mkdir()
    runtime.shell_cwd = str(tmp_path)

    result = await shell_tool(Params(command=f'cd "{sub}" && exit 7'))
    assert result.is_error
    assert "exit code: 7" in result.message
    assert f"[Current working directory: {sub}]" in result.message
    assert runtime.shell_cwd == str(sub)


async def test_large_stdout_streams_and_strips_sentinel(
    shell_tool: Shell, runtime: Runtime, tmp_path: Path
) -> None:
    sub = tmp_path / "sub"
    sub.mkdir()
    runtime.shell_cwd = str(tmp_path)

    result = await shell_tool(Params(command=f'cd "{sub}" && python3 -c \'print("x" * 200000)\''))
    assert not result.is_error
    assert "__KIMO_CWD_" not in result.output
    assert runtime.shell_cwd == str(sub)


async def test_nonexistent_tracked_cwd_falls_back_to_work_dir(
    shell_tool: Shell, runtime: Runtime, tmp_path: Path
) -> None:
    gone = tmp_path / "gone"
    runtime.shell_cwd = str(gone)
    result = await shell_tool(Params(command="pwd"))
    assert not result.is_error
    assert _normalize_pwd(result.output) == os.path.normpath(str(runtime.session.work_dir))


def _normalize_pwd(output: str) -> str:
    """Normalize Git Bash's ``/c/...`` pwd output back to a native path."""
    out = output.strip()
    if sys.platform == "win32" and len(out) >= 3 and out[0] == "/" and out[2] == "/":
        out = f"{out[1].upper()}:{out[2:]}"
    return os.path.normpath(out)


def test_windows_wrap_uses_cygpath_and_parses_windows_cwd(
    shell_tool: Shell, tmp_path: Path
) -> None:
    shell_tool._on_windows = True
    sentinel = shell_tool._new_cwd_sentinel()
    wrapped = shell_tool._wrap_with_cwd_capture("pwd", sentinel)
    assert 'cygpath -w "$PWD"' in wrapped

    raw = f"output\n\n{sentinel}D:\\Users\\alice\\project\n".encode()
    clean, cwd = shell_tool._extract_cwd_sentinel(raw, sentinel)
    assert clean == b"output\n"
    assert cwd == "D:\\Users\\alice\\project"


async def test_wire_soul_side_stamps_copy_without_mutating_part() -> None:
    from kimo_cli.wire import Wire

    part = TextPart(text="hi")
    wire = Wire()
    queue = wire._raw_queue.subscribe()
    wire.soul_side.send(part)
    received = await queue.get()

    assert part.cwd is None
    assert received.cwd == str(Path.cwd())
