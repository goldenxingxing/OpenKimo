"""Regression tests for OCR fix package pkg_015 (Makefile items).

Covers: C0018, C0019, C0543, C0544, C0545, C0546, C1904, C1905, C1906.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
MAKEFILE = REPO / "Makefile"
MAKE = shutil.which("make")

pytestmark = pytest.mark.skipif(MAKE is None, reason="make is required")


def _text() -> str:
    return MAKEFILE.read_text(encoding="utf-8")


def _phony_members() -> set[str]:
    members: set[str] = set()
    for line in _text().splitlines():
        if line.startswith(".PHONY:"):
            members.update(line.split(":", 1)[1].split())
    return members


def _recipe(target: str, *extra_old: str) -> str:
    cmd = [MAKE, "-n", "--no-print-directory"]
    for name in extra_old:
        cmd += ["-o", name]
    cmd.append(target)
    out = subprocess.run(cmd, cwd=REPO, capture_output=True, text=True, check=True)
    return out.stdout


# ---------------------------------------------------------------------------
# C0018: prepare also installs the vis dependencies
# ---------------------------------------------------------------------------


def test_c0018_prepare_installs_vis_dependencies():
    recipe = _recipe("prepare", "download-deps")
    assert "npm --prefix web ci" in recipe
    assert "npm --prefix vis ci" in recipe


# ---------------------------------------------------------------------------
# C0019 / C0545: phony declarations
# ---------------------------------------------------------------------------


def test_c0019_check_linux_is_phony():
    assert "check-linux" in _phony_members()


def test_c0545_test_web_is_phony():
    assert "test-web" in _phony_members()


# ---------------------------------------------------------------------------
# C0543: release sync and PyInstaller stay frozen / no-sources
# ---------------------------------------------------------------------------


def test_c0543_prepare_build_and_pyinstaller_are_frozen():
    assert "uv sync --frozen --all-extras --all-packages --no-sources" in _recipe(
        "prepare-build", "download-deps"
    )
    for target in ("build-bin", "build-bin-onedir"):
        recipe = _recipe(target, "build-web", "build-vis")
        # `uv run` rejects --frozen together with --no-sources; stay frozen and
        # install workspace extras/packages so PyInstaller sees the full env.
        assert "uv run --frozen --all-extras --all-packages pyinstaller" in recipe, target


# ---------------------------------------------------------------------------
# C0544: format-kimo-cli only touches the kimo-cli paths
# ---------------------------------------------------------------------------


def test_c0544_format_kimo_cli_is_scoped():
    recipe = _recipe("format-kimo-cli")
    ruff_lines = [ln for ln in recipe.splitlines() if "ruff" in ln]
    assert ruff_lines
    for line in ruff_lines:
        assert "src tests benchmarks" in line, line


# ---------------------------------------------------------------------------
# C1904 / C1905 / C0546: build recipes are checked against a fake `uv`
# ---------------------------------------------------------------------------


FAKE_UV = """#!/bin/sh
# Stands in for `uv` in the Makefile recipes.
if [ "$1" = "run" ]; then
  shift
  while [ "$1" = "--frozen" ] || [ "$1" = "--no-sources" ] || [ "$1" = "--all-extras" ] || [ "$1" = "--all-packages" ]; do shift; done
  cmd="$1"; shift
  case "$cmd" in
    scripts/inject_build_sha.py)
      printf 'BUILD_SHA = "%s"\\n' "deadbeefcafe" > src/kimo_cli/_build_info.py
      exit 0 ;;
    pyinstaller)
      distpath="dist"
      while [ $# -gt 0 ]; do
        case "$1" in
          --distpath) distpath="$2"; shift 2 ;;
          *) shift ;;
        esac
      done
      if [ "$FAKE_PRODUCE" = "onefile" ]; then
        mkdir -p "$distpath"
        printf '#!/bin/sh\\n' > "$distpath/kimo"
      elif [ "$FAKE_PRODUCE" = "onedir" ]; then
        mkdir -p "$distpath/kimo"
        printf '#!/bin/sh\\n' > "$distpath/kimo/kimo-exe"
      fi
      exit 0 ;;
  esac
  exit 0
