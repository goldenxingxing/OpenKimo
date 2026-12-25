"""Phase 2 batch 4c: scan deadline drilled into iter_wire_events (C1982)."""

from __future__ import annotations

import itertools
import json
import time
from pathlib import Path
from typing import Any

import pytest

from kimo_cli.analytics import skill_usage
from kimo_cli.analytics.wire_scan import iter_wire_events
from kimo_cli.metadata import Metadata, WorkDirMeta, save_metadata


@pytest.fixture(autouse=True)
def _clear_caches():
    skill_usage.reset_cache()
    yield
    skill_usage.reset_cache()


def _tool_call(call_id: str, path: str) -> dict[str, Any]:
    return {
        "type": "function",
        "id": call_id,
        "function": {"name": "ReadFile", "arguments": json.dumps({"path": path})},
        "extras": None,
    }


def _write_wire(path: Path, n_events: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [json.dumps({"type": "metadata", "protocol_version": "1"})]
    now = time.time()
    for i in range(n_events):
        lines.append(
            json.dumps(
                {
                    "timestamp": now,
                    "message": {"type": "ToolCall", "payload": _tool_call(f"c{i}", "/x/SKILL.md")},
                }
            )
        )
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_iter_wire_events_honours_an_expired_deadline(tmp_path: Path) -> None:
    wire = tmp_path / "wire.jsonl"
    _write_wire(wire, 5)
    events = list(iter_wire_events(wire, deadline=time.time() - 1.0))
    assert events == []


def test_iter_wire_events_stops_when_check_abort_turns_true(tmp_path: Path) -> None:
    wire = tmp_path / "wire.jsonl"
    _write_wire(wire, 5)
    calls = itertools.count()

    def abort_after_three() -> bool:
        return next(calls) >= 3

    events = list(iter_wire_events(wire, check_abort=abort_after_three))
    # The header line is consumed first, then two events; the fourth check
    # aborts before the third event is read.
    assert len(events) == 2


def test_scan_session_reports_abort_and_yields_no_late_events(tmp_path: Path) -> None:
    session_dir = tmp_path / "sess"
    _write_wire(session_dir / "wire.jsonl", 10)
    per_skill, aborted = skill_usage._scan_session(
        session_dir, static_roots={("skills",)}, deadline=time.time() - 1.0
    )
    assert aborted is True
    assert per_skill == {}


def test_build_skill_usage_marks_truncated_and_does_not_memoise_partial_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("KIMO_SHARE_DIR", str(tmp_path / "share"))
    work_dir = tmp_path / "project"
    work_dir.mkdir(parents=True, exist_ok=True)
    metadata = Metadata(work_dirs=[WorkDirMeta(path=str(work_dir))])
    save_metadata(metadata)
    sessions_dir = metadata.work_dirs[0].sessions_dir
    _write_wire(sessions_dir / "sess-1" / "wire.jsonl", 400)

    # A deterministic advancing clock: every time.time() call adds 0.05s, so
    # the 0.2s budget expires mid-file (the wire has far more than 64 lines).
    base = time.time()
    ticks = itertools.count()
    monkeypatch.setattr(skill_usage.time, "time", lambda: base + next(ticks) * 0.05)
    monkeypatch.setattr(skill_usage, "_SCAN_BUDGET_SEC", 0.2)

    report = skill_usage.build_skill_usage(days=30, refresh=True)

    assert report["scanned"]["truncated"] is True
    # The aborted scan is a prefix of the file, so it must not be memoised.
    assert len(skill_usage._file_memo) == 0
