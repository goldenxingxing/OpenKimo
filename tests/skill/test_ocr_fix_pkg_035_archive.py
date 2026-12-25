"""OCR fix package pkg_035: skill archive extraction regressions.

- C0904: directories created before a failing mkdir are still rolled back.
- C0905: a pre-existing symlink at the target path is rejected, never written through.
- C0906: the selected SKILL.md must come from the archive, not from a stale destination.
- C0907: name derivation rejects non-string names, strips whitespace and requires a
  root manifest name.
"""

from __future__ import annotations

import io
import zipfile
from pathlib import Path

import pytest

from kimo_cli.skill.archive import extract_skill_archive


def _zip(files: list[tuple[str, str]]) -> bytes:
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        for name, content in files:
            archive.writestr(name, content)
    return stream.getvalue()


def test_failed_mkdir_rolls_back_created_ancestors(tmp_path: Path) -> None:
    dest = tmp_path / "dest"
    dest.mkdir()
    long_component = "a" * 300
    data = _zip([(f"newdir/{long_component}/file.txt", "x")])

    with pytest.raises(OSError):
        extract_skill_archive(data, dest)

    assert not (dest / "newdir").exists()


def test_existing_broken_symlink_is_rejected(tmp_path: Path) -> None:
    dest = tmp_path / "dest"
    (dest / "demo").mkdir(parents=True)
    link = dest / "demo" / "link.txt"
    referent = dest / "demo" / "referent.txt"
    link.symlink_to(referent)
    data = _zip([("demo/link.txt", "data")])

    with pytest.raises(ValueError, match="symbolic link"):
        extract_skill_archive(data, dest)

    assert link.is_symlink()
    assert not referent.exists()


def test_stale_root_skill_md_not_in_archive_is_rejected(tmp_path: Path) -> None:
    dest = tmp_path / "dest"
    dest.mkdir()
    (dest / "SKILL.md").write_text("---\nname: stale-root\n---\n", encoding="utf-8")
    data = _zip(
        [
            ("demo/SKILL.md", "---\nname: fresh\n---\n"),
            ("README.md", "readme"),
        ]
    )

    with pytest.raises(ValueError, match="SKILL.md"):
        extract_skill_archive(data, dest)


def test_stale_nested_skill_md_not_in_archive_is_rejected(tmp_path: Path) -> None:
    dest = tmp_path / "dest"
    (dest / "demo").mkdir(parents=True)
    (dest / "demo" / "SKILL.md").write_text("---\nname: stale-demo\n---\n", encoding="utf-8")
    data = _zip([("demo/helper.py", "x")])

    with pytest.raises(ValueError, match="SKILL.md"):
        extract_skill_archive(data, dest)


def test_root_skill_md_requires_declared_name(tmp_path: Path) -> None:
    dest = tmp_path / "dest"
    dest.mkdir()
    data = _zip([("SKILL.md", "---\ndescription: x\n---\n")])

    with pytest.raises(ValueError, match="name"):
        extract_skill_archive(data, dest)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [('" demo "', "demo"), ("demo", "demo")],
)
def test_name_is_stripped(tmp_path: Path, raw: str, expected: str) -> None:
    dest = tmp_path / "dest"
    dest.mkdir()
    data = _zip([("demo/SKILL.md", f"---\nname: {raw}\n---\n")])

    prepared = extract_skill_archive(data, dest)

    assert prepared.name == expected


def test_non_string_name_is_rejected(tmp_path: Path) -> None:
    dest = tmp_path / "dest"
    dest.mkdir()
    data = _zip([("demo/SKILL.md", "---\nname: 123\n---\n")])

    with pytest.raises(ValueError, match="string"):
        extract_skill_archive(data, dest)
