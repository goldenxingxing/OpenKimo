"""Regression tests for the OCR fix package pkg_027 (app_main.userenv)."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "packaging"))

from app_main import userenv  # noqa: E402


def _paths(tmp_path: Path) -> SimpleNamespace:
    runtime = tmp_path / "runtimes" / "cpython-3.12"
    bundled_python = runtime / "bin" / "python"
    bundled_python.parent.mkdir(parents=True, exist_ok=True)
    bundled_python.write_text("#!/bin/sh\n")
    cli_wrapper = tmp_path / "Resources" / "openkimo-cli"
    cli_wrapper.parent.mkdir(parents=True, exist_ok=True)
    cli_wrapper.write_text("#!/bin/sh\n")
    local_bin = tmp_path / "home" / ".local" / "bin"
    local_bin.mkdir(parents=True, exist_ok=True)
    return SimpleNamespace(
        userbase=tmp_path / "userbase",
        userbase_bin=tmp_path / "userbase" / "bin",
        pip_conf=tmp_path / "pip.conf",
        bundled_python_root=runtime,
        bundled_python_bin=runtime / "bin",
        bundled_python=bundled_python,
        cli_symlink=local_bin / "openkimo",
        cli_wrapper=cli_wrapper,
    )


# --------------------------------------------------------------------------- #
# C0677: setup() pre-creates the version-matched overlay site-packages
# --------------------------------------------------------------------------- #


def test_setup_precreates_overlay_site_packages_for_pythonpath(tmp_path) -> None:
    paths = _paths(tmp_path)
    site_packages = paths.userbase / "lib" / "python3.12" / "site-packages"
    assert not site_packages.exists()

    userenv.setup(paths)

    assert site_packages.is_dir()
    assert str(site_packages) in userenv.env_overlay(paths)["PYTHONPATH"].split(os.pathsep)
    assert userenv.user_site_packages(paths) == [str(site_packages)]


# --------------------------------------------------------------------------- #
# C1948: the CLI symlink never deletes user files or unrelated links
# --------------------------------------------------------------------------- #


def test_setup_keeps_existing_regular_file_at_cli_symlink(tmp_path) -> None:
    paths = _paths(tmp_path)
    paths.cli_symlink.write_text("#!/bin/sh\necho mine\n")

    userenv.setup(paths)

    assert not paths.cli_symlink.is_symlink()
    assert paths.cli_symlink.read_text() == "#!/bin/sh\necho mine\n"


def test_setup_keeps_unrelated_symlink_at_cli_symlink(tmp_path) -> None:
    paths = _paths(tmp_path)
    elsewhere = tmp_path / "somewhere" / "other-tool"
    elsewhere.parent.mkdir(parents=True)
    elsewhere.write_text("#!/bin/sh\n")
    paths.cli_symlink.symlink_to(elsewhere)
    old_target = os.readlink(paths.cli_symlink)

    userenv.setup(paths)

    assert paths.cli_symlink.is_symlink()
    assert os.readlink(paths.cli_symlink) == old_target


def test_setup_installs_cli_symlink_atomically_when_missing(tmp_path) -> None:
    paths = _paths(tmp_path)
    assert not paths.cli_symlink.exists()

    userenv.setup(paths)

    assert paths.cli_symlink.is_symlink()
    assert paths.cli_symlink.resolve() == paths.cli_wrapper.resolve()
    leftovers = list(paths.cli_symlink.parent.glob("*.tmp"))
    assert leftovers == []


def test_setup_replaces_stale_cli_wrapper_symlink(tmp_path) -> None:
    paths = _paths(tmp_path)
    stale = tmp_path / "Old.app" / "Contents" / "Resources" / "openkimo-cli"
    stale.parent.mkdir(parents=True)
    stale.write_text("#!/bin/sh\n")
    paths.cli_symlink.symlink_to(stale)

    userenv.setup(paths)

    assert paths.cli_symlink.resolve() == paths.cli_wrapper.resolve()
