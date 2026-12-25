"""Regression tests for OCR fix package pkg_037 (accuracy smoke runner script)."""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SCRIPT = _REPO_ROOT / "tests_ai" / "accuracy_smoke" / "scripts" / "run_smoke.sh"
_TASK_FILE = _REPO_ROOT / "tests_ai" / "accuracy_smoke" / "terminal_bench_2_tasks_default.txt"

pytestmark = pytest.mark.skipif(
    sys.platform == "win32" or shutil.which("bash") is None,
    reason="run_smoke.sh is a POSIX shell script",
)


def _write_executable(path: Path, body: str) -> None:
    path.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


def _first_task() -> str:
    for line in _TASK_FILE.read_text(encoding="utf-8").splitlines():
        if line.strip():
            return line.strip()
    raise AssertionError("task list is empty")


def _stub_environment(tmp_path: Path, *, model: str, harbor_rc: int):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    uv_log = tmp_path / "uv_pwd.log"
    _write_executable(bin_dir / "uv", f'pwd > "{uv_log}"\nexit 0\n')
    _write_executable(bin_dir / "harbor", f"exit {harbor_rc}\n")

    wheels = tmp_path / "wheels"
    wheels.mkdir()
    (wheels / "kimo_cli-0.1.0-py3-none-any.whl").write_text("", encoding="utf-8")

    bench = tmp_path / "bench"
    (bench / _first_task()).mkdir(parents=True)
    (bench / "README.md").write_text("# stub bench\n", encoding="utf-8")

    env = dict(os.environ)
    env.pop("OPENAI_API_KEY", None)
    env["PATH"] = f"{bin_dir}{os.pathsep}{env.get('PATH', '')}"
    env["KIMO_CLI_WHEEL_DIR"] = str(wheels)
    env["HARBOR_JOBS_DIR"] = str(tmp_path / "jobs")
    env["TERMINAL_BENCH_2_DIR"] = str(bench)
    env["HARBOR_MODEL"] = model
    return env, uv_log


def test_script_survives_a_failed_task_and_works_from_any_directory(tmp_path: Path) -> None:
    env, uv_log = _stub_environment(tmp_path, model="anthropic/claude-sonnet-4", harbor_rc=1)
    assert "OPENAI_API_KEY" not in env

    proc = subprocess.run(
        ["bash", str(_SCRIPT)],
        cwd=tmp_path,  # deliberately not the repo root
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )

    # C0196: a non-OpenAI model needs no OPENAI_API_KEY.
    assert proc.returncode == 0, proc.stderr
    assert "Missing API key" not in proc.stderr
    # C1353: `uv build --package kimo-cli` runs from the repo root.
    assert uv_log.read_text(encoding="utf-8").strip() == str(_REPO_ROOT)
    # C1356: one failing harbor run is reported and the loop continues.
    assert f"Warning: harbor run failed for task {_first_task()}" in proc.stderr
    assert "=== Accuracy smoke reward summary ===" in proc.stdout


def test_openai_model_still_requires_an_api_key(tmp_path: Path) -> None:
    env, _ = _stub_environment(tmp_path, model="openai/gpt-4o", harbor_rc=0)

    proc = subprocess.run(
        ["bash", str(_SCRIPT)],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )

    assert proc.returncode == 1
    assert "Missing API key" in proc.stderr
