"""OCR fix package pkg_035: local Grep tool regressions.

- C0138: the search path is passed to rg as an absolute path.
- C1011: unusable cached binaries are not reused and are reinstalled after an exec failure.
- C1012: an install failure no longer replaces a successful result (or masks extraction errors).
- C1013: mtime collection/sorting for files_with_matches runs off the event loop.
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

import pytest

import kimo_cli.tools.file.grep_local as grep_local
from kimo_cli.tools.file.grep_local import (
    Grep,
    Params,
    _build_rg_args,
    _evict_cached_rg,
    _find_existing_rg,
    _install_staged_binary,
    _is_usable_rg,
    _mtime_or_zero,
)


def test_build_rg_args_passes_absolute_path() -> None:
    args = _build_rg_args("/usr/bin/rg", Params(pattern="x", path="relative/dir"))

    assert os.path.isabs(args[-1])
    assert args[-1] == os.path.abspath("relative/dir")


def test_is_usable_rg_checks_execute_bit(tmp_path: Path) -> None:
    binary = tmp_path / "rg"
    binary.write_text("#!/bin/sh\n", encoding="utf-8")
    binary.chmod(0o644)

    if os.name != "nt":
        assert _is_usable_rg(binary) is False
        binary.chmod(0o755)
    assert _is_usable_rg(binary) is True
    assert _is_usable_rg(tmp_path / "missing") is False


def test_evict_cached_rg_only_touches_share_bin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    share = tmp_path / "share"
    (share / "bin").mkdir(parents=True)
    cached = share / "bin" / "rg"
    cached.write_text("x", encoding="utf-8")
    other = tmp_path / "other-rg"
    other.write_text("x", encoding="utf-8")
    monkeypatch.setattr(grep_local, "get_share_dir", lambda: share)

    assert _evict_cached_rg(str(other)) is False
    assert other.exists()
    assert _evict_cached_rg(str(cached)) is True
    assert not cached.exists()


def test_install_staged_binary_keeps_concurrently_installed_binary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    destination = tmp_path / "rg"
    destination.write_text("#!/bin/sh\n", encoding="utf-8")
    destination.chmod(0o755)
    staged = tmp_path / ".rg.tmp"
    staged.write_text("new", encoding="utf-8")

    def _denied(src: object, dst: object) -> None:
        raise PermissionError("busy")

    monkeypatch.setattr(grep_local.os, "replace", _denied)

    _install_staged_binary(staged, destination)

    assert not staged.exists()
    assert destination.read_text(encoding="utf-8") == "#!/bin/sh\n"


def test_install_staged_binary_raises_without_usable_destination(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    destination = tmp_path / "rg"
    staged = tmp_path / ".rg.tmp"
    staged.write_text("new", encoding="utf-8")

    def _denied(src: object, dst: object) -> None:
        raise PermissionError("busy")

    monkeypatch.setattr(grep_local.os, "replace", _denied)

    with pytest.raises(RuntimeError, match="install"):
        _install_staged_binary(staged, destination)


@pytest.mark.skipif(os.name == "nt", reason="POSIX executable shim")
def test_grep_evicts_unusable_binary_and_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_rg = _find_existing_rg("rg")
    if not real_rg:
        pytest.skip("no real ripgrep binary available")
    real_rg = str(real_rg)

    share = tmp_path / "share"
    (share / "bin").mkdir(parents=True)
    bad = share / "bin" / "rg"
    bad.write_bytes(b"not an executable binary")
    bad.chmod(0o755)

    workdir = tmp_path / "work"
    workdir.mkdir()
    (workdir / "needle.txt").write_text("needle here\n", encoding="utf-8")

    calls: list[str] = []

    async def _ensure() -> str:
        calls.append("called")
        return str(bad) if len(calls) == 1 else real_rg

    monkeypatch.setattr(grep_local, "get_share_dir", lambda: share)
    monkeypatch.setattr(grep_local, "_ensure_rg_path", _ensure)

    result = asyncio.run(
        Grep()(Params(pattern="needle", path=str(workdir), output_mode="files_with_matches"))
    )

    assert not result.is_error
    assert len(calls) == 2
    assert not bad.exists()
    assert "needle.txt" in str(result.output)


@pytest.mark.skipif(os.name == "nt", reason="POSIX executable shim")
def test_mtime_sorting_runs_in_worker_thread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workdir = tmp_path / "work"
    workdir.mkdir()
    (workdir / "a.txt").write_text("needle\n", encoding="utf-8")
    (workdir / "b.txt").write_text("needle\n", encoding="utf-8")

    threaded: list[object] = []
    real_to_thread = asyncio.to_thread

    async def _recording_to_thread(func, *args, **kwargs):
        threaded.append(func)
        return await real_to_thread(func, *args, **kwargs)

    monkeypatch.setattr(grep_local.asyncio, "to_thread", _recording_to_thread)

    result = asyncio.run(
        Grep()(Params(pattern="needle", path=str(workdir), output_mode="files_with_matches"))
    )

    assert not result.is_error
    assert grep_local._sort_lines_by_mtime in threaded
    assert "a.txt" in str(result.output)


def test_mtime_or_zero_missing_file() -> None:
    assert _mtime_or_zero("/nonexistent/path/for/ocr/pkg035") == 0.0
