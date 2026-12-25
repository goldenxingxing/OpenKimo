"""Regression tests for src/kimo_cli/tools/file/write.py (pkg_009)."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest

from kimo_cli.soul.agent import Runtime
from kimo_cli.soul.approval import Approval, ApprovalResult
from kimo_cli.tools.file.write import Params, WriteFile
from kimo_cli.wiki.manager import WikiManager


def _tool(builtin_args, wiki=None, approval=None) -> WriteFile:
    runtime = SimpleNamespace(builtin_args=builtin_args, additional_dirs=[], wiki=wiki)

    class _Auto:
        async def request(self, *_args, **_kwargs):
            return ApprovalResult(approved=True)

    return WriteFile(cast("Runtime", runtime), cast("Approval", approval or _Auto()))


class _ChangingApproval:
    def __init__(self, mutate):
        self._mutate = mutate

    async def request(self, *_args, **_kwargs):
        self._mutate()
        return ApprovalResult(approved=True)


async def test_directory_target_is_rejected_before_reading(builtin_args, temp_work_dir) -> None:
    """C1035: non-regular targets get a clear error instead of hanging/reading."""
    directory = Path(str(temp_work_dir)) / "adir"
    directory.mkdir()
    tool = _tool(builtin_args)
    result = await asyncio.wait_for(tool(Params(path=str(directory), content="x")), timeout=5)
    assert result.is_error
    assert "not a regular file" in result.message


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs FIFOs")
async def test_fifo_target_is_rejected_without_blocking(builtin_args, temp_work_dir) -> None:
    fifo = Path(str(temp_work_dir)) / "afifo"
    os.mkfifo(fifo)
    tool = _tool(builtin_args)
    result = await asyncio.wait_for(tool(Params(path=str(fifo), content="x")), timeout=5)
    assert result.is_error
    assert "not a regular file" in result.message


async def test_crlf_only_edit_during_approval_is_detected(builtin_args, temp_work_dir) -> None:
    """C1032: text that only differs in line endings must not compare equal."""
    target = Path(str(temp_work_dir)) / "crlf.txt"
    target.write_bytes(b"line1\r\nline2\r\n")

    def mutate() -> None:
        target.write_bytes(b"line1\nline2\n")

    tool = _tool(builtin_args, approval=_ChangingApproval(mutate))
    result = await tool(Params(path=str(target), content="new"))
    assert result.is_error
    assert "changed after approval" in result.message
    assert target.read_bytes() == b"line1\nline2\n"


async def test_invalid_byte_swap_during_approval_is_detected(builtin_args, temp_work_dir) -> None:
    target = Path(str(temp_work_dir)) / "bytes.bin"
    target.write_bytes(b"a\xffb")

    def mutate() -> None:
        target.write_bytes(b"a\xfeb")

    tool = _tool(builtin_args, approval=_ChangingApproval(mutate))
    result = await tool(Params(path=str(target), content="new"))
    assert result.is_error
    assert "changed after approval" in result.message
    assert target.read_bytes() == b"a\xfeb"


async def test_atomic_replace_during_approval_is_refused(builtin_args, temp_work_dir) -> None:
    """C2048: write-temp-then-rename (new inode) must be refused, not clobbered."""
    target = Path(str(temp_work_dir)) / "atomic.txt"
    target.write_text("original", encoding="utf-8")

    def mutate() -> None:
        replacement = target.with_name("replacement.txt")
        replacement.write_text("external edit", encoding="utf-8")
        os.replace(replacement, target)

    tool = _tool(builtin_args, approval=_ChangingApproval(mutate))
    result = await tool(Params(path=str(target), content="mine"))
    assert result.is_error
    assert "changed after approval" in result.message
    assert target.read_text(encoding="utf-8") == "external edit"


async def test_deletion_during_approval_is_refused(builtin_args, temp_work_dir) -> None:
    target = Path(str(temp_work_dir)) / "deleted.txt"
    target.write_text("original", encoding="utf-8")
    tool = _tool(builtin_args, approval=_ChangingApproval(target.unlink))
    result = await tool(Params(path=str(target), content="mine"))
    assert result.is_error
    assert "changed after approval" in result.message
    assert not target.exists()


async def test_parent_swap_outside_workspace_is_refused(
    builtin_args, temp_work_dir, tmp_path: Path
) -> None:
    """C1033: EDIT_OUTSIDE targets are re-verified against the approved location."""
    outside = tmp_path / "outside_dir"
    outside.mkdir()
    redirect = tmp_path / "redirect_dir"
    redirect.mkdir()
    target = outside / "new.txt"

    def mutate() -> None:
        outside.rename(tmp_path / "outside_moved")
        outside.symlink_to(redirect, target_is_directory=True)

    tool = _tool(builtin_args, approval=_ChangingApproval(mutate))
    result = await tool(Params(path=str(target), content="payload"))
    assert result.is_error
    assert result.brief == "Path changed"
    assert not (redirect / "new.txt").exists()


async def test_non_wiki_failure_message_is_not_wiki_policy(
    builtin_args, temp_work_dir, tmp_path: Path
) -> None:
    """C1034: ordinary failures must not be reported as Wiki policy."""
    manager = WikiManager(tmp_path / "wiki", wal=False)
    try:
        work = Path(str(temp_work_dir))
        original = work / "orig.txt"
        original.write_text("v1", encoding="utf-8")
        hardlink = work / "hardlink.txt"
        os.link(original, hardlink)
        tool = _tool(builtin_args, wiki=manager)
        result = await tool(Params(path=str(hardlink), content="v2"))
        assert result.is_error
        assert "Wiki tool" not in result.message
        assert "Failed to write" in result.message

        inside = manager.layout.index
        blocked = await tool(Params(path=str(inside), content="blocked"))
        assert blocked.is_error
        assert "Wiki tool" in blocked.message
    finally:
        manager.close()
