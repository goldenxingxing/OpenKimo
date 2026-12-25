"""Regression tests for evolution/verify.py items of OCR fix package pkg_001.

Covers: C0842 (per-proposal cross-process verify lock), C0844 (symmetric
improvement/regression thresholds), C2003 (child process group killed on
cancellation) and C2221 (record lookup scoped to the child's own workspace).
"""

from __future__ import annotations

import asyncio
import json
import os
import signal
import time
from pathlib import Path

import pytest

from kimo_cli.config import get_default_config
from kimo_cli.evolution import library, verify


@pytest.fixture
def share(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("KIMO_SHARE_DIR", str(tmp_path))
    return tmp_path


def _record(outcome: str = "completed", steps: int = 5, total: int = 150) -> verify.RunRecord:
    return verify.RunRecord(outcome=outcome, steps=steps, input_tokens=total, output_tokens=0)


def _records_line(task: str, tokens: int = 100, steps: int = 5) -> str:
    return json.dumps(
        {
            "outcome": "completed",
            "steps": steps,
            "input_tokens": tokens,
            "output_tokens": tokens // 2,
            "reasoning_tokens": 0,
            "duration_ms": 10,
            "task": task,
        }
    )


# ------------------------------------------------------------------- C0844


def test_c0844_conflicting_metrics_are_inconclusive() -> None:
    # +80% tokens but one step fewer: used to be a candidate win.
    ev = verify.compare("t", _record(total=100, steps=5), _record(total=180, steps=4))
    assert ev.verdict_suggestion == "inconclusive"
    # -5% tokens but five more steps: used to be a candidate win.
    ev = verify.compare("t", _record(total=100, steps=5), _record(total=95, steps=10))
    assert ev.verdict_suggestion == "inconclusive"


def test_c0844_thresholds_are_symmetric() -> None:
    worse_tokens_one_more_step = verify.compare(
        "t", _record(total=100, steps=5), _record(total=104, steps=6)
    )
    better_tokens_one_fewer_step = verify.compare(
        "t", _record(total=100, steps=6), _record(total=96, steps=5)
    )
    assert worse_tokens_one_more_step.verdict_suggestion == "baseline_looks_better"
    assert better_tokens_one_fewer_step.verdict_suggestion == "candidate_looks_better"


# ------------------------------------------------------------------- C2221


def test_c2221_record_lookup_is_scoped_to_child_workspace(share: Path, tmp_path: Path) -> None:
    cwd = tmp_path / "cwd"
    own = cwd / "session-data" / "s-own" / "evolution"
    own.mkdir(parents=True)
    snap = verify._records_snapshot(cwd)  # noqa: SLF001 - taken before the run
    own_record = own / "records.jsonl"
    own_record.write_text(_records_line("own task", tokens=111) + "\n", encoding="utf-8")

    # An unrelated concurrent session with a NEWER record in the global root.
    other = share / "sessions" / "other" / "evolution"
    other.mkdir(parents=True)
    other_record = other / "records.jsonl"
    other_record.write_text(_records_line("other task", tokens=999) + "\n", encoding="utf-8")
    future = time.time() + 10
    os.utime(other_record, (future, future))

    record = verify._read_newest_record(snap, 0.0, cwd)  # noqa: SLF001

    assert record is not None
    assert record.input_tokens == 111


# ------------------------------------------------------------------- C2003


@pytest.mark.asyncio
async def test_c2003_cancellation_kills_process_group(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _NeverProc:
        pid = 424242
        returncode: int | None = None
        killed = False

        async def wait(self) -> int:
            while not self.killed:
                await asyncio.sleep(0.01)
            self.returncode = -9
            return -9

        def kill(self) -> None:
            self.killed = True

    proc = _NeverProc()

    async def fake_exec(*args, **kwargs):
        return proc

    killed: list[tuple[int, int]] = []

    def fake_killpg(pid: int, sig: int) -> None:
        killed.append((pid, sig))
        proc.killed = True

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(os, "killpg", fake_killpg)

    task = asyncio.create_task(
        verify._subprocess_runner("a task", {}, tmp_path / "cwd", tmp_path / "run.out")  # noqa: SLF001
    )
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert killed == [(proc.pid, signal.SIGKILL)]


# ------------------------------------------------------------------- C0842


@pytest.mark.asyncio
async def test_c0842_concurrent_verify_for_same_proposal_is_serialized(share: Path) -> None:
    d = share / "sessions" / "s1" / "evolution"
    d.mkdir(parents=True)
    (d / "records.jsonl").write_text(
        "\n".join([_records_line("fix the bug"), _records_line("fix the bug")]) + "\n",
        encoding="utf-8",
    )
    proposal = share / "evolution" / "proposals" / "prop1"
    proposal.mkdir(parents=True)
    library.save_meta(proposal, {"id": "prop1", "status": "proposed"})

    config = get_default_config()
    config.default_self_evolve = True

    active = 0
    max_active = 0

    async def slow_runner(task, env_extra, cwd, out_file):
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        await asyncio.sleep(0.05)
        active -= 1
        return verify.RunRecord(outcome="completed", steps=5, input_tokens=100)

    results = await asyncio.gather(
        verify.verify(config, "prop1", limit=1, runner=slow_runner),
        verify.verify(config, "prop1", limit=1, runner=slow_runner),
    )

    assert all(p.exists() for p in results)
    # The second verify must not run its baseline/candidate while the first
    # one is still active (it would wipe the first run's trees).
    assert max_active == 1