fi
exit 0
"""

ORIGINAL_BUILD_INFO = 'BUILD_SHA = ""\n'


def _workspace(tmp_path: Path) -> Path:
    (tmp_path / "src" / "kimo_cli").mkdir(parents=True)
    (tmp_path / "src" / "kimo_cli" / "_build_info.py").write_text(
        ORIGINAL_BUILD_INFO, encoding="utf-8"
    )
    (tmp_path / "scripts").mkdir()
    (tmp_path / "packaging").mkdir()
    sign_app = tmp_path / "packaging" / "sign_app.sh"
    sign_app.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    sign_app.chmod(0o755)
    (tmp_path / "kimo.spec").write_text("# stub\n", encoding="utf-8")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    uv = bin_dir / "uv"
    uv.write_text(FAKE_UV, encoding="utf-8")
    uv.chmod(0o755)
    return tmp_path


def _run_recipe(recipe: str, cwd: Path, produce: str = "") -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env["PATH"] = f"{cwd / 'bin'}{os.pathsep}{env.get('PATH', '')}"
    env["FAKE_PRODUCE"] = produce
    env["APPLE_SIGNING_IDENTITY"] = ""
    return subprocess.run(
        ["/bin/bash", "-c", recipe], cwd=cwd, env=env, capture_output=True, text=True
    )


def test_c1904_onefile_build_fails_without_artifact(tmp_path: Path):
    recipe = _recipe("build-bin", "build-web", "build-vis")
    ws = _workspace(tmp_path)

    result = _run_recipe(recipe, ws, produce="")

    assert result.returncode != 0
    assert "no one-file executable" in result.stdout


def test_c1904_onefile_build_succeeds_with_artifact(tmp_path: Path):
    recipe = _recipe("build-bin", "build-web", "build-vis")
    ws = _workspace(tmp_path)

    result = _run_recipe(recipe, ws, produce="onefile")

    assert result.returncode == 0, result.stdout + result.stderr
    assert (ws / "dist" / "onefile" / "kimo").is_file()


def test_c1905_onedir_build_fails_without_executable(tmp_path: Path):
    recipe = _recipe("build-bin-onedir", "build-web", "build-vis")
    ws = _workspace(tmp_path)

    result = _run_recipe(recipe, ws, produce="")

    assert result.returncode != 0
    assert "no one-dir executable" in result.stdout


def test_c1905_onedir_build_renames_and_succeeds(tmp_path: Path):
    recipe = _recipe("build-bin-onedir", "build-web", "build-vis")
    ws = _workspace(tmp_path)

    result = _run_recipe(recipe, ws, produce="onedir")

    assert result.returncode == 0, result.stdout + result.stderr
    assert (ws / "dist" / "onedir" / "kimo" / "kimo").is_file()
    assert not (ws / "dist" / "onedir" / "kimo" / "kimo-exe").exists()


@pytest.mark.parametrize(
    ("target", "produce"),
    [("build-kimo-cli", ""), ("build-bin", "onefile"), ("build-bin-onedir", "onedir")],
)
def test_c0546_build_info_is_restored(tmp_path: Path, target: str, produce: str):
    recipe = _recipe(target, "build-web", "build-vis")
    ws = _workspace(tmp_path)

    _run_recipe(recipe, ws, produce=produce)

    assert (ws / "src" / "kimo_cli" / "_build_info.py").read_text(encoding="utf-8") == (
        ORIGINAL_BUILD_INFO
    )
    assert not (ws / "src" / "kimo_cli" / "_build_info.py.bak").exists()


# ---------------------------------------------------------------------------
# C1906: the two PyInstaller targets never share output directories
# ---------------------------------------------------------------------------


def test_c1906_pyinstaller_targets_are_serialised_and_separate():
    text = _text()
    assert re.search(r"^\.NOTPARALLEL:.*build-bin\b", text, re.M), (
        "targets must not run in parallel"
    )
    binary = _recipe("build-bin", "build-web", "build-vis")
    onedir = _recipe("build-bin-onedir", "build-web", "build-vis")
    assert "--distpath dist/onefile" in binary
    assert "--workpath build/onefile" in binary
    assert "--distpath dist/onedir" in onedir
    assert "--workpath build/onedir" in onedir
