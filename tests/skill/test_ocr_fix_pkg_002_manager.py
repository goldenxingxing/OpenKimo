"""Regression tests for OCR fix package pkg_002 — SkillManager state keys and locks."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import types
from pathlib import Path

import pytest

import kimo_cli.skill.manager as manager_module
from kimo_cli.skill.manager import SkillManager


def _skill(root: Path, dirname: str, declared_name: str | None = None) -> Path:
    directory = root / dirname
    directory.mkdir(parents=True)
    (directory / "SKILL.md").write_text(
        f"---\nname: {declared_name or dirname}\ndescription: d\n---\n",
        encoding="utf-8",
    )
    return directory


def _legacy_state(writable: Path, **extra) -> None:
    state = {"version": 1, "disabled": [], "deleted": [], "revision": 0, **extra}
    writable.mkdir(parents=True, exist_ok=True)
    (writable.parent / "skill-state.json").write_text(json.dumps(state), encoding="utf-8")


def _manager(tmp_path: Path) -> SkillManager:
    builtin = tmp_path / "builtin"
    writable = tmp_path / "skill"
    builtin.mkdir(exist_ok=True)
    return SkillManager(builtin, writable)


def test_state_lock_is_namespaced_apart_from_skill_named_state(tmp_path: Path) -> None:
    """C0111: a skill called 'state' must not share the global state lock file."""
    manager = _manager(tmp_path)
    with manager._mutation_lock(None):
        pass
    with manager._mutation_lock("state"):
        pass
    lock_dir = manager.writable_dir.parent / ".skill-locks"
    assert (lock_dir / "_state.lock").exists()
    assert (lock_dir / "skill-state.lock").exists()


def test_windows_lock_polls_until_acquired(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """C0112: the Windows branch must retry past msvcrt.LK_LOCK's ~10s cap."""
    attempts = {"count": 0}
    fake = types.SimpleNamespace(LK_NBLCK=1, LK_UNLCK=2)

    def locking(fd: int, mode: int, n: int) -> None:
        if mode == fake.LK_NBLCK:
            attempts["count"] += 1
            if attempts["count"] < 3:
                raise OSError("permission denied")

    fake.locking = locking  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "msvcrt", fake)
    monkeypatch.setattr(manager_module.os, "name", "nt")
    manager = _manager(tmp_path)
    with manager._mutation_lock("demo"):
        pass
    assert attempts["count"] == 3


def test_restore_resolves_frontmatter_name(tmp_path: Path) -> None:
    """C0918: restore updates the state key so the restored row is enabled."""
    builtin = tmp_path / "builtin"
    writable = tmp_path / "skill"
    builtin.mkdir()
    _skill(builtin, "my-dir", "写作助手")
    _legacy_state(writable, enabled=[])
    manager = SkillManager(builtin, writable)

    manager.restore("写作助手")

    assert manager.list_skills()[0].enabled is True
    assert manager.is_enabled("写作助手") is True


def test_disable_by_alias_creates_no_phantom_row(tmp_path: Path) -> None:
    """C0919: disabling via the displayed name must not add an orphan row."""
    writable = tmp_path / "skill"
    writable.mkdir()
    _skill(writable, "my-dir", "写作助手")
    _legacy_state(writable, enabled=[])
    manager = _manager(tmp_path)

    manager.disable("写作助手")

    rows = manager.list_skills()
    assert [row.name for row in rows] == ["写作助手"]
    assert rows[0].enabled is False
    assert rows[0].files != ()


def test_read_file_resolves_frontmatter_name(tmp_path: Path) -> None:
    """C0920: files are readable through the displayed frontmatter name."""
    writable = tmp_path / "skill"
    writable.mkdir()
    _skill(writable, "foo", "bar")
    manager = _manager(tmp_path)

    assert manager.get("bar").name == "bar"
    assert "name: bar" in manager.read_file("bar", "SKILL.md")


def test_write_skill_md_allows_unchanged_frontmatter_name(tmp_path: Path) -> None:
    """C0921: re-saving without renaming must not be rejected as a rename."""
    writable = tmp_path / "skill"
    writable.mkdir()
    _skill(writable, "foo", "bar")
    _skill(writable, "my-dir", "写作助手")
    manager = _manager(tmp_path)

    manager.write_skill_md("bar", "---\nname: bar\ndescription: edited\n---\n")
    manager.write_skill_md("写作助手", "---\nname: 写作助手\ndescription: edited\n---\n")
    assert manager.get("bar").description == "edited"

    with pytest.raises(ValueError, match="cannot change"):
        manager.write_skill_md("bar", "---\nname: other\ndescription: x\n---\n")


