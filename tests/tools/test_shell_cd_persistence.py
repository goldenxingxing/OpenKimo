"""Tests for the shell tool's persisted leading ``cd`` handling.

``_apply_leading_cd`` parses top-level ``cd <path>`` segments out of a command
and performs a real ``kaos.chdir`` on the worker process, so that the process
cwd follows the agent and a later ``Path.cwd()`` (injected into wire messages)
reflects where the agent actually is.

These are pure-logic tests: they exercise the parser and the ``kaos.chdir``
effect but never run a real shell command, so they are valid on Windows too.
"""

from __future__ import annotations

import os
from pathlib import Path

from kimo_cli.tools.shell import Shell


async def _run_cd(shell_tool: Shell, command: str) -> tuple[str, Path]:
    """Run _apply_leading_cd, returning ``(remaining, cwd_after)``.

    The worker cwd is restored afterwards so the pytest process is unaffected.
    """
    original = Path.cwd()
    try:
        remaining = await shell_tool._apply_leading_cd(command)
        return remaining, Path.cwd()
    finally:
        os.chdir(original)


async def test_leading_cd_is_persisted(shell_tool: Shell, tmp_path: Path):
    """``cd <dir> && pwd`` drops the cd and applies the cwd change."""
    target = tmp_path / "sub"
    target.mkdir()
    remaining, cwd_after = await _run_cd(shell_tool, f"cd {target} && pwd")
    assert remaining == "pwd"
    assert cwd_after == target


async def test_consecutive_cd_applies_last(shell_tool: Shell, tmp_path: Path):
    """``cd A; cd B; pwd`` persists both and lands on B."""
    a = tmp_path / "a"
    b = tmp_path / "b"
    a.mkdir()
    b.mkdir()
    remaining, cwd_after = await _run_cd(shell_tool, f"cd {a}; cd {b}; pwd")
    assert remaining == "pwd"
    assert cwd_after == b


async def test_failing_cd_is_left_in_place(shell_tool: Shell):
    """A cd to a missing directory is not stripped, so the shell reports it."""
    original = Path.cwd()
    remaining, cwd_after = await _run_cd(shell_tool, "cd /no/such/dir && pwd")
    # The failing cd stays; the shell will surface the error.
    assert remaining == "cd /no/such/dir && pwd"
    assert cwd_after == original


async def test_quoted_cd_not_parsed(shell_tool: Shell):
    """``echo "cd X"`` is not a top-level cd and must not be touched."""
    remaining, _ = await _run_cd(shell_tool, 'echo "cd X"')
    assert remaining == 'echo "cd X"'


async def test_subshell_cd_not_parsed(shell_tool: Shell):
    """A cd inside a subshell ``( cd D )`` is not a top-level segment."""
    remaining, _ = await _run_cd(shell_tool, "( cd D )")
    assert remaining == "( cd D )"


async def test_bare_cd_returns_empty(shell_tool: Shell, tmp_path: Path):
    """A command that is only a persisted cd leaves nothing to run."""
    remaining, cwd_after = await _run_cd(shell_tool, f"cd {tmp_path}")
    assert remaining == ""
    assert cwd_after == tmp_path


async def test_cd_with_semicolon_rejoin(shell_tool: Shell, tmp_path: Path):
    """Non-cd segments rejoin with their original separators."""
    a = tmp_path / "a"
    a.mkdir()
    remaining, _ = await _run_cd(shell_tool, f"cd {a} && echo hi; echo bye")
    # The cd is dropped; the two echoes rejoin with the `&&` and `;` intact.
    assert remaining == "echo hi ; echo bye"


async def test_cd_does_not_touch_cwd_when_absent(shell_tool: Shell):
    """A command with no leading cd leaves the worker cwd unchanged."""
    original = Path.cwd()
    remaining, cwd_after = await _run_cd(shell_tool, "echo hello")
    assert remaining == "echo hello"
    assert cwd_after == original
