"""Regressions for the managed-Wiki mutation boundary (OCR fix package pkg_007).

C1015 append writes use O_APPEND, C1017 lexical remote containment, C2042 the
parent directory is opened by a no-follow component walk, C2044 Windows opens are
binary.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from kimo_cli.tools.file import managed_wiki as mw


def _root(tmp_path: Path) -> Path:
    root = tmp_path / "wiki"
    root.mkdir()
    work = tmp_path / "work"
    work.mkdir()
    return root


# ---- C2044: Windows opens are binary ---------------------------------------


def test_windows_writes_open_binary(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    sentinel = 0x8000000  # stands in for os.O_BINARY on a POSIX test host
    monkeypatch.setattr(mw.os, "O_BINARY", sentinel, raising=False)
    real_open = os.open
    captured: list[int] = []

    def spy(path, flags, *args, **kwargs):  # type: ignore[no-untyped-def]
        captured.append(flags)
        return real_open(path, flags & ~sentinel, *args, **kwargs)

    monkeypatch.setattr(mw.os, "open", spy)
    root = _root(tmp_path)
    target = tmp_path / "work" / "page.md"

    assert mw._write_verified_windows(target, root, "hello\nworld", False) == 11
    assert mw._write_verified_windows(target, root, "!", True) == 1

    assert captured and all(flags & sentinel for flags in captured), "every open is binary"
    assert target.read_bytes() == b"hello\nworld!"


# ---- C2042: the parent is a no-follow walk, not resolve-then-open ----------


def test_parent_walk_refuses_a_symlinked_ancestor(tmp_path: Path) -> None:
    root = _root(tmp_path)
    work = tmp_path / "work"
    alias = work / "alias"
    alias.symlink_to(root, target_is_directory=True)

    with pytest.raises(mw.ManagedWikiMutationBlocked):
        mw._open_parent_dir(alias / "page.md", root)


def test_parent_walk_refuses_the_wiki_root_itself(tmp_path: Path) -> None:
    root = _root(tmp_path)
    (root / "sub").mkdir()

    with pytest.raises(mw.ManagedWikiMutationBlocked):
        mw._open_parent_dir(root / "sub" / "page.md", root)


def test_parent_walk_opens_an_ordinary_workspace_parent(tmp_path: Path) -> None:
    root = _root(tmp_path)
    work = tmp_path / "work"
    (work / "nested").mkdir()

    fd = mw._open_parent_dir(work / "nested" / "page.md", root)
    try:
        assert os.fstat(fd).st_ino == os.stat(work / "nested").st_ino
    finally:
        os.close(fd)


def test_verified_local_write_still_writes_outside_the_wiki(tmp_path: Path) -> None:
    root = _root(tmp_path)
    target = tmp_path / "work" / "page.md"

    assert mw._write_verified_local(target, root, "hello", False) == 5
    assert target.read_text() == "hello"


# ---- C1015: append uses O_APPEND -------------------------------------------


def test_append_open_uses_o_append(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _root(tmp_path)
    cwd_fd = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    real_open = os.open
    captured: list[int] = []

    def spy(path, flags, *args, **kwargs):  # type: ignore[no-untyped-def]
        captured.append(flags)
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(mw.os, "open", spy)
    try:
        fd = mw._open_verified_target(cwd_fd, "append.md", append=True)
        os.close(fd)
        assert captured and all(flags & os.O_APPEND for flags in captured)

        captured.clear()
        fd = mw._open_verified_target(cwd_fd, "truncate.md", append=False)
        os.close(fd)
        assert captured and not any(flags & os.O_APPEND for flags in captured)
    finally:
        os.close(cwd_fd)


def test_append_write_lands_at_the_end_without_seeking(tmp_path: Path) -> None:
    path = tmp_path / "log.md"
    path.write_text("head")
    fd = os.open(path, os.O_WRONLY | os.O_APPEND)
    try:
        # Even from position 0, the kernel appends because of O_APPEND.
        os.lseek(fd, 0, os.SEEK_SET)
        mw._write_fd(fd, b"tail", append=True)
    finally:
        os.close(fd)

    assert path.read_text() == "headtail"


# ---- C1017: remote containment is lexical and POSIX-only -------------------


@pytest.mark.parametrize(
    ("path", "root", "expected"),
    [
        ("/srv/wiki/index.md", "/srv/wiki", True),
        ("/srv/wiki", "/srv/wiki", True),
        ("/srv/wiki/./draft/a.md", "/srv/wiki/.", True),
        ("/srv/wiki/../wiki/draft/a.md", "/srv/wiki", True),
        ("/srv/wiki-other/a.md", "/srv/wiki", False),
        ("/srv/wiki\\draft\\a.md", "/srv/wiki", False),
        ("/any/path", "/", True),
        ("relative/path", "/srv/wiki", False),
    ],
)
def test_remote_containment_is_lexical_and_posix(path: str, root: str, expected: bool) -> None:
    assert mw._is_descendant_text(path, root) is expected
