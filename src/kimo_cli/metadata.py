from __future__ import annotations

import contextlib
import json
import os
import threading
from collections.abc import Iterator
from hashlib import md5
from pathlib import Path
from typing import Any

from kaos import get_current_kaos
from kaos.local import local_kaos
from kaos.path import KaosPath
from pydantic import BaseModel, ConfigDict, Field, PrivateAttr

from kimo_cli.share import get_share_dir
from kimo_cli.utils.io import atomic_json_write
from kimo_cli.utils.logging import logger

_windows_lock = threading.Lock()


@contextlib.contextmanager
def _metadata_lock(path: Path) -> Iterator[None]:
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


def get_metadata_file() -> Path:
    return get_share_dir() / "kimo.json"


class WorkDirMeta(BaseModel):
    """Metadata for a work directory."""

    path: str
    """The full path of the work directory."""

    kaos: str = local_kaos.name
    """The name of the KAOS where the work directory is located."""

    last_session_id: str | None = None
    """Last session ID of this work directory."""

    @property
    def sessions_dir(self) -> Path:
        """The directory to store sessions for this work directory."""
        if self.kaos == local_kaos.name:
            return Path(self.path) / "session-data"
        return self.legacy_sessions_dir

    @property
    def output_dir(self) -> Path | None:
        """The output directory for local sessions in this work directory."""
        if self.kaos != local_kaos.name:
            return None
        return Path(self.path) / "output"

    @property
    def legacy_sessions_dir(self) -> Path:
        """The pre-OpenKimo-0.2 session location, retained for reads."""
        path_md5 = md5(self.path.encode(encoding="utf-8")).hexdigest()
        dir_basename = path_md5 if self.kaos == local_kaos.name else f"{self.kaos}_{path_md5}"
        return get_share_dir() / "sessions" / dir_basename

    @property
    def readable_sessions_dirs(self) -> tuple[Path, ...]:
        """Session roots in write-first lookup order."""
        current = self.sessions_dir
        legacy = self.legacy_sessions_dir
        return (current,) if current == legacy else (current, legacy)


class Metadata(BaseModel):
    """Kimo metadata structure."""

    model_config = ConfigDict(extra="ignore")

    work_dirs: list[WorkDirMeta] = Field(default_factory=list[WorkDirMeta])
    """Work directory list."""
    last_work_dir: str | None = None
    """Most recently selected local work directory."""

    _baseline: dict[str, Any] | None = PrivateAttr(default=None)
    """Persisted state this object loaded from: a save replays only this caller's edits."""

    def get_work_dir_meta(self, path: KaosPath) -> WorkDirMeta | None:
        """Get the metadata for a work directory."""
        for wd in self.work_dirs:
            if wd.path == str(path) and wd.kaos == get_current_kaos().name:
                return wd
        return None

    def new_work_dir_meta(self, path: KaosPath) -> WorkDirMeta:
        """Get or create work directory metadata."""
        existing = self.get_work_dir_meta(path)
        if existing is not None:
            return existing
        wd_meta = WorkDirMeta(path=str(path), kaos=get_current_kaos().name)
        self.work_dirs.append(wd_meta)
        return wd_meta


def _snapshot(metadata: Metadata) -> dict[str, Any]:
    return {
        "work_dirs": {(wd.path, wd.kaos): wd.model_dump() for wd in metadata.work_dirs},
        "last_work_dir": metadata.last_work_dir,
    }


def load_metadata() -> Metadata:
    metadata_file = get_metadata_file()
    logger.debug("Loading metadata from file: {file}", file=metadata_file)
    if not metadata_file.exists():
        logger.debug("No metadata file found, creating empty metadata")
        metadata = Metadata()
        metadata._baseline = _snapshot(metadata)
        return metadata
    with open(metadata_file, encoding="utf-8") as f:
        data = json.load(f)
        metadata = Metadata(**data)
        metadata._baseline = _snapshot(metadata)
        return metadata


def _replay_edits(metadata: Metadata, on_disk: Metadata) -> None:
    """Apply only this caller's edits onto the freshly read on-disk metadata.

    Two processes can load `kimo.json`, edit different fields of the same
    `WorkDirMeta` (one marks `last_session_id`, another flips `last_work_dir`)
    and save one after the other. Merging whole `WorkDirMeta` snapshots let the
    later save put its stale copy of the shared entry back, rolling back the
    other process's field. Each caller therefore records what it loaded and
    only the fields it actually changed are replayed here.
    """
    disk_items = {(wd.path, wd.kaos): wd for wd in on_disk.work_dirs}
    baseline = metadata._baseline
    if baseline is None:
        # Built by hand rather than via load_metadata: its entries are authoritative.
        merged = dict(disk_items)
        merged.update({(wd.path, wd.kaos): wd for wd in metadata.work_dirs})
        metadata.work_dirs = list(merged.values())
        return

    base_items: dict[tuple[str, str], dict[str, Any]] = baseline["work_dirs"]
    current = {(wd.path, wd.kaos): wd for wd in metadata.work_dirs}
    for key, wd in current.items():
        base = base_items.get(key)
        if base is None:
            # Added by this caller since it loaded.
            disk_items[key] = wd
            continue
        delta = {name: value for name, value in wd.model_dump().items() if value != base.get(name)}
        if not delta:
            continue
        disk_item = disk_items.get(key)
        # Removed by someone else in the meantime: keep the edit rather than drop it.
        disk_items[key] = wd if disk_item is None else disk_item.model_copy(update=delta)
    for key in base_items:
        if key not in current:
            # Removed by this caller since it loaded.
            disk_items.pop(key, None)

    on_disk.work_dirs = list(disk_items.values())
    if metadata.last_work_dir != baseline["last_work_dir"]:
        on_disk.last_work_dir = metadata.last_work_dir
    # Leave the caller's object mirroring what is now persisted, and rebase on it
    # so a second save of the same object only replays edits made after this one.
    metadata.work_dirs = list(disk_items.values())
    metadata.last_work_dir = on_disk.last_work_dir


def save_metadata(metadata: Metadata):
    metadata_file = get_metadata_file()
    logger.debug("Saving metadata to file: {file}", file=metadata_file)
    with _metadata_lock(metadata_file):
        try:
            on_disk = load_metadata()
        except FileNotFoundError:
            on_disk = Metadata()
        _replay_edits(metadata, on_disk)
        atomic_json_write(metadata.model_dump(), metadata_file)
        metadata._baseline = _snapshot(metadata)
