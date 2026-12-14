import io
import zipfile
from pathlib import Path

import pytest

from kimo_cli.skill.archive import ArchiveLimits, extract_skill_archive


def _zip(files: dict[str, str]) -> bytes:
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        for name, content in files.items():
            archive.writestr(name, content)
    return stream.getvalue()


def test_extracts_one_skill_directory(tmp_path: Path) -> None:
    data = _zip(
        {
            "demo/SKILL.md": "---\nname: demo\ndescription: Demo\n---\n",
            "demo/scripts/run.py": "print('ok')\n",
        }
    )

    prepared = extract_skill_archive(data, tmp_path)

    assert prepared.name == "demo"
    assert (prepared.directory / "SKILL.md").is_file()
    assert (prepared.directory / "scripts/run.py").is_file()


@pytest.mark.parametrize(
    "name", ["../escape", "/absolute", "demo/../../escape", "demo\\..\\escape"]
)
def test_rejects_unsafe_archive_paths(tmp_path: Path, name: str) -> None:
    with pytest.raises(ValueError, match="unsafe"):
        extract_skill_archive(_zip({name: "bad"}), tmp_path)


def test_enforces_expanded_size_limit(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="size"):
        extract_skill_archive(
            _zip({"demo/SKILL.md": "x" * 100}),
            tmp_path,
            ArchiveLimits(max_expanded_bytes=32),
        )


@pytest.mark.parametrize(
    "files",
    [
        [
            ("demo/SKILL.md", "---\nname: demo\n---\n"),
            ("demo/SKILL.md", "---\nname: other\n---\n"),
        ],
        [
            ("demo/SKILL.md", "---\nname: demo\n---\n"),
            ("demo/skill.md", "collision"),
        ],
    ],
)
def test_rejects_normalized_target_collisions(tmp_path: Path, files: list[tuple[str, str]]) -> None:
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        for name, content in files:
            archive.writestr(name, content)

    with pytest.raises(ValueError, match="duplicate"):
        extract_skill_archive(stream.getvalue(), tmp_path)


def test_failed_extraction_rolls_back_only_changes_in_existing_destination(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import kimo_cli.skill.archive as archive_module

    skill_file = tmp_path / "demo" / "SKILL.md"
    skill_file.parent.mkdir(parents=True)
    skill_file.write_text("original skill", encoding="utf-8")
    unrelated = tmp_path / "unrelated.txt"
    unrelated.write_text("keep", encoding="utf-8")
    real_open = archive_module.zipfile.ZipFile.open
    opens = 0

    class _FailingReader:
        def __init__(self, src):
            self._src = src

        def read(self, n=-1):
            raise OSError("disk full")

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return self._src.__exit__(*exc)

        def __getattr__(self, name):
            return getattr(self._src, name)

    def _fail_second_open(self, name, mode="r", pwd=None, *, force_zip64=False):
        src = real_open(self, name, mode, pwd, force_zip64=force_zip64)
        # Only the read path is intercepted: ``_zip`` also opens the archive for
        # writing, and those open calls must not count toward "second file".
        if mode != "r":
            return src
        nonlocal opens
        opens += 1
        if opens == 2:
            return _FailingReader(src)
        return src

    monkeypatch.setattr(archive_module.zipfile.ZipFile, "open", _fail_second_open)
    data = _zip(
        {
            "demo/scripts/new.py": "new",
            "demo/SKILL.md": "overwritten",
        }
    )

    with pytest.raises(OSError, match="disk full"):
        extract_skill_archive(data, tmp_path)

    assert skill_file.read_text(encoding="utf-8") == "original skill"
    assert not (tmp_path / "demo/scripts/new.py").exists()
    assert not (tmp_path / "demo/scripts").exists()
    assert unrelated.read_text(encoding="utf-8") == "keep"
