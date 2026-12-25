"""Regression tests for src/kimo_cli/soul/fs_checkpoint.py (pkg_009)."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
from pathlib import Path

import pytest

from kimo_cli.soul.fs_checkpoint import FsCheckpointer


async def test_concurrent_probe_awaits_real_outcome(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """C0945: a second caller during the first probe must not see a transient False."""
    cp = FsCheckpointer(tmp_path)
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_probe() -> bool:
        started.set()
        await release.wait()
        return True

    monkeypatch.setattr(cp, "_probe_usable", slow_probe)
    first = asyncio.create_task(cp._ensure_usable())
    await started.wait()
    second = asyncio.create_task(cp._ensure_usable())
    await asyncio.sleep(0.01)
    release.set()
    assert await first is True
    assert await second is True


async def test_cancelled_probe_does_not_disable_checkpointer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """C0945: CancelledError must leave _usable unset so the next call re-probes."""
    cp = FsCheckpointer(tmp_path)
    started = asyncio.Event()

    async def hang() -> bool:
        started.set()
        await asyncio.sleep(30)
        return True

    monkeypatch.setattr(cp, "_probe_usable", hang)
    task = asyncio.create_task(cp._ensure_usable())
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert cp._usable is None

    fresh = FsCheckpointer(tmp_path)
    assert await fresh._ensure_usable() is True


async def test_clean_failure_still_reports_restore(tmp_path: Path) -> None:
    """C0947: a failed `git clean -fd` after a successful reset is still a restore."""
    cp = FsCheckpointer(tmp_path)
    (tmp_path / "a.txt").write_text("v1", encoding="utf-8")
    await cp.snapshot(0)
    (tmp_path / "a.txt").write_text("v2", encoding="utf-8")
    await cp.snapshot(1)
    (tmp_path / "untracked.txt").write_text("leftover", encoding="utf-8")

    original_git = cp._git

    async def failing_clean(*args: str) -> str:
        if args and args[0] == "clean":
            raise RuntimeError("clean failed")
        return await original_git(*args)

    cp._git = failing_clean  # type: ignore[method-assign]
    assert await cp.restore(0) is True
    assert (tmp_path / "a.txt").read_text(encoding="utf-8") == "v1"
    assert list(cp._snapshots) == [0]


def test_malformed_snapshot_entries_are_skipped_individually(tmp_path: Path) -> None:
    """C0948: one bad key or value must not discard the whole map."""
    cp = FsCheckpointer(tmp_path)
    cp._snapshot_file.parent.mkdir(parents=True, exist_ok=True)
    cp._snapshot_file.write_text(
        json.dumps({"0": "abc", "bad": "x", "1": 5, "2": "def"}), encoding="utf-8"
    )
    reloaded = FsCheckpointer(tmp_path)
    assert reloaded._snapshots == {0: "abc", 2: "def"}


async def test_snapshot_map_is_replaced_atomically(tmp_path: Path) -> None:
    """C0948: the map is written via a temp file + os.replace."""
    cp = FsCheckpointer(tmp_path)
    await cp.snapshot(0)
    leftovers = list((tmp_path / ".git").glob(".kimo-checkpoints.*.tmp"))
    assert leftovers == []
    assert json.loads(cp._snapshot_file.read_text(encoding="utf-8")) == {"0": cp._snapshots[0]}


async def test_new_instance_restores_auto_created_repo(tmp_path: Path) -> None:
    """C2028: ownership marker keeps an auto-created repo manageable after restart."""
    cp = FsCheckpointer(tmp_path)
    (tmp_path / "a.txt").write_text("v1", encoding="utf-8")
    await cp.snapshot(0)
    (tmp_path / "a.txt").write_text("v2", encoding="utf-8")
    assert (tmp_path / ".git" / "kimo-checkpoints.owner").is_file()

    resumed = FsCheckpointer(tmp_path)
    assert await resumed.restore(0) is True
    assert (tmp_path / "a.txt").read_text(encoding="utf-8") == "v1"


async def test_user_repo_without_marker_stays_disabled(tmp_path: Path) -> None:
    """C2028: a planted map file alone must not grant clean/restore rights."""
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / ".git" / "kimo-checkpoints.json").write_text(
        json.dumps({"0": "deadbeef"}), encoding="utf-8"
    )
    cp = FsCheckpointer(tmp_path)
    assert await cp._ensure_usable() is False


async def test_cancelled_git_command_kills_process_group(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """C2029: cancelling _run_git must kill git and its descendants."""
    cp = FsCheckpointer(tmp_path)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    pid_file = tmp_path / "pids"
    git_stub = bin_dir / "git"
    git_stub.write_text(
        f'#!/bin/bash\necho $$ >> "{pid_file}"\nsleep 30 &\necho $! >> "{pid_file}"\nwait\n',
        encoding="utf-8",
    )
    git_stub.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")

    task = asyncio.create_task(cp._run_git("status"))
    for _ in range(100):
        if pid_file.exists() and len(pid_file.read_text().split()) >= 2:
            break
        await asyncio.sleep(0.05)
    pids = [int(p) for p in pid_file.read_text().split()]
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    for _ in range(40):
        alive = []
        for pid in pids:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                continue
            alive.append(pid)
        if not alive:
            break
        await asyncio.sleep(0.05)
    assert alive == []
