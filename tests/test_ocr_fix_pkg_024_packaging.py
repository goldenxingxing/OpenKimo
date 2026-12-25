"""Regression tests for OCR fix package pkg_024: Windows app_main_win paths,
seed_branding and the Settings window save path."""

from __future__ import annotations

import importlib
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
WIN_PATHS = ROOT / "packaging" / "app_main_win" / "paths.py"


def _win_paths():
    return importlib.import_module("packaging.app_main_win.paths")


def _win_settings():
    return importlib.import_module("packaging.app_main_win.settings_window")


def _seed_branding():
    return importlib.import_module("packaging.app_main.seed_branding")


# --------------------------------------------------------------------------- #
# paths.py (Windows)
# --------------------------------------------------------------------------- #


def test_c0681_userbase_bin_uses_the_nt_user_python_directory(monkeypatch, tmp_path: Path):
    paths = _win_paths()
    paths.app_paths.cache_clear()
    monkeypatch.setenv("APPDATA", str(tmp_path / "Roaming"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "Local"))
    try:
        p = paths.app_paths()
    finally:
        paths.app_paths.cache_clear()

    tag = f"Python{sys.version_info.major}{sys.version_info.minor}"
    assert p.userbase_bin == p.userbase / tag / "Scripts"


def test_c0682_dev_fallback_points_at_the_running_interpreter_and_repo_sources(
    monkeypatch, tmp_path: Path
):
    paths = _win_paths()
    paths.app_paths.cache_clear()
    monkeypatch.setenv("APPDATA", str(tmp_path / "Roaming"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "Local"))
    monkeypatch.setattr(paths, "_find_install_root", lambda: ROOT)
    try:
        p = paths.app_paths()
    finally:
        paths.app_paths.cache_clear()

    assert p.app_layer_python == Path(sys.executable).resolve()
    assert p.kimo_cli == ROOT / "src" / "kimo_cli"
    assert p.static_dir == ROOT / "src" / "kimo_cli" / "web" / "static"


def test_c0680_ensure_dirs_writes_pip_ini_once(monkeypatch, tmp_path: Path):
    paths = _win_paths()
    paths.app_paths.cache_clear()
    monkeypatch.setenv("APPDATA", str(tmp_path / "Roaming"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "Local"))
    monkeypatch.setattr(paths, "_windows_documents_dir", lambda: tmp_path / "Documents")
    try:
        p = paths.ensure_dirs()
        assert p.pip_conf == p.app_support / "pip.ini"
        assert p.pip_conf.read_text(encoding="utf-8") == "[install]\nuser = true\n"

        p.pip_conf.write_text("[install]\nuser = false\n", encoding="utf-8")
        paths.ensure_dirs()
        assert p.pip_conf.read_text(encoding="utf-8") == "[install]\nuser = false\n"
    finally:
        paths.app_paths.cache_clear()


def test_c1952_unsafe_app_name_falls_back_to_default(tmp_path: Path):
    paths = _win_paths()
    for bad in ("../../evil", "D:\\other", "/other", "CON", "nul", "a:b", "name.", "   "):
        (tmp_path / "brand.json").write_text(json.dumps({"app_name": bad}), encoding="utf-8")
        name, _ = paths._read_brand(tmp_path)
        assert name == "OpenKimo", bad

    (tmp_path / "brand.json").write_text(json.dumps({"app_name": "OpenKimo Pro"}), encoding="utf-8")
    assert paths._read_brand(tmp_path)[0] == "OpenKimo Pro"


# --------------------------------------------------------------------------- #
# seed_branding
# --------------------------------------------------------------------------- #


def _brand_paths(tmp_path: Path, seed: dict[str, object], env_text: str = "") -> SimpleNamespace:
    brand_json = tmp_path / "brand.json"
    brand_json.write_text(json.dumps({"branding_seed": seed}), encoding="utf-8")
    env_file = tmp_path / ".env"
    env_file.write_text(env_text, encoding="utf-8")
    return SimpleNamespace(brand_json=brand_json, env_file=env_file, sessions_dir=tmp_path / "s")


def test_c0666_non_string_seed_values_are_dropped(tmp_path: Path):
    sb = _seed_branding()
    paths = _brand_paths(
        tmp_path, {"brand_name": "OpenKimo", "logo": ["icon"], "version": {"n": 1}}
    )

    assert sb._load_seed(paths) == {"brand_name": "OpenKimo"}
    sb.seed_if_needed(paths)
    assert paths.sessions_dir.exists()


def test_c0040_wrapped_base64_asset_is_recognised(tmp_path: Path):
    sb = _seed_branding()
    data_url = sb._data_url_sha256("data:image/png;base64,YWJjZA==")
    assert data_url is not None
    wrapped = "data:image/png;base64,\nYWJj\nZA=="
    assert sb._data_url_sha256(wrapped) == data_url


