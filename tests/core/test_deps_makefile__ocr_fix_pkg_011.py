"""Regression tests for OCR fix package pkg_011 (deps/Makefile download recipes)."""

from __future__ import annotations

import hashlib
import shutil
import subprocess
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[2]
_MAKEFILE = _ROOT / "src" / "kimo_cli" / "deps" / "Makefile"


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _run_make(target: str, *overrides: str, cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["make", "-f", str(_MAKEFILE), target, *overrides],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )


pytestmark = pytest.mark.skipif(
    shutil.which("make") is None or shutil.which("curl") is None,
    reason="needs make and curl",
)


def test_busybox_checksum_mismatch_fails_closed(tmp_path: Path) -> None:
    download = tmp_path / "downloaded-busybox.exe"
    download.write_bytes(b"not a verified busybox")
    bin_dir = tmp_path / "bin"
    tmp_dir = tmp_path / "tmp"

    result = _run_make(
        "download-busybox",
        f"BIN_DIR={bin_dir}",
        f"TMP_DIR={tmp_dir}",
        f"BUSYBOX_URL=file://{download}",
        "BUSYBOX_SHA256=" + "0" * 64,
        cwd=tmp_path,
    )

    assert result.returncode != 0, result.stdout + result.stderr
    assert not (bin_dir / "sh.exe").exists()


def test_busybox_existing_binary_with_wrong_hash_is_replaced(tmp_path: Path) -> None:
    download = tmp_path / "downloaded-busybox.exe"
    download.write_bytes(b"verified busybox payload")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "sh.exe").write_bytes(b"stale wrong architecture binary")
    tmp_dir = tmp_path / "tmp"

    result = _run_make(
        "download-busybox",
        f"BIN_DIR={bin_dir}",
        f"TMP_DIR={tmp_dir}",
        f"BUSYBOX_URL=file://{download}",
        f"BUSYBOX_SHA256={_sha256(download)}",
        cwd=tmp_path,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert (bin_dir / "sh.exe").read_bytes() == download.read_bytes()


def test_busybox_matching_existing_binary_is_kept(tmp_path: Path) -> None:
    existing = b"already verified busybox payload"
    download = tmp_path / "should-not-be-downloaded.exe"
    download.write_bytes(b"different payload")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "sh.exe").write_bytes(existing)
    tmp_dir = tmp_path / "tmp"

    result = _run_make(
        "download-busybox",
        f"BIN_DIR={bin_dir}",
        f"TMP_DIR={tmp_dir}",
        f"BUSYBOX_URL=file://{download}",
        f"BUSYBOX_SHA256={hashlib.sha256(existing).hexdigest()}",
        cwd=tmp_path,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert "already installed" in result.stdout
    assert (bin_dir / "sh.exe").read_bytes() == existing


def test_ripgrep_extraction_failure_is_not_reported_as_success(tmp_path: Path) -> None:
    archive = tmp_path / "ripgrep-15.0.0-broken.tar.gz"
    archive.write_bytes(b"not a tar archive")
    bin_dir = tmp_path / "bin"
    tmp_dir = tmp_path / "tmp"

    result = _run_make(
        "download-ripgrep",
        f"BIN_DIR={bin_dir}",
        f"TMP_DIR={tmp_dir}",
        f"RG_URL=file://{archive}",
        f"RG_SHA256={_sha256(archive)}",
        cwd=tmp_path,
    )

    assert result.returncode != 0, result.stdout + result.stderr
    assert not (bin_dir / "rg").exists()
    assert not (bin_dir / ".rg.staged").exists()
