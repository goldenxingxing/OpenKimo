"""Regression tests for OCR fix package pkg_015 (evolution library items).

Covers: C0096, C0097, C0837, C0838, C0839, C0840, C0841, C2001, C2002.
"""

from __future__ import annotations

import contextlib
import json
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from kimo_cli.config import get_default_config
from kimo_cli.evolution import library


@pytest.fixture
def share(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("KIMO_SHARE_DIR", str(tmp_path))
    return tmp_path


def _config(enabled: bool):
    config = get_default_config()
    config.default_self_evolve = enabled
    return config


def _adopted(share: Path, entry_id: str, append: str | None = None) -> Path:
    d = share / "evolution" / "adopted" / entry_id
    d.mkdir(parents=True, exist_ok=True)
    (d / "meta.json").write_text(json.dumps({"id": entry_id}), encoding="utf-8")
    if append is not None:
        (d / "system_append.md").write_text(append, encoding="utf-8")
    return d


# ---------------------------------------------------------------------------
# C0096: a busy verify_runs lock defers the pass instead of retrying per dir
# ---------------------------------------------------------------------------


def test_c0096_lock_contention_defers_the_whole_pass(share: Path, monkeypatch):
    root = library.verify_runs_dir()
    root.mkdir(parents=True)
    for name in ("r1", "r2", "r3"):
        (root / name).mkdir()

    attempts = 0

    @contextlib.contextmanager
    def busy_lock() -> Iterator[None]:
        nonlocal attempts
        attempts += 1
        raise OSError("lock timeout")
        yield  # pragma: no cover

    monkeypatch.setattr(library, "verify_runs_lock", busy_lock)
    assert library.prune_verify_run_artifacts(keep_days=0) == 0
    assert attempts == 1, "a busy lock must end the pass, not be retried per run dir"


# ---------------------------------------------------------------------------
# C0097: a bad byte in actions.jsonl must not fail the whole audit read
# ---------------------------------------------------------------------------


def test_c0097_read_actions_tolerates_invalid_utf8(share: Path):
    path = library.evolution_dir() / library.ACTIONS_FILE_NAME
    path.parent.mkdir(parents=True)
    good = json.dumps({"ts": 1, "actor": "cli", "action": "adopt", "detail": None})
    path.write_bytes(good.encode() + b"\n" + b'{"ts": 2, "actor": "\xff\xfe"}\n')

    actions = library.read_actions()
    assert any(a.get("action") == "adopt" for a in actions)


# ---------------------------------------------------------------------------
# C0837: a non-UTF8 meta.json must still yield an Entry
# ---------------------------------------------------------------------------


def test_c0837_load_entry_tolerates_invalid_utf8_meta(share: Path):
    d = share / "evolution" / "adopted" / "bad"
    d.mkdir(parents=True)
    (d / "meta.json").write_bytes(b'{"id": "\xff\xfe"}')

    entries = library.list_adopted()
    assert [e.id for e in entries] == ["bad"]


# ---------------------------------------------------------------------------
# C0838 / C2002: generations.json decode errors rebuild; migration is locked
# ---------------------------------------------------------------------------


def test_c0838_load_generations_rebuilds_from_non_utf8(share: Path):
    _adopted(share, "a1")
    path = library.generations_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b'{"generations": "\xff\xfe"}')

    state = library.load_generations()
    assert state["current"] == 1
    assert state["generations"][0]["adopted_ids"] == ["a1"]


def test_c2002_migration_rechecks_under_lock(share: Path):
    _adopted(share, "a1")
    entered = threading.Event()

    @contextlib.contextmanager
    def held_lock() -> Iterator[None]:
        with library._generations_lock():
            yield

    newer = {
        "generations": [
            {"n": 1, "adopted_ids": [], "created_at": 0.0, "note": "old"},
            {"n": 2, "adopted_ids": ["a1"], "created_at": 0.0, "note": "adopt a1"},
        ],
        "current": 2,
        "disabled_ids": [],
    }

    def writer() -> None:
        with held_lock():
            entered.set()
            time.sleep(0.3)
            library.save_generations(newer)

    t = threading.Thread(target=writer)
    t.start()
    entered.wait(2)
    try:
        state = library.load_generations()
    finally:
        t.join(5)
    assert state["current"] == 2, "migration must not overwrite a concurrently committed state"