def test_c1942_db_path_ignores_share_dir_override_in_env(tmp_path: Path):
    sb = _seed_branding()
    paths = _brand_paths(tmp_path, {}, env_text="KIMO_SHARE_DIR=/somewhere/else\n")
    assert sb._db_path(paths) == paths.sessions_dir / "users.db"


def test_c0665_seed_waits_for_a_concurrent_writer(tmp_path: Path):
    """The read-decide-write runs inside BEGIN IMMEDIATE, so a writer in another
    connection blocks it instead of racing it."""
    import sqlite3
    import threading
    import time

    sb = _seed_branding()
    paths = _brand_paths(tmp_path, {"brand_name": "OpenKimo"})
    db = paths.sessions_dir / "users.db"
    db.parent.mkdir(parents=True, exist_ok=True)
    holder = sqlite3.connect(str(db), isolation_level=None)
    holder.execute("CREATE TABLE branding (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    holder.execute("BEGIN IMMEDIATE")

    done = threading.Event()

    def run() -> None:
        sb.seed_if_needed(paths)
        done.set()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    time.sleep(0.3)
    assert not done.is_set(), "seed wrote while another connection held the write lock"
    holder.execute("ROLLBACK")
    holder.close()
    thread.join(timeout=5)
    assert done.is_set()


# --------------------------------------------------------------------------- #
# settings_window
# --------------------------------------------------------------------------- #


def _settings_paths(tmp_path: Path, env_text: str, toml_text: str) -> SimpleNamespace:
    sessions = tmp_path / "sessions"
    sessions.mkdir(parents=True, exist_ok=True)
    env_file = tmp_path / ".env"
    env_file.write_text(env_text, encoding="utf-8")
    if toml_text:
        (sessions / "config.toml").write_text(toml_text, encoding="utf-8")
    return SimpleNamespace(env_file=env_file, sessions_dir=sessions, app_support=tmp_path)


TOML = """default_model = "modelB"

[models.modelB]
provider = "p1"
model = "gpt-4"

[providers.p1]
type = "openai"
base_url = "http://x"
api_key = "k"
"""


def test_c0686_clearing_the_token_writes_an_explicit_empty_assignment(tmp_path: Path):
    sw = _win_settings()
    paths = _settings_paths(tmp_path, 'KIMO_WEB_SESSION_TOKEN="abc123"\n', TOML)
    api = sw.Api(paths)

    api.save_env({"KIMO_WEB_SESSION_TOKEN": ""}, False)

    text = paths.env_file.read_text(encoding="utf-8")
    assert "KIMO_WEB_SESSION_TOKEN=\n" in text
    assert "abc123" not in text


def test_c1956_load_env_failure_raises_instead_of_empty_dict(tmp_path: Path):
    sw = _win_settings()
    paths = SimpleNamespace(env_file=tmp_path, sessions_dir=tmp_path / "s", app_support=tmp_path)

    with pytest.raises(RuntimeError, match="Failed to load settings"):
        sw.Api(paths).load_env()


def test_c0688_stale_form_default_does_not_revert_toml(tmp_path: Path):
    sw = _win_settings()
    # .env says modelA (the stale form snapshot); the web selector has since
    # written modelB into config.toml.
    paths = _settings_paths(tmp_path, "LLM_DEFAULT_PROVIDER=modelA\n", TOML)
    api = sw.Api(paths)

    api.save_env({"LLM_PROVIDERS": "[]", "LLM_DEFAULT_PROVIDER": "modelA"}, False)

    toml_text = (paths.sessions_dir / "config.toml").read_text(encoding="utf-8")
    assert 'default_model = "modelB"' in toml_text
    assert "[models.modelB]" in toml_text


def test_c0688_partial_update_without_default_keeps_toml_default(tmp_path: Path):
    sw = _win_settings()
    paths = _settings_paths(tmp_path, "LLM_DEFAULT_PROVIDER=modelA\n", TOML)
    api = sw.Api(paths)

    api.save_env({"LLM_PROVIDERS": "[]"}, False)

    toml_text = (paths.sessions_dir / "config.toml").read_text(encoding="utf-8")
    assert 'default_model = "modelB"' in toml_text


def test_c1957_toml_failure_rolls_back_env_and_raises(tmp_path: Path, monkeypatch):
    sw = _win_settings()
    original_env = 'KIMO_WEB_PORT="5494"\nLLM_DEFAULT_PROVIDER=modelA\n'
    paths = _settings_paths(tmp_path, original_env, TOML)

    def boom(*args: object, **kwargs: object) -> None:
        raise PermissionError("config.toml is held open")

    monkeypatch.setattr(sw.configtoml, "update_models", boom)
    api = sw.Api(paths)

    with pytest.raises(RuntimeError, match="config.toml"):
        api.save_env({"LLM_PROVIDERS": "[]", "KIMO_WEB_PORT": "6000"}, False)

    assert paths.env_file.read_text(encoding="utf-8") == original_env
    assert (paths.sessions_dir / "config.toml").read_text(encoding="utf-8") == TOML
    assert api.exit_code == sw.EXIT_CANCEL
