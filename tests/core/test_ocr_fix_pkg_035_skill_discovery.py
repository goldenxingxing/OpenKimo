"""OCR fix package pkg_035: skill discovery regressions.

- C0109: flat-vs-flat name collisions are deterministic and reported accurately.
- C0896: Path.resolve() RuntimeError (Python 3.12 symlink loop) falls back to canonical().
- C0898: RuntimeError from expanduser/resolve in skip paths is ignored, not fatal.
- C0900: same-root subdirectory name collisions are deterministic and warned.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from kaos.path import KaosPath

import kimo_cli.skill as skill_module
from kimo_cli.skill import (
    _normalize_skip_paths,
    discover_skills,
    resolve_skills_roots,
)


def _skill(directory: Path, name: str) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: d\n---\nbody", encoding="utf-8"
    )


def _flat(path: Path, name: str) -> None:
    path.write_text(f"---\nname: {name}\ndescription: d\n---\nbody", encoding="utf-8")


class _RecordingLogger:
    def __init__(self) -> None:
        self.messages: list[str] = []

    def warning(self, message: str, *args: object, **kwargs: object) -> None:
        self.messages.append(message.format(*args, **kwargs))

    def info(self, message: str, *args: object, **kwargs: object) -> None:
        self.messages.append(message.format(*args, **kwargs))

    def debug(self, message: str, *args: object, **kwargs: object) -> None:
        self.messages.append(message.format(*args, **kwargs))


@pytest.fixture
def warnings(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    recorder = _RecordingLogger()
    monkeypatch.setattr(skill_module, "logger", recorder)
    return recorder.messages


def test_flat_vs_flat_collision_is_deterministic(tmp_path: Path, warnings: list[str]) -> None:
    _flat(tmp_path / "a.md", "shared")
    _flat(tmp_path / "b.md", "shared")

    skills = __import__("asyncio").run(discover_skills(KaosPath(str(tmp_path)), scope="extra"))

    assert len(skills) == 1
    assert skills[0].skill_md_file.name == "a.md"
    assert any("flat skill" in message.lower() and "a.md" in message for message in warnings)
    assert all("subdirectory skill" not in message for message in warnings)


def test_subdir_wins_over_flat_with_maintained_message(tmp_path: Path, warnings: list[str]) -> None:
    _skill(tmp_path / "shared", "shared")
    _flat(tmp_path / "shared.md", "shared")

    skills = __import__("asyncio").run(discover_skills(KaosPath(str(tmp_path)), scope="extra"))

    assert len(skills) == 1
    assert skills[0].skill_md_file.name == "SKILL.md"
    assert any("subdirectory skill" in message for message in warnings)


def test_same_root_subdir_collision_first_wins(tmp_path: Path, warnings: list[str]) -> None:
    _skill(tmp_path / "alpha", "shared")
    _skill(tmp_path / "beta", "shared")

    skills = __import__("asyncio").run(discover_skills(KaosPath(str(tmp_path)), scope="extra"))

    assert len(skills) == 1
    assert skills[0].dir.name == "alpha"
    assert any("alpha" in message and "beta" in message for message in warnings)


def test_skip_paths_ignore_unexpandable_entries(tmp_path: Path) -> None:
    resolved = _normalize_skip_paths(["~nosuchuser_xyz/a", str(tmp_path)])

    assert resolved == {str(tmp_path.resolve())}


async def test_resolve_runtime_error_falls_back_to_canonical(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    loop_dir = tmp_path / "loopdir"
    loop_dir.mkdir()
    real_path = Path

    class _LoopPath(real_path):  # type: ignore[misc, valid-type]
        def resolve(self, strict: bool = False) -> Path:
            if str(self).endswith("loopdir"):
                raise RuntimeError("Symlink loop from loopdir")
            return super().resolve(strict)

    monkeypatch.setattr(skill_module, "Path", _LoopPath)
    monkeypatch.setenv("OPENKIMO_SKILL_DIR", str(tmp_path / "managed"))

    roots = await resolve_skills_roots(
        KaosPath(str(tmp_path)),
        skills_dirs=[KaosPath(str(loop_dir))],
        merge_brands=False,
    )

    assert any(Path(str(scoped.root)).name == "loopdir" for scoped in roots)


async def test_skip_runtime_error_does_not_abort_discovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENKIMO_SKILL_DIR", str(tmp_path / "managed"))
    roots = await resolve_skills_roots(
        KaosPath(str(tmp_path)),
        skills_dirs=[KaosPath(str(tmp_path))],
        skip_skill_dirs=["~nosuchuser_xyz/a"],
        merge_brands=False,
    )

    assert any(Path(str(scoped.root)) == tmp_path.resolve() for scoped in roots)
