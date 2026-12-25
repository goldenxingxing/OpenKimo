"""Phase 2 batch 2b — C0766: skill-usage windowing must clip metadata too.

``_Agg.clipped`` used to copy ``first_used`` / ``last_used`` / ``sessions`` /
``users`` / ``paths`` / ``roots`` verbatim, so a window inherited timestamps and
files from days it excluded, and ``bump`` refreshed the time range for counters
that are not invocations at all (errors, resource reads).
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import pytest

from kimo_cli.analytics import skill_usage
from kimo_cli.metadata import Metadata, WorkDirMeta, save_metadata

DAY = 86400.0
DAY1 = "2026-12-20"
DAY2 = "2026-12-22"


@pytest.fixture(autouse=True)
def _clear_caches():
    skill_usage.reset_cache()
    yield
    skill_usage.reset_cache()


def _wire(path: Path, records: list[tuple[float, str, dict[str, Any]]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [json.dumps({"type": "metadata", "protocol_version": "1"})]
    for ts, msg_type, payload in records:
        lines.append(
            json.dumps({"timestamp": ts, "message": {"type": msg_type, "payload": payload}})
        )
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _read_file(call_id: str, path: str) -> dict[str, Any]:
    return {
        "type": "function",
        "id": call_id,
        "function": {"name": "ReadFile", "arguments": json.dumps({"path": path})},
        "extras": None,
    }


# ---------------------------------------------------------------------------
# _Agg unit behaviour
# ---------------------------------------------------------------------------


def test_clipping_drops_timestamps_sessions_paths_and_roots_of_excluded_days() -> None:
    agg = skill_usage._Agg()
    agg.bump("read", 100.0, day=DAY1, origin="main", session="s-day1")
    agg.note_path(DAY1, "/old/.claude/skills/alpha/SKILL.md", ("/", "old"))
    agg.bump("slash", 200.0, day=DAY2, origin="explore", session="s-day2")
    agg.note_path(DAY2, "/new/.claude/skills/alpha/SKILL.md", ("/", "new"))

    clipped = agg.clipped({DAY2})

    assert clipped is not None
    assert clipped.first_used == 200.0
    assert clipped.last_used == 200.0
    assert clipped.sessions == {"s-day2"}
    assert clipped.paths == {"/new/.claude/skills/alpha/SKILL.md"}
    assert clipped.roots == {("/", "new")}
    assert clipped.origin_totals() == {"explore": 1}
    assert clipped.total("slash") == 1
    assert clipped.total("read") == 0


def test_clipping_keeps_merged_users_only_from_in_window_days() -> None:
    day1 = skill_usage._Agg()
    day1.bump("read", 10.0, day=DAY1, session="s1")
    day1.add_user("u-day1")
    day2 = skill_usage._Agg()
    day2.bump("read", 20.0, day=DAY2, session="s2")

    totals = skill_usage._Agg()
    totals.merge(day1)
    totals.merge(day2)

    clipped = totals.clipped({DAY2})

    assert clipped is not None
    # u-day1 only ever used the skill outside the window.
    assert clipped.users == set()
    assert clipped.sessions == {"s2"}
    assert clipped.first_used == 20.0
    assert clipped.last_used == 20.0


def test_attributing_a_user_in_the_window_does_not_leak_to_the_full_aggregate() -> None:
    agg = skill_usage._Agg()
    agg.bump("read", 10.0, day=DAY1, session="s1")
    agg.bump("read", 20.0, day=DAY2, session="s2")

    clipped = agg.clipped({DAY2})
    assert clipped is not None
    clipped.add_user("u-window")

    assert clipped.users == {"u-window"}
    assert agg.users == set()
    assert clipped.users_by_day == {DAY2: {"u-window"}}


def test_errors_and_resource_reads_do_not_extend_first_and_last_used() -> None:
    agg = skill_usage._Agg()
    agg.bump("read", 100.0, day=DAY1, origin="main", session="s1")
    agg.bump("error", 500.0, day=DAY1)
    agg.bump("resource", 600.0, day=DAY1)

    assert agg.first_used == 100.0
    assert agg.last_used == 100.0
    # A day that only carries error/resource counts still yields no row.
    other_day = skill_usage._Agg()
    other_day.bump("read", 100.0, day=DAY1, session="s1")
    other_day.bump("error", 500.0, day=DAY2)
    assert other_day.clipped({DAY2}) is None


def test_merge_keeps_first_and_last_used_per_day() -> None:
    a = skill_usage._Agg()
    a.bump("read", 300.0, day=DAY1, session="s1")
    a.bump("slash", 100.0, day=DAY1, session="s1")
    b = skill_usage._Agg()
    b.bump("read", 200.0, day=DAY1, session="s2")
    b.bump("read", 400.0, day=DAY2, session="s2")

    totals = skill_usage._Agg()
    totals.merge(a)
    totals.merge(b)

    assert totals.first_by_day == {DAY1: 100.0, DAY2: 400.0}
    assert totals.last_by_day == {DAY1: 300.0, DAY2: 400.0}
    assert totals.first_used == 100.0
    assert totals.last_used == 400.0


# ---------------------------------------------------------------------------
# End to end: the report only mentions what happened inside the window
# ---------------------------------------------------------------------------


def test_report_window_drops_out_of_window_metadata(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("KIMO_SHARE_DIR", str(tmp_path / "share"))
    work_dir = tmp_path / "project"
    work_dir.mkdir(parents=True)
    metadata = Metadata(work_dirs=[WorkDirMeta(path=str(work_dir))])
    save_metadata(metadata)
    sessions = metadata.work_dirs[0].sessions_dir

    now = time.time()
    old_ts = now - 20 * DAY  # outside a 7-day window
    in_ts = now - 1 * DAY
    old_path = "/archive/old/.claude/skills/alpha/SKILL.md"
    new_path = "/home/u/.claude/skills/alpha/SKILL.md"
    _wire(
        sessions / "s1" / "wire.jsonl",
        [
            (old_ts, "ToolCall", _read_file("c1", old_path)),
            (in_ts, "ToolCall", _read_file("c2", new_path)),
        ],
    )
    (sessions / "s1" / "state.json").write_text(json.dumps({"owner_id": "u-1"}), encoding="utf-8")

    report = skill_usage.build_skill_usage(days=7)

    entry = next(s for s in report["skills"] if s["name"] == "alpha")
    assert entry["count"] == 1
    assert entry["first_used"] == in_ts
    assert entry["last_used"] == in_ts
    assert entry["paths"] == [new_path]
    assert entry["session_count"] == 1
    assert entry["user_count"] == 1
    assert report["totals"]["distinct_sessions"] == 1
    assert report["totals"]["distinct_users"] == 1
