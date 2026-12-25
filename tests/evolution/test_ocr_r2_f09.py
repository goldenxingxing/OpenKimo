"""Regression tests for F09: auto-evolve cooldown and evolution library locking/rollback."""

from __future__ import annotations

import asyncio
import inspect
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from kimo_cli.config import get_default_config
from kimo_cli.evolution import auto_evolve, library


@pytest.fixture
def share(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("KIMO_SHARE_DIR", str(tmp_path))
    return tmp_path


def _config(*, enabled: bool = True, min_evidence: int = 3, cooldown_s: int = 1800):
    config = get_default_config()
    config.default_self_evolve = enabled
    config.evolution_auto_min_evidence = min_evidence
    config.evolution_auto_cooldown_s = cooldown_s
    return config


def _make_proposal(share: Path, pid: str) -> Path:
    p = share / "evolution" / "proposals" / pid
    p.mkdir(parents=True)
    library.save_meta(p, {"id": pid, "status": "proposed", "created_at": 1.0})
    (p / "system_append.md").write_text(f"guidance {pid}", encoding="utf-8")
    return p


# --- R84 --------------------------------------------------------------------


def test_insufficient_evidence_does_not_advance_cooldown(share: Path) -> None:
    config = _config(min_evidence=3, cooldown_s=1800)
    first = asyncio.run(auto_evolve.auto_evolve_maybe(config))
    assert first.attempted is False
    assert "insufficient_evidence" in (first.skip_reason or "")
    state = auto_evolve.get_state()
    assert "last_cycle_end" not in state
    assert state.get("last_skip_reason") == first.skip_reason

    # Repeated turn-end dispatches must reach the evidence preflight again rather
    # than being trapped behind a fresh cooldown window.
    second = asyncio.run(auto_evolve.auto_evolve_maybe(config))
    assert "cooldown" not in (second.skip_reason or "")
    assert "insufficient_evidence" in (second.skip_reason or "")


def test_real_cycle_error_still_advances_cooldown(
    share: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _boom(*args, **kwargs):
        raise RuntimeError("propose failed")

    monkeypatch.setattr(auto_evolve.editor, "propose", _boom)
    monkeypatch.setattr(
        auto_evolve,
        "_iter_all_records",
        lambda work_dir=None: [SimpleNamespace(outcome="completed", task="t") for _ in range(3)],
    )
    result = asyncio.run(auto_evolve.auto_evolve_maybe(_config(cooldown_s=1800)))
    assert result.error is not None
    assert result.skip_reason is None
    assert auto_evolve.get_state().get("last_cycle_end", 0) > 0


# --- R86 --------------------------------------------------------------------


def test_generations_lock_windows_branch_uses_cross_process_byte_lock() -> None:
    source = inspect.getsource(library)
    win_block = source.split('if sys.platform.startswith("win"):', 1)[1].split("else:", 1)[0]
    assert "msvcrt.locking" in win_block
    assert "msvcrt.LK_LOCK" in win_block
    assert "msvcrt.LK_UNLCK" in win_block
    assert '".lock"' in win_block
    assert "with _generations_lock_inner" in win_block


def test_generations_lock_still_serializes_record_adoption(share: Path) -> None:
    for i in range(4):
        _make_proposal(share, f"p{i}")
        library.adopt_proposal(f"p{i}", None)
    state = library.load_generations()
    assert len(state["generations"]) == 4
    assert library.current_adopted_ids() == ["p0", "p1", "p2", "p3"]
    lock_file = share / "evolution" / "generations.json.lock"
    assert lock_file.exists()


# --- R87 --------------------------------------------------------------------


def test_failed_adopt_restores_meta_and_leaves_no_ledger_reference(
    share: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_proposal(share, "p1")

    def _fail_experience(text: str) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(library, "append_experience", _fail_experience)

    with pytest.raises(OSError, match="disk full"):
        library.adopt_proposal("p1", None)

    src = share / "evolution" / "proposals" / "p1"
    dst = share / "evolution" / "adopted" / "p1"
    assert src.is_dir()
    assert not dst.exists()

    meta = json.loads((src / "meta.json").read_text(encoding="utf-8"))
    assert meta["status"] == "proposed"
    assert "adopted_at" not in meta
    assert [e.id for e in library.list_proposals()] == ["p1"]
    assert all(e.meta.get("status") != "adopted" for e in library.list_proposals())

    ledger_path = share / "evolution" / "generations.json"
    if ledger_path.exists():
        ledger = json.loads(ledger_path.read_text(encoding="utf-8"))
        for generation in ledger["generations"]:
            assert "p1" not in generation["adopted_ids"]
    assert library.current_adopted_ids() == []
