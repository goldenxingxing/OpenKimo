"""OCR fix package pkg_029: feishu-bridge SessionMap regressions.

- C0030: non-string keys/values in the mapping file behave like missing entries.
- C0570: persistence failures are raised and the in-memory map is rolled back.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from feishu_bridge.session_map import SessionMap


def test_c0030_non_string_entries_are_dropped(tmp_path: Path) -> None:
    path = tmp_path / "session_map.json"
    path.write_text(
        json.dumps(
            {
                "ou_bad_list": ["bad"],
                "ou_bad_int": 123,
                "ou_bad_null": None,
                "ou_good": "sess-ok",
            }
        ),
        encoding="utf-8",
    )

    sm = SessionMap(path)
    assert sm.get("ou_bad_list") is None
    assert sm.get("ou_bad_int") is None
    assert sm.get("ou_bad_null") is None
    assert sm.get("ou_good") == "sess-ok"


def test_c0570_drop_failure_raises_and_rolls_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "session_map.json"
    sm = SessionMap(path)
    sm.set("ou_1", "sess-1")
    assert json.loads(path.read_text(encoding="utf-8")) == {"ou_1": "sess-1"}

    def failing_replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", failing_replace)

    with pytest.raises(OSError):
        sm.drop("ou_1")

    # Rolled back: memory still matches the file that is on disk.
    assert sm.get("ou_1") == "sess-1"
    assert json.loads(path.read_text(encoding="utf-8")) == {"ou_1": "sess-1"}

    # Retrying after the filesystem recovers actually removes it from disk.
    monkeypatch.undo()
    sm.drop("ou_1")
    assert sm.get("ou_1") is None
    assert json.loads(path.read_text(encoding="utf-8")) == {}


def test_c0570_set_failure_raises_and_rolls_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "session_map.json"
    sm = SessionMap(path)

    def failing_write(self: Path, *args: object, **kwargs: object) -> int:
        raise OSError("permission denied")

    monkeypatch.setattr(Path, "write_text", failing_write)

    with pytest.raises(OSError):
        sm.set("ou_1", "sess-1")

    assert sm.get("ou_1") is None