def test_c2002_generations_lock_is_reentrant(share: Path):
    result: list[dict] = []

    def worker() -> None:
        with library._generations_lock():
            # A nested acquire from the same thread must not deadlock.
            result.append(library.load_generations())

    t = threading.Thread(target=worker, daemon=True)
    t.start()
    t.join(3)
    assert not t.is_alive()
    assert result == [{"generations": [], "current": 0, "disabled_ids": []}]


# ---------------------------------------------------------------------------
# C0839: an unreadable PATCH_ENV_VAR override must not fall back to adopted
# ---------------------------------------------------------------------------


def test_c0839_unreadable_patch_override_returns_none(share: Path, monkeypatch):
    _adopted(share, "a1", append="adopted prompt")
    monkeypatch.setenv(library.PATCH_ENV_VAR, str(share / "missing.md"))
    assert library.applied_system_append(_config(True)) is None


def test_c0839_patch_override_with_invalid_utf8_returns_none(share: Path, monkeypatch):
    _adopted(share, "a1", append="adopted prompt")
    patch = share / "patch.md"
    patch.write_bytes(b"\xff\xfe")
    monkeypatch.setenv(library.PATCH_ENV_VAR, str(patch))
    assert library.applied_system_append(_config(True)) is None


# ---------------------------------------------------------------------------
# C0840: adopt_proposal refuses symlinked / traversing proposals
# ---------------------------------------------------------------------------


def test_c0840_adopt_refuses_symlinked_proposal(share: Path, tmp_path: Path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "PROPOSAL.md").write_text("secret", encoding="utf-8")
    proposals = library.proposals_dir()
    proposals.mkdir(parents=True, exist_ok=True)
    (proposals / "evil").symlink_to(outside, target_is_directory=True)

    with pytest.raises(ValueError):
        library.adopt_proposal("evil", None)
    assert (outside / "PROPOSAL.md").exists()
    assert not (library.adopted_dir() / "evil").exists()


@pytest.mark.parametrize("bad_id", ["../escape", "a/b", "..", ".hidden"])
def test_c0840_adopt_rejects_non_single_segment_ids(share: Path, bad_id: str):
    library.proposals_dir().mkdir(parents=True, exist_ok=True)
    with pytest.raises(ValueError):
        library.adopt_proposal(bad_id, None)


# ---------------------------------------------------------------------------
# C0841: a failed adopt also undoes the EXPERIENCE.md entry
# ---------------------------------------------------------------------------


def test_c0841_failed_adopt_truncates_experience_entry(share: Path, monkeypatch):
    d = library.proposals_dir() / "p1"
    d.mkdir(parents=True)
    (d / "meta.json").write_text(json.dumps({"id": "p1", "status": "proposed"}), encoding="utf-8")
    (d / "PROPOSAL.md").write_text("because", encoding="utf-8")
    library.append_experience("## existing entry\n")
    before = library.experience_file().read_text(encoding="utf-8")

    def boom(_adopted_id: str) -> int:
        raise OSError("generations write failed")

    monkeypatch.setattr(library, "record_adoption", boom)
    with pytest.raises(OSError):
        library.adopt_proposal("p1", None)

    assert library.experience_file().read_text(encoding="utf-8") == before
    assert (library.proposals_dir() / "p1").is_dir()
    assert not (library.adopted_dir() / "p1").exists()
    meta = json.loads((library.proposals_dir() / "p1" / "meta.json").read_text(encoding="utf-8"))
    assert meta["status"] == "proposed"


# ---------------------------------------------------------------------------
# C2001: records.jsonl parsing tolerates bad bytes, non-objects, bad tasks
# ---------------------------------------------------------------------------


def test_c2001_parse_records_tolerates_corrupt_lines(share: Path):
    d = share / "sessions" / "s1" / "evolution"
    d.mkdir(parents=True)
    good = json.dumps({"task": "fix tests", "outcome": "completed", "input_tokens": 3})
    lines = [
        good,
        "null",
        "123",
        "[1, 2]",
        json.dumps({"task": {"nested": True}, "outcome": "failed"}),
        json.dumps({"task": "bad task type", "outcome": "failed", "delivery": "x"}),
        "not json",
    ]
    payload = ("\n".join(lines) + "\n").encode() + b'{"task": "\xff\xfe"}\n'
    (d / "records.jsonl").write_bytes(payload)

    records = library.iter_session_records(share / "sessions")
    tasks = [r.task for r in records]
    assert "fix tests" in tasks
    assert "bad task type" in tasks
    assert all(t is None or isinstance(t, str) for t in tasks)
    groups = library.task_groups(records, pattern="fix")
    assert [g[0] for g in groups] == ["fix tests"]
