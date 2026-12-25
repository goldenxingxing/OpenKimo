"""Regression tests for the OCR fix package pkg_027 (scripts/cleanup_tmp_sessions.py)."""

from __future__ import annotations

import importlib.util
import json
import sys
import uuid
from hashlib import md5
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "cleanup_tmp_sessions.py"


def _load_script(monkeypatch: pytest.MonkeyPatch, share_dir: Path):
    monkeypatch.setenv("KIMO_SHARE_DIR", str(share_dir))
    spec = importlib.util.spec_from_file_location("cleanup_tmp_sessions_pkg027", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _write_meta(share_dir: Path, work_dirs: list[dict]) -> Path:
    share_dir.mkdir(parents=True, exist_ok=True)
    meta = share_dir / "kimo.json"
    meta.write_text(json.dumps({"work_dirs": work_dirs}), encoding="utf-8")
    return meta


def _path_hash(path: str) -> str:
    return md5(path.encode("utf-8")).hexdigest()


def _tmp_workdir(tag: str) -> Path:
    """A fresh directory under /tmp (a tmp path as the script sees it)."""
    return Path("/tmp") / f"kimo-{tag}-{uuid.uuid4().hex}"


def _run_apply(monkeypatch: pytest.MonkeyPatch, *argv: str) -> None:
    monkeypatch.setattr(sys, "argv", ["cleanup_tmp_sessions.py", *argv])
    # main() resolves METADATA_FILE / SESSIONS_DIR at import time from the env.


# --------------------------------------------------------------------------- #
# C1966: sessions live in <work_dir>/session-data since 0.2
# --------------------------------------------------------------------------- #


def test_apply_removes_the_new_workdir_session_data(tmp_path, monkeypatch, capsys) -> None:
    share = tmp_path / "share"
    session_id = "s1"
    tmp_wd = _tmp_workdir("cleanup")
    new_sessions = tmp_wd / "session-data" / session_id
    new_sessions.mkdir(parents=True)
    (new_sessions / "chat.jsonl").write_text("{}")
    _write_meta(share, [{"path": str(tmp_wd), "kaos": "local"}, {"path": "/keep/me"}])

    module = _load_script(monkeypatch, share)
    _run_apply(monkeypatch, "--apply")
    module.main()

    assert not (tmp_wd / "session-data").exists()
    meta = json.loads((share / "kimo.json").read_text(encoding="utf-8"))
    assert [wd["path"] for wd in meta["work_dirs"]] == ["/keep/me"]


def test_legacy_sessions_dir_is_still_removed(tmp_path, monkeypatch) -> None:
    share = tmp_path / "share"
    tmp_wd = _tmp_workdir("legacy")
    legacy = share / "sessions" / _path_hash(str(tmp_wd)) / "s1"
    legacy.mkdir(parents=True)
    _write_meta(share, [{"path": str(tmp_wd), "kaos": "local"}])

    module = _load_script(monkeypatch, share)
    _run_apply(monkeypatch, "--apply")
    module.main()

    assert not legacy.parent.exists()
    meta = json.loads((share / "kimo.json").read_text(encoding="utf-8"))
    assert meta["work_dirs"] == []


# --------------------------------------------------------------------------- #
# C0719: a bad entry does not abort the whole --apply run
# --------------------------------------------------------------------------- #


def test_symlink_in_sessions_dir_is_skipped_not_fatal(tmp_path, monkeypatch) -> None:
    share = tmp_path / "share"
    sessions = share / "sessions"
    sessions.mkdir(parents=True)
    real = tmp_path / "elsewhere"
    real.mkdir()
    link = sessions / "link-entry"
    link.symlink_to(real, target_is_directory=True)
    orphan = sessions / "orphan-entry"
    (orphan / "s1").mkdir(parents=True)
    _write_meta(share, [])

    module = _load_script(monkeypatch, share)
    _run_apply(monkeypatch, "--apply")
    module.main()

    assert link.is_symlink()  # untouched
    assert real.is_dir()
    assert not orphan.exists()


def test_failed_rmtree_keeps_its_metadata_entry_and_continues(
    tmp_path, monkeypatch, capsys
) -> None:
    share = tmp_path / "share"
    bad_wd = _tmp_workdir("bad")
    good_wd = _tmp_workdir("good")
    (bad_wd / "session-data" / "s1").mkdir(parents=True)
    (good_wd / "session-data" / "s1").mkdir(parents=True)
    _write_meta(
        share,
        [{"path": str(bad_wd), "kaos": "local"}, {"path": str(good_wd), "kaos": "local"}],
    )

    module = _load_script(monkeypatch, share)
    real_rmtree = module.shutil.rmtree

    def flaky_rmtree(path, *args, **kwargs):
        if str(path).startswith(str(bad_wd)):
            raise PermissionError("denied")
        return real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(module.shutil, "rmtree", flaky_rmtree)
    _run_apply(monkeypatch, "--apply")
    module.main()

    assert not (good_wd / "session-data").exists()
    assert (bad_wd / "session-data").exists()
    meta = json.loads((share / "kimo.json").read_text(encoding="utf-8"))
    assert [wd["path"] for wd in meta["work_dirs"]] == [str(bad_wd)]


# --------------------------------------------------------------------------- #
# C0718: metadata write re-reads under the lock and uses a unique temp name
# --------------------------------------------------------------------------- #


def test_concurrent_metadata_writes_are_merged(tmp_path, monkeypatch) -> None:
    share = tmp_path / "share"
    tmp_wd = _tmp_workdir("merge")
    (tmp_wd / "session-data" / "s1").mkdir(parents=True)
    meta = _write_meta(share, [{"path": str(tmp_wd), "kaos": "local"}])

    module = _load_script(monkeypatch, share)
    # Simulate the running app saving a new workdir after our snapshot.
    concurrent = {"path": "/added/by/app", "kaos": "local", "last_session_id": "x"}
    current = json.loads(meta.read_text(encoding="utf-8"))
    current["work_dirs"].append(concurrent)
    meta.write_text(json.dumps(current), encoding="utf-8")

    _run_apply(monkeypatch, "--apply")
    module.main()

    after = json.loads(meta.read_text(encoding="utf-8"))
    assert after["work_dirs"] == [concurrent]
    assert [p.name for p in share.iterdir() if p.name.endswith(".tmp")] == []
