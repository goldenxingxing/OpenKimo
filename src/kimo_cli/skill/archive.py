"""Validation and bounded extraction for uploaded skill archives."""

from __future__ import annotations

import contextlib
import io
import shutil
import stat
import unicodedata
import zipfile
import zlib
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from kimo_cli.skill.manager import normalize_managed_skill_name
from kimo_cli.utils.frontmatter import parse_frontmatter


@dataclass(frozen=True, slots=True)
class ArchiveLimits:
    max_entries: int = 512
    max_archive_bytes: int = 20 * 1024 * 1024
    max_expanded_bytes: int = 100 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class PreparedSkill:
    name: str
    directory: Path


def _safe_parts(raw_name: str) -> tuple[str, ...]:
    if "\\" in raw_name:
        raise ValueError("unsafe archive path")
    path = PurePosixPath(raw_name)
    if path.is_absolute() or any(part in {"", ".", ".."} for part in path.parts):
        raise ValueError("unsafe archive path")
    return path.parts


def extract_skill_archive(
    data: bytes,
    destination: Path,
    limits: ArchiveLimits | None = None,
) -> PreparedSkill:
    limits = limits or ArchiveLimits()
    destination_existed = destination.exists()
    destination.mkdir(parents=True, exist_ok=True)
    try:
        return _extract_skill_archive(data, destination, limits)
    except Exception:
        if not destination_existed:
            shutil.rmtree(destination, ignore_errors=True)
        raise


def _extract_skill_archive(data: bytes, destination: Path, limits: ArchiveLimits) -> PreparedSkill:
    if len(data) > limits.max_archive_bytes:
        raise ValueError("archive exceeds size limit")

    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise ValueError("invalid ZIP archive") from exc
    except (zlib.error, EOFError, OSError, RuntimeError, NotImplementedError) as exc:
        raise ValueError(f"corrupt ZIP archive: {exc}") from exc

    try:
        return _extract_entries(archive, destination, limits)
    except (zipfile.BadZipFile, zlib.error, EOFError, RuntimeError, NotImplementedError) as exc:
        # BadZipFile and zlib.error are neither OSError nor ValueError, yet the
        # upload endpoint only catches (OSError, ValueError) and maps them to
        # HTTP 400. Translate here, after _extract_entries' rollback has run.
        raise ValueError(f"corrupt ZIP archive: {exc}") from exc


def _extract_entries(
    archive: zipfile.ZipFile, destination: Path, limits: ArchiveLimits
) -> PreparedSkill:
    with archive:
        entries = archive.infolist()
        if not entries or len(entries) > limits.max_entries:
            raise ValueError("archive entry count exceeds limit")
        expanded = 0
        safe_entries: list[tuple[zipfile.ZipInfo, tuple[str, ...]]] = []
        normalized_targets: set[str] = set()
        for entry in entries:
            parts = _safe_parts(entry.filename)
            normalized_target = "/".join(
                unicodedata.normalize("NFC", part).casefold().rstrip(" .") for part in parts
            )
            if not normalized_target or normalized_target in normalized_targets:
                raise ValueError("archive contains duplicate normalized paths")
            normalized_targets.add(normalized_target)
            mode = entry.external_attr >> 16
            if stat.S_ISLNK(mode):
                raise ValueError("archive symbolic links are not allowed")
            expanded += entry.file_size
            if expanded > limits.max_expanded_bytes:
                raise ValueError("archive expanded size exceeds limit")
            safe_entries.append((entry, parts))

        created_files: set[Path] = set()
        original_files: dict[Path, bytes] = {}
        created_directories: set[Path] = set()

        def _mkdir(path: Path) -> None:
            missing: list[Path] = []
            current = path
            while current != destination and not current.exists():
                missing.append(current)
                current = current.parent
            created_directories.update(missing)
            path.mkdir(parents=True, exist_ok=True)

        try:
            actual_expanded = 0
            for entry, parts in safe_entries:
                target = destination.joinpath(*parts)
                resolved = target.resolve()
                if not resolved.is_relative_to(destination.resolve()):
                    raise ValueError("unsafe archive path")
                if entry.is_dir() or stat.S_ISDIR(entry.external_attr >> 16):
                    _mkdir(target)
                    continue
                _mkdir(target.parent)
                if target.is_symlink():
                    # Never write through, or roll back, a pre-existing link.
                    raise ValueError("archive targets an existing symbolic link")
                if target.exists():
                    if target.is_file():
                        original_files[target] = target.read_bytes()
                else:
                    created_files.add(target)
                with archive.open(entry) as source, target.open("wb") as output:
                    while chunk := source.read(1024 * 1024):
                        actual_expanded += len(chunk)
                        if actual_expanded > limits.max_expanded_bytes:
                            raise ValueError("archive expanded size exceeds limit")
                        output.write(chunk)

            roots = {parts[0] for _, parts in safe_entries}
            has_root_skill_md = any(parts == ("SKILL.md",) for _, parts in safe_entries)
            if len(roots) == 1 and not has_root_skill_md:
                skill_parts: tuple[str, ...] = (next(iter(roots)), "SKILL.md")
                skill_dir = destination / skill_parts[0]
            else:
                skill_parts = ("SKILL.md",)
                skill_dir = destination
            skill_file = skill_dir / "SKILL.md"
            # The manifest must come from the archive itself, not a stale file
            # that happened to be in a pre-existing destination.
            manifest_in_archive = any(parts == skill_parts for _, parts in safe_entries)
            if not manifest_in_archive or not skill_file.is_file():
                raise ValueError("archive must contain exactly one skill with SKILL.md")

            content = skill_file.read_text(encoding="utf-8")
            frontmatter = parse_frontmatter(content) or {}
            raw_name = frontmatter.get("name")
            if raw_name is None or (isinstance(raw_name, str) and not raw_name.strip()):
                if skill_dir == destination:
                    raise ValueError("A root SKILL.md must declare a name")
                name = skill_dir.name
            elif isinstance(raw_name, str):
                name = raw_name.strip()
            else:
                raise ValueError("skill name must be a string")
            normalize_managed_skill_name(name)
            return PreparedSkill(name=name, directory=skill_dir)
        except BaseException:
            from kimo_cli.utils.logging import logger

            for path in created_files:
                with contextlib.suppress(OSError):
                    path.unlink(missing_ok=True)
            for path, content in original_files.items():
                try:
                    path.write_bytes(content)
                except OSError as exc:
                    logger.warning(
                        "Failed to restore {path} during archive rollback: {error}",
                        path=path,
                        error=exc,
                    )
            for path in sorted(created_directories, key=lambda p: len(p.parts), reverse=True):
                with contextlib.suppress(OSError):
                    path.rmdir()
            raise
