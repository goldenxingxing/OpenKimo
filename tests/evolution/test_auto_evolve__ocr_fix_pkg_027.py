"""Regression tests for the OCR fix package pkg_027 (evolution/auto_evolve)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from kimo_cli.config import get_default_config
from kimo_cli.evolution import auto_evolve, library


@pytest.fixture
def share(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("KIMO_SHARE_DIR", str(tmp_path))
    return tmp_path


def _config(enabled: bool = True, min_evidence: int = 3, cooldown_s: int = 0):
    config = get_default_config()
    config.default_self_evolve = enabled
    config.evolution_auto_min_evidence = min_evidence
    config.evolution_auto_cooldown_s = cooldown_s
    return config


def _record(task: str, outcome: str = "completed") -> str:
    return (
        json.dumps(
            {
                "ts": 1.0,
                "mode": "agent",
                "outcome": outcome,
                "steps": 1,
                "duration_ms": 100,
                "input_tokens": 10,
                "output_tokens": 5,
                "reasoning_tokens": 0,
                "task": task,
            }
        )
        + "\n"
    )


def _seed(root: Path, tasks: list[str], *, outcome: str = "completed") -> None:
    d = root / "evolution"
    d.mkdir(parents=True, exist_ok=True)
    with open(d / "records.jsonl", "a", encoding="utf-8") as f:
        for task in tasks:
            f.write(_record(task, outcome))


def _register_work_dir(share: Path, work_dir: Path) -> None:
    (share / "kimo.json").write_text(
        json.dumps({"work_dirs": [{"path": str(work_dir), "kaos": "local"}]}),
        encoding="utf-8",
    )


class _Proposal:
    def __init__(self, entry: library.Entry) -> None:
        self.entry = entry


def _make_proposal(share: Path, proposal_id: str = "p1") -> library.Entry:
    path = library.proposals_dir() / proposal_id
    path.mkdir(parents=True, exist_ok=True)
    meta = {"id": proposal_id, "status": "proposed", "created_at": 1.0}
    (path / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
    return library.Entry(id=proposal_id, path=path, meta=meta)


# --------------------------------------------------------------------------- #
# C0830: records in another registered work dir count for the preflight
# --------------------------------------------------------------------------- #


def test_preflight_sees_records_in_another_registered_work_dir(
    share: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    other = tmp_path / "other-wd"
    _seed(other / "session-data" / "s1", ["hello", "hello", "hello"])
    _register_work_dir(share, other)
    called: list[str] = []

    async def _fake_propose(*args, **kwargs):
        called.append("propose")
        raise RuntimeError("stub: no LLM in unit tests")

    monkeypatch.setattr(auto_evolve.editor, "propose", _fake_propose)
    current = tmp_path / "current-wd"
    current.mkdir()

    result = asyncio.run(auto_evolve.auto_evolve_maybe(_config(), work_dir=current))

    assert called == ["propose"]
    assert result.skip_reason is None
    assert "RuntimeError" in (result.error or "")


# --------------------------------------------------------------------------- #
# C0831: side-effect / context-dependent tasks do not pass the preflight
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("task", ["部署到生产环境", "继续", "git push origin main"])
def test_unsafe_tasks_do_not_pass_the_preflight(
    share: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, task: str
):
    _seed(share / "sessions" / "app-session", [task, task, task])
    called = False

    async def _fake_propose(*args, **kwargs):
        nonlocal called
        called = True
        raise AssertionError("propose must not run without a replayable task")

    monkeypatch.setattr(auto_evolve.editor, "propose", _fake_propose)

    result = asyncio.run(auto_evolve.auto_evolve_maybe(_config()))

    assert called is False
    assert result.attempted is False
    assert "insufficient_evidence" in (result.skip_reason or "")
    assert "0 replayable tasks" in (result.skip_reason or "")


def test_safe_completed_tasks_still_pass_the_preflight(
    share: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    _seed(share / "sessions" / "app-session", ["add unit tests", "fix typo", "explain module"])

    async def _fake_propose(*args, **kwargs):
        raise RuntimeError("stub: no LLM in unit tests")

    monkeypatch.setattr(auto_evolve.editor, "propose", _fake_propose)

    result = asyncio.run(auto_evolve.auto_evolve_maybe(_config()))

    assert result.skip_reason is None
    assert "RuntimeError" in (result.error or "")


# --------------------------------------------------------------------------- #
# C2000: annotation re-resolves the entry (adopted meanwhile) and merges meta
# --------------------------------------------------------------------------- #


def test_annotation_merges_into_an_entry_adopted_during_verify(
    share: Path, monkeypatch: pytest.MonkeyPatch
):
    _seed(share / "sessions" / "app-session", ["add unit tests", "fix typo", "explain module"])
    entry = _make_proposal(share, "p-adopt")
    adopted_path = library.adopted_dir() / "p-adopt"
    evidence_file = share / "evidence.json"
    evidence_file.write_text(json.dumps({"overall_verdict_suggestion": "candidate_better"}))

    async def _fake_propose(*args, **kwargs):
        return _Proposal(entry)

    async def _fake_verify(*args, **kwargs):
        # A human adopts while verify runs: proposals/<id> -> adopted/<id>,
        # meta rewritten with status/adopted_at.
        library.adopted_dir().mkdir(parents=True, exist_ok=True)
        entry.path.rename(adopted_path)
        meta = {"id": "p-adopt", "status": "adopted", "adopted_at": 42.0}
        (adopted_path / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
        return evidence_file

    monkeypatch.setattr(auto_evolve.editor, "propose", _fake_propose)
    monkeypatch.setattr(auto_evolve.verify, "verify", _fake_verify)

    result = asyncio.run(auto_evolve.auto_evolve_maybe(_config()))

    assert result.verified is True
    assert result.error is None
    assert result.verdict == "candidate_better"
    meta = json.loads((adopted_path / "meta.json").read_text(encoding="utf-8"))
    assert meta["status"] == "adopted"
    assert meta["adopted_at"] == 42.0
    assert meta["auto_verdict"] == "candidate_better"
    assert "auto_verified_at" in meta
    assert not entry.path.exists()


def test_annotation_is_skipped_when_the_entry_is_gone(share: Path, monkeypatch: pytest.MonkeyPatch):
    _seed(share / "sessions" / "app-session", ["add unit tests", "fix typo", "explain module"])
    entry = _make_proposal(share, "p-gone")
    evidence_file = share / "evidence.json"
    evidence_file.write_text(json.dumps({"overall_verdict_suggestion": "inconclusive"}))

    async def _fake_propose(*args, **kwargs):
        return _Proposal(entry)

    async def _fake_verify(*args, **kwargs):
        # Deleted outright while verify ran.
        for child in entry.path.iterdir():
            child.unlink()
        entry.path.rmdir()
        return evidence_file

    monkeypatch.setattr(auto_evolve.editor, "propose", _fake_propose)
    monkeypatch.setattr(auto_evolve.verify, "verify", _fake_verify)

    result = asyncio.run(auto_evolve.auto_evolve_maybe(_config()))

    assert result.verified is True
    assert result.error is None
    assert result.verdict == "inconclusive"
