"""Regression tests for the OCR fix package pkg_027 (scripts/install.sh)."""

from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "install.sh"


def _stub_uv(bin_dir: Path, log: Path, *, working: bool = True) -> None:
    bin_dir.mkdir(parents=True, exist_ok=True)
    uv = bin_dir / "uv"
    body = ["#!/usr/bin/env bash"]
    if not working:
        body.append("exit 127")
    else:
        body += [
            'if [ "$1" = "--version" ]; then echo "uv 0.13.15"; exit 0; fi',
            f'printf "%s\\n" "$*" >> "{log}"',
        ]
    uv.write_text("\n".join(body) + "\n")
    uv.chmod(uv.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _run(tmp_path: Path, path_dirs: list[Path], log: Path) -> subprocess.CompletedProcess:
    env = {
        "HOME": str(tmp_path / "home"),
        "PATH": os.pathsep.join([str(d) for d in path_dirs] + ["/usr/bin", "/bin"]),
        "UV_LOG": str(log),
    }
    return subprocess.run(
        ["/bin/bash", str(SCRIPT)], env=env, capture_output=True, text=True, check=False
    )


# --------------------------------------------------------------------------- #
# C1969: pinned installer, checksum verified, never piped into sh
# --------------------------------------------------------------------------- #


def test_installer_is_pinned_and_checksum_verified() -> None:
    text = SCRIPT.read_text(encoding="utf-8")

    assert "https://astral.sh/uv/${UV_VERSION}/install.sh" in text
    assert 'UV_VERSION="0.13.15"' in text
    assert "UV_INSTALLER_SHA256=" in text
    assert "| sh" not in text
    assert 'sh "$tmp"' in text
    assert 'rm -f "$tmp"' in text


# --------------------------------------------------------------------------- #
# C0737: the uv that actually ran is the one that was resolved
# --------------------------------------------------------------------------- #


def test_runs_the_resolved_uv_binary(tmp_path) -> None:
    log = tmp_path / "uv.log"
    bin_dir = tmp_path / "bin"
    _stub_uv(bin_dir, log)

    result = _run(tmp_path, [bin_dir], log)

    assert result.returncode == 0, result.stderr
    assert log.read_text() == "tool install --python 3.13 kimo-cli\n"


def test_a_broken_uv_is_reported_instead_of_used(tmp_path) -> None:
    log = tmp_path / "uv.log"
    bin_dir = tmp_path / "bin"
    _stub_uv(bin_dir, log, working=False)

    result = _run(tmp_path, [bin_dir], log)

    assert result.returncode != 0
    assert "not a working uv binary" in result.stderr


# --------------------------------------------------------------------------- #
# C0738: tell the user when the tool bin dir is not on their shell's PATH
# --------------------------------------------------------------------------- #


def test_prints_path_guidance_when_tool_bin_dir_was_not_on_path(tmp_path) -> None:
    log = tmp_path / "uv.log"
    bin_dir = tmp_path / "bin"
    _stub_uv(bin_dir, log)

    result = _run(tmp_path, [bin_dir], log)

    assert result.returncode == 0, result.stderr
    tool_bin = tmp_path / "home" / ".local" / "bin"
    assert f"installed into {tool_bin}, which is not on your shell's PATH" in result.stdout
    assert "uv tool update-shell" in result.stdout


def test_stays_quiet_when_tool_bin_dir_was_already_on_path(tmp_path) -> None:
    log = tmp_path / "uv.log"
    bin_dir = tmp_path / "home" / ".local" / "bin"
    _stub_uv(bin_dir, log)

    result = _run(tmp_path, [bin_dir], log)

    assert result.returncode == 0, result.stderr
    assert "PATH" not in result.stdout