def test_recover_backups_tolerates_concurrent_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """C0922: a backup another process already moved must not crash __init__."""
    writable = tmp_path / "skill"
    writable.mkdir()
    backup = writable / ".foo.backup"
    backup.mkdir()
    (backup / "SKILL.md").write_text("---\nname: foo\n---\n", encoding="utf-8")

    manager = SkillManager.__new__(SkillManager)
    manager.builtin_dir = (tmp_path / "builtin").resolve()
    manager.writable_dir = writable.resolve()
    manager.state_file = writable.parent / "skill-state.json"

    original = manager._mutation_lock

    def racing_lock(name):
        # Another process recovers the backup between the glob and the lock.
        backup_target = writable / "foo"
        if backup.exists() and not backup_target.exists():
            backup.rename(backup_target)
        return original(name)

    monkeypatch.setattr(manager, "_mutation_lock", racing_lock)
    manager._recover_backups()  # must not raise FileNotFoundError

    assert (writable / "foo").is_dir()


def test_malformed_frontmatter_does_not_break_listing(tmp_path: Path) -> None:
    """C0923: one broken SKILL.md must not fail list_skills()/get()."""
    writable = tmp_path / "skill"
    writable.mkdir()
    _skill(writable, "good")
    broken = writable / "bad"
    broken.mkdir()
    (broken / "SKILL.md").write_text("---\n- item\n---\n", encoding="utf-8")
    manager = _manager(tmp_path)

    names = sorted(row.name for row in manager.list_skills())
    assert names == ["bad", "good"]
    assert manager.get("good").name == "good"


def test_timeout_kills_whole_process_tree(tmp_path: Path) -> None:
    """C0924: a timed-out command must not leave a child holding the pipes open."""
    child_script = "import time; time.sleep(30)"
    parent_script = (
        "import subprocess, sys, time;"
        f"subprocess.Popen([sys.executable, '-c', {child_script!r}]);"
        "time.sleep(30)"
    )
    started = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        manager_module._run_with_process_tree(
            [sys.executable, "-c", parent_script],
            cwd=tmp_path,
            timeout=0.5,
            env=dict(os.environ),
        )
    assert time.monotonic() - started < 10


def test_duplicate_display_names_keep_distinct_directory_keys(tmp_path: Path) -> None:
    """C0925: two directories with the same frontmatter name stay addressable."""
    writable = tmp_path / "skill"
    writable.mkdir()
    _skill(writable, "a-dir", "shared")
    _skill(writable, "b-dir", "shared")
    manager = _manager(tmp_path)

    assert len(manager.list_skills()) == 2
    assert manager.get("a-dir").name == "shared"
    assert manager.get("b-dir").name == "shared"

    manager.bulk_action(["b-dir"], "delete")
    assert not (writable / "b-dir").exists()
    assert (writable / "a-dir").is_dir()


def test_bulk_delete_tombstones_state_key(tmp_path: Path) -> None:
    """C2013: bulk delete/enable must use the same key space as is_enabled()."""
    builtin = tmp_path / "builtin"
    writable = tmp_path / "skill"
    builtin.mkdir()
    _skill(builtin, "my-dir", "写作助手")
    _legacy_state(writable)
    manager = SkillManager(builtin, writable)

    manager.bulk_action(["my-dir"], "delete")
    row = manager.list_skills()[0]
    assert row.deleted is True
    assert manager.is_enabled("写作助手") is False

    manager.bulk_action(["my-dir"], "enable")
    assert manager.list_skills()[0].deleted is False


def test_delete_resolves_aliases(tmp_path: Path) -> None:
    """C2014: delete via frontmatter name / alias removes files and clears state."""
    writable = tmp_path / "skill"
    writable.mkdir()
    _skill(writable, "foo", "bar")
    manager = _manager(tmp_path)

    manager.delete("bar")
    assert not (writable / "foo").exists()
    assert manager.list_skills() == []


def test_enable_disable_resolve_directory_alias(tmp_path: Path) -> None:
    """C2015: enable/disable by directory key write the skill's state key."""
    writable = tmp_path / "skill"
    writable.mkdir()
    _skill(writable, "my-dir", "写作助手")
    _legacy_state(writable, enabled=["写作助手"])
    manager = _manager(tmp_path)

    manager.disable("my-dir")
    assert manager.list_skills()[0].enabled is False
    assert manager.is_enabled("写作助手") is False

    manager.enable("my-dir")
    assert manager.list_skills()[0].enabled is True
    assert manager.is_enabled("写作助手") is True
