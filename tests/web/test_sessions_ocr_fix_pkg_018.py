"""Regression tests for the OCR fix package pkg_018 (session store)."""

from __future__ import annotations

import json
import os
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest

from kimo_cli.session_state import SessionState
from kimo_cli.web.store import sessions as store


def _index_entry(tmp_path: Path, name: str, *, age_days: int = 30) -> Any:
    session_dir = tmp_path / name
    session_dir.mkdir()
    context_file = session_dir / "context.jsonl"
    context_file.write_text("", encoding="utf-8")
    # Keep the file mtime in line with the scanned last_updated: auto-archive
    # re-reads activity from disk and would otherwise see a fresh session.
    stale = time.time() - age_days * 86400
    os.utime(context_file, (stale, stale))
    return store.SessionIndexEntry(
        session_id=uuid4(),
        session_dir=session_dir,
        context_file=context_file,
        work_dir=str(tmp_path),
        work_dir_meta=SimpleNamespace(),  # type: ignore[arg-type]
        last_updated=datetime.now(tz=UTC) - timedelta(days=age_days),
        title="Untitled",
        state=SessionState(),
    )


def _write_wire(session_dir: Path, lines: list[dict[str, Any]]) -> None:
    wire = session_dir / "wire.jsonl"
    wire.write_text("\n".join(json.dumps(line) for line in lines) + "\n", encoding="utf-8")


def _turn_begin(user_input: Any) -> dict[str, Any]:
    return {"message": {"type": "TurnBegin", "payload": {"user_input": user_input}}}


# --------------------------------------------------------------------------- #
# C0186: an invalid user_input only skips its own line
# --------------------------------------------------------------------------- #


def test_derive_title_skips_invalid_line_and_keeps_scanning(tmp_path: Path) -> None:
    entry = _index_entry(tmp_path, "s1")
    _write_wire(
        entry.session_dir,
        [_turn_begin(123), _turn_begin("Second real question")],
    )

    assert store._derive_title_from_wire(entry.session_dir) == "Second real question"


# --------------------------------------------------------------------------- #
# C1289: an empty derived title is never returned
# --------------------------------------------------------------------------- #


def test_derive_title_never_returns_empty_string(tmp_path: Path) -> None:
    entry = _index_entry(tmp_path, "s1")
    _write_wire(entry.session_dir, [_turn_begin("   ")])

    assert store._derive_title_from_wire(entry.session_dir) == "Untitled"


# --------------------------------------------------------------------------- #
# C1290: the placeholder title is not matched by queries
# --------------------------------------------------------------------------- #


def test_placeholder_title_does_not_match_a_query() -> None:
    placeholder = SimpleNamespace(title="Untitled", work_dir="/work/a")
    assert store._entry_matches_query(placeholder, "untitled") is False

    real = SimpleNamespace(title="Untitled Migration", work_dir="/work/a")
    assert store._entry_matches_query(real, "migration") is True

    by_dir = SimpleNamespace(title="Untitled", work_dir="/work/untitled-project")
    assert store._entry_matches_query(by_dir, "untitled") is True


# --------------------------------------------------------------------------- #
# C0187: session_config.json is read once per session
# --------------------------------------------------------------------------- #


def test_build_joint_session_reads_config_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = _index_entry(tmp_path, "s1")
    (entry.session_dir / "session_config.json").write_text(
        json.dumps({"model": "m-1", "agent_name": "reviewer"}), encoding="utf-8"
    )

    calls: list[Path] = []
    real = store._read_session_config

    def counting(session_dir: Path) -> dict[str, Any] | None:
        calls.append(session_dir)
        return real(session_dir)

    monkeypatch.setattr(store, "_read_session_config", counting)

    joint = store._build_joint_session(entry)
    assert joint.model == "m-1"
    assert joint.agent_name == "reviewer"
    assert calls == [entry.session_dir]


# --------------------------------------------------------------------------- #
# C2111: a corrupt state file is never overwritten with blank defaults
# --------------------------------------------------------------------------- #


def test_load_state_for_archive_skips_unreadable_state(tmp_path: Path) -> None:
    entry = _index_entry(tmp_path, "corrupt")
    state_file = entry.session_dir / "state.json"
    state_file.write_text("{not json", encoding="utf-8")
    assert store._load_state_for_archive(entry.session_dir) is None

    state_file.write_text(json.dumps({"owner_id": "u1", "todos": "broken"}), encoding="utf-8")
    assert store._load_state_for_archive(entry.session_dir) is None

    missing = _index_entry(tmp_path, "legacy")
    assert store._load_state_for_archive(missing.session_dir) is not None


def test_auto_archive_does_not_rewrite_a_corrupt_state_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = _index_entry(tmp_path, "corrupt")
    state_file = entry.session_dir / "state.json"
    payload = '{"owner_id": "u1", "custom_title": "mine", "todos": "broken"}'
    state_file.write_text(payload, encoding="utf-8")

    monkeypatch.setattr(store, "_build_sessions_index", lambda: [entry])
    monkeypatch.setattr(store, "_last_auto_archive_time", 0.0)
    monkeypatch.setattr(store, "invalidate_sessions_cache", lambda: None)

    assert store.run_auto_archive() == 0
    assert state_file.read_text(encoding="utf-8") == payload


# --------------------------------------------------------------------------- #
# C1288: one failing session (or a failed scan) does not abort the pass
# --------------------------------------------------------------------------- #


def test_auto_archive_isolates_unexpected_per_session_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bad = _index_entry(tmp_path, "bad")
    good = _index_entry(tmp_path, "good")
    monkeypatch.setattr(store, "_build_sessions_index", lambda: [bad, good])
    monkeypatch.setattr(store, "_last_auto_archive_time", 0.0)
    monkeypatch.setattr(store, "invalidate_sessions_cache", lambda: None)

    saved: list[Path] = []

    def fake_save(_state: SessionState, session_dir: Path) -> None:
        if session_dir == bad.session_dir:
            raise RuntimeError("unexpected")
        saved.append(session_dir)

    monkeypatch.setattr(store, "save_session_state", fake_save)

    assert store.run_auto_archive() == 1
    assert saved == [good.session_dir]


def test_auto_archive_scan_failure_still_advances_throttle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = [1000.0]
    monkeypatch.setattr(store.time, "time", lambda: now[0])
    monkeypatch.setattr(store, "_last_auto_archive_time", 0.0)

    def fail_scan() -> list[Any]:
        raise RuntimeError("scan broke")

    monkeypatch.setattr(store, "_build_sessions_index", fail_scan)

    assert store.run_auto_archive() == 0
    assert store._last_auto_archive_time == 1000.0

    # Within the interval the failed scan is not retried on every request.
    now[0] = 1010.0
    assert store.run_auto_archive() == 0
