"""Regression tests for F09 skill archive extraction."""

import io
import zipfile
from pathlib import Path

from kimo_cli.skill.archive import extract_skill_archive


def _zip(files: dict[str, str]) -> bytes:
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        for name, content in files.items():
            archive.writestr(name, content)
    return stream.getvalue()


def test_preexisting_stale_root_skill_md_does_not_shadow_nested_skill(
    tmp_path: Path,
) -> None:
    (tmp_path / "SKILL.md").write_text("---\nname: stale-root\n---\n", encoding="utf-8")
    data = _zip({"sub/SKILL.md": "---\nname: fresh-skill\n---\n"})

    prepared = extract_skill_archive(data, tmp_path)

    assert prepared.name == "fresh-skill"
    assert prepared.directory == tmp_path / "sub"
    assert (tmp_path / "SKILL.md").read_text(encoding="utf-8") == "---\nname: stale-root\n---\n"
