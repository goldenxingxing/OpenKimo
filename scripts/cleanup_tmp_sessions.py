#!/usr/bin/env python3
"""Clean up .kimo sessions whose workdir is under a temporary directory.

This script handles two cases:
  1. Entries in kimo.json whose path is a tmp directory -> remove entry + session dir.
  2. Orphan session directories on disk that have no matching kimo.json entry
     (e.g. leftover from previously cleaned entries or tests).

Temporary directories are detected by checking if the path starts with
common tmp prefixes: /tmp, /private/tmp, /var/folders, /private/var/folders.

Usage:
    python scripts/cleanup_tmp_sessions.py          # dry-run (default)
    python scripts/cleanup_tmp_sessions.py --apply   # actually delete
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import shutil
import sys
import threading
from collections.abc import Iterable, Iterator
from hashlib import md5
from pathlib import Path


def _get_share_dir() -> Path:
    """Resolve the share directory the same way kimo_cli.share.get_share_dir does."""
    if share_dir := os.getenv("KIMO_SHARE_DIR"):
        return Path(share_dir)
    return Path.home() / ".kimo"


KIMO_DIR = _get_share_dir()
METADATA_FILE = KIMO_DIR / "kimo.json"
SESSIONS_DIR = KIMO_DIR / "sessions"

TMP_PREFIXES = (
    "/tmp/",
    "/private/tmp/",
    "/var/folders/",
    "/private/var/folders/",
)

_windows_lock = threading.Lock()


def is_tmp_path(path: str) -> bool:
    """Return True if *path* looks like a temporary directory."""
    if path in ("/tmp", "/private/tmp"):
        return True
    return any(path.startswith(p) for p in TMP_PREFIXES)


def work_dir_hash(path: str, kaos: str = "local") -> str:
    h = md5(path.encode("utf-8")).hexdigest()
    return h if kaos == "local" else f"{kaos}_{h}"


def dir_total_size(d: Path) -> int:
    return sum(f.stat().st_size for f in d.rglob("*") if f.is_file())


def _is_session_dir(d: Path) -> bool:
    """A real directory (not a symlink) that can be removed with rmtree.

    ``Path.is_dir()`` follows links, and ``shutil.rmtree`` refuses to act on a
    symlink itself. A link sitting under ``sessions/`` therefore passed the
    filter and then raised, aborting the whole run half-way.
    """
    return d.is_dir() and not d.is_symlink()


def _session_dirs_for(wd: dict) -> list[Path]:
    """Every location a workdir's sessions can live in on disk.

    Since 0.2 local sessions live in ``<work_dir>/session-data``
    (``WorkDirMeta.sessions_dir``); ``<share>/sessions/<md5>`` is only the
    legacy location. Removing a tmp entry while only looking at the legacy one
    left the real session directories behind as orphans.
    """
    path = wd.get("path") or ""
    kaos = wd.get("kaos", "local")
    legacy = SESSIONS_DIR / work_dir_hash(path, kaos)
    if kaos != "local" or not path:
        return [legacy]
    return [Path(path) / "session-data", legacy]


@contextlib.contextmanager
def _metadata_lock(path: Path) -> Iterator[None]:
    """The same ``<file>.lock`` (flock / msvcrt) kimo_cli.metadata takes."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(path.suffix + ".lock").open("a+b") as lock_file:
        if os.name == "nt":
            import msvcrt

            with _windows_lock:
                lock_file.seek(0, os.SEEK_END)
                if lock_file.tell() == 0:
                    lock_file.write(b"\0")
                    lock_file.flush()
                lock_file.seek(0)
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_LOCK, 1)
                try:
                    yield
                finally:
                    lock_file.seek(0)
                    msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def _drop_entries_from_metadata(remove_keys: set[tuple[str, str]]) -> tuple[int, int]:
    """Remove the given ``(path, kaos)`` work_dirs from kimo.json.

    Re-reads the file under kimo's own metadata lock instead of writing back
    the snapshot loaded at startup: a workdir the running app saved while this
    script was deleting would otherwise be lost. The temp file carries the pid
    so two concurrent runs cannot replace each other's half-written file.
    """
    with _metadata_lock(METADATA_FILE):
        on_disk = json.loads(METADATA_FILE.read_text(encoding="utf-8"))
        work_dirs: list[dict] = on_disk.get("work_dirs") or []
        kept = [
            wd
            for wd in work_dirs
            if (wd.get("path") or "", wd.get("kaos", "local")) not in remove_keys
        ]
        on_disk["work_dirs"] = kept
        tmp_meta = METADATA_FILE.with_name(f".{METADATA_FILE.name}.{os.getpid()}.tmp")
        try:
            tmp_meta.write_text(json.dumps(on_disk, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp_meta, METADATA_FILE)
        finally:
            tmp_meta.unlink(missing_ok=True)
    return len(work_dirs), len(kept)


def _remove_all(dirs: Iterable[Path]) -> tuple[set[Path], set[Path]]:
    """rmtree each dir, returning ``(removed, failed)`` instead of stopping.

    One unreadable directory used to raise out of the loop and leave the rest
    on disk (and the metadata untouched) with the run reported as failed.
    """
    removed: set[Path] = set()
    failed: set[Path] = set()
    for d in dirs:
        try:
            shutil.rmtree(d)
        except OSError as exc:
            failed.add(d)
            print(f"  warning: could not remove {d}: {exc}", file=sys.stderr)
        else:
            removed.add(d)
    return removed, failed


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--apply", action="store_true", help="Actually delete (default is dry-run)")
    args = parser.parse_args()

    if not METADATA_FILE.exists():
        print(f"Metadata file not found: {METADATA_FILE}")
        sys.exit(1)

    with open(METADATA_FILE, encoding="utf-8") as f:
        metadata = json.load(f)

    work_dirs: list[dict] = metadata.get("work_dirs") or []

    # --- Phase 1: tmp entries in kimo.json ---
    tmp_entries: list[dict] = []
    keep_entries: list[dict] = []
    keep_hashes: set[str] = set()
    for wd in work_dirs:
        path = wd.get("path") or ""
        if is_tmp_path(path):
            tmp_entries.append(wd)
        else:
            keep_entries.append(wd)
            keep_hashes.add(work_dir_hash(path, wd.get("kaos", "local")))

    tmp_dirs: list[Path] = []
    entry_dirs: list[list[Path]] = []
    for wd in tmp_entries:
        dirs = [d for d in _session_dirs_for(wd) if _is_session_dir(d)]
        entry_dirs.append(dirs)
        for d in dirs:
            if d not in tmp_dirs:
                tmp_dirs.append(d)

    # --- Phase 2: orphan directories (on disk but not in kimo.json) ---
    orphan_dirs: list[Path] = []
    if SESSIONS_DIR.is_dir():
        for d in SESSIONS_DIR.iterdir():
            if _is_session_dir(d) and d.name not in keep_hashes and d not in tmp_dirs:
                orphan_dirs.append(d)

    all_dirs_to_remove = tmp_dirs + orphan_dirs
    if not all_dirs_to_remove and not tmp_entries:
        print("No temporary or orphan sessions found. Nothing to do.")
        return

    mode = "DRY-RUN" if not args.apply else "APPLY"

    # Report phase 1
    if tmp_entries:
        n_entries, n_dirs = len(tmp_entries), len(tmp_dirs)
        print(f"[{mode}] Phase 1: {n_entries} tmp workdir entries, {n_dirs} dirs.")
        for wd in tmp_entries[:10]:
            print(f"  {wd['path']}")
        if len(tmp_entries) > 10:
            print(f"  ... and {len(tmp_entries) - 10} more")
        print()

    # Report phase 2
    if orphan_dirs:
        n_orphans = len(orphan_dirs)
        print(f"[{mode}] Phase 2: {n_orphans} orphan session dirs.")
        for d in orphan_dirs[:5]:
            subdirs = list(d.iterdir())
            print(f"  {d.name}/ ({len(subdirs)} session(s))")
        if len(orphan_dirs) > 5:
            print(f"  ... and {len(orphan_dirs) - 5} more")
        print()

    total_size = sum(dir_total_size(d) for d in all_dirs_to_remove)
    print(f"Total: {len(all_dirs_to_remove)} directories, {total_size / 1024 / 1024:.1f} MB")

    if not args.apply:
        print("\nRe-run with --apply to delete.")
        return

    # Delete session directories; a failure is reported and skipped, not fatal.
    removed, failed = _remove_all(all_dirs_to_remove)
    print(f"\nRemoved {len(removed)} of {len(all_dirs_to_remove)} session directories.")
    if failed:
        print(
            f"{len(failed)} directories could not be removed; their metadata entries are kept.",
            file=sys.stderr,
        )

    # Update metadata: only entries whose session dirs are all gone.
    remove_keys = {
        (wd.get("path") or "", wd.get("kaos", "local"))
        for wd, dirs in zip(tmp_entries, entry_dirs, strict=True)
        if all(d in removed for d in dirs)
    }
    if remove_keys:
        try:
            before, after = _drop_entries_from_metadata(remove_keys)
        except (OSError, ValueError) as exc:
            print(f"Warning: could not update {METADATA_FILE.name}: {exc}", file=sys.stderr)
            sys.exit(1)
        print(f"Updated {METADATA_FILE.name}: {before} -> {after} work_dirs.")


if __name__ == "__main__":
    main()
