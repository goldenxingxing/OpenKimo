"""Phase 2 batch 4c: cross-process config file lock shared by CLI/web/desktop (C0656)."""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from pathlib import Path

from kimo_cli import config as config_mod
from kimo_cli.config import Config, config_file_lock, save_config

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT / "packaging") not in sys.path:
    sys.path.insert(0, str(ROOT / "packaging"))

from app_main import configtoml  # noqa: E402


def test_config_file_lock_is_reentrant_within_a_thread(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text("", encoding="utf-8")
    with config_file_lock(path), config_file_lock(path):
        path.write_text('default_model = "inner"\n', encoding="utf-8")
    assert "inner" in path.read_text(encoding="utf-8")


def test_config_file_lock_is_exclusive_across_processes(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text("", encoding="utf-8")
    script = (
        "import sys, time\n"
        "from pathlib import Path\n"
        "from kimo_cli.config import config_file_lock\n"
        "with config_file_lock(Path(sys.argv[1])):\n"
        "    print('locked', flush=True)\n"
        "    time.sleep(0.5)\n"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", script, str(path)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=os.environ.copy(),
    )
    try:
        assert proc.stdout is not None
        assert proc.stdout.readline().strip() == "locked"
        started = time.monotonic()
        with config_file_lock(path):
            elapsed = time.monotonic() - started
    finally:
        proc.wait(timeout=10)
    assert proc.returncode == 0, proc.stderr.read() if proc.stderr else ""
    assert elapsed >= 0.25


def test_configtoml_mutator_waits_on_the_shared_lock(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text('default_model = ""\n', encoding="utf-8")
    script = (
        "import sys, time\n"
        "from pathlib import Path\n"
        "from kimo_cli.config import config_file_lock\n"
        "with config_file_lock(Path(sys.argv[1])):\n"
        "    print('locked', flush=True)\n"
        "    time.sleep(0.5)\n"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", script, str(path)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=os.environ.copy(),
    )
    try:
        assert proc.stdout is not None
        assert proc.stdout.readline().strip() == "locked"
        started = time.monotonic()
        configtoml.set_skipped_skill_dirs(path, ["some-skill"])
        elapsed = time.monotonic() - started
    finally:
        proc.wait(timeout=10)
    assert elapsed >= 0.25
    assert "some-skill" in path.read_text(encoding="utf-8")


def test_save_config_takes_the_shared_lock(tmp_path: Path, monkeypatch) -> None:
    path = tmp_path / "config.toml"
    path.write_text("", encoding="utf-8")
    seen: list[Path] = []

    real = config_mod.config_file_lock

    def recording(target: Path):
        seen.append(target)
        return real(target)

    monkeypatch.setattr(config_mod, "config_file_lock", recording)
    save_config(Config.model_validate({}), path)
    assert seen and seen[0].name == "config.toml"
    assert path.exists()


def test_threads_are_serialized_by_the_same_lock(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text("", encoding="utf-8")
    entered = threading.Event()
    release = threading.Event()
    order: list[str] = []

    def holder() -> None:
        with config_file_lock(path):
            order.append("holder")
            entered.set()
            release.wait(timeout=5)

    def waiter() -> None:
        entered.wait(timeout=5)
        with config_file_lock(path):
            order.append("waiter")

    first = threading.Thread(target=holder)
    second = threading.Thread(target=waiter)
    first.start()
    second.start()
    time.sleep(0.1)
    assert order == ["holder"]
    release.set()
    first.join(timeout=5)
    second.join(timeout=5)
    assert order == ["holder", "waiter"]
