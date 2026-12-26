"""Regression tests for OCR fix package pkg_002 — Settings save integrity.

The controller only touches AppKit for its window/alert; the logic under test
(`_collect_updates`, `_save`) is plain Python and is exercised here on a fake
controller so the tests run headless.
"""

from __future__ import annotations

import sys
import tomllib
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "packaging"))

from app_main import configtoml  # noqa: E402

pytest.importorskip("objc", reason="AppKit settings window requires macOS")
from app_main import settings_window as sw  # noqa: E402


class _ProviderRow:
    def __init__(
        self,
        name: str,
        *,
        api_key: str = "",
        base_url: str = "",
        model: str = "",
        ptype: str = "openai_legacy",
        default: bool = False,
        original_api_key: str = "",
    ) -> None:
        self._entry = {
            "name": name,
            "type": ptype,
            "api_key": api_key,
            "base_url": base_url,
            "model": model,
            "max_context_size": 128000,
            "capabilities": [],
        }
        self._default = default
        self.original_api_key = original_api_key

    def get_name(self) -> str:
        return self._entry["name"]

    def is_default(self) -> bool:
        return self._default

    def to_dict(self) -> dict:
        return dict(self._entry)


class _FakeController:
    _save = sw.SettingsController._save
    _collect_updates = sw.SettingsController._collect_updates

    def __init__(self, tmp_path: Path, *, rows=None, provider_rows=None, initial_default=""):
        self.paths_ref = SimpleNamespace(
            env_file=tmp_path / ".env",
            sessions_dir=tmp_path,
        )
        self.window_closed = False
        self.errors: list[str] = []
        self.saved: list[bool] = []
        self.rows = {}
        self.control_rows = rows or []
        self.provider_rows = provider_rows or []
        self.initial_default = initial_default
        self.initial_port = ""
        self._provider_rows_initial = len(self.provider_rows)
        self.other_skills_switch = None
        self.compaction_slider = None
        self._other_skills_initial = 0
        self._compaction_initial = None
        self.on_save = self.saved.append

    def _read_control(self, row):
        return row[1]

    def _error(self, msg):
        self.errors.append(msg)

    def window(self):
        return self

    def performClose_(self, _sender):
        self.window_closed = True


def _write_toml(tmp_path: Path, body: str) -> Path:
    path = tmp_path / "config.toml"
    path.write_text(body, encoding="utf-8")
    return path


def test_legacy_entries_honour_configured_model_and_context() -> None:
    """C0673: legacy synthesis keeps the values the runtime would have used."""
    entries = sw._legacy_entries(
        {
            "ANTHROPIC_API_KEY": "k",
            "ANTHROPIC_MODEL_NAME": "claude-3-5-haiku-20241022",
            "ANTHROPIC_MODEL_MAX_CONTEXT_SIZE": "200000",
            "OPENAI_API_KEY": "k2",
            "KIMO_MODEL_MAX_CONTEXT_SIZE": "262144",
        }
    )
    by_name = {e["name"]: e for e in entries}
    assert by_name["anthropic"]["model"] == "claude-3-5-haiku-20241022"
    assert by_name["anthropic"]["max_context_size"] == 200000
    assert by_name["openai"]["max_context_size"] == 262144


def test_clearing_a_field_removes_it_from_config_toml(tmp_path: Path) -> None:
    """C0674: a cleared api_key must not survive in config.toml."""
    path = _write_toml(
        tmp_path,
        '[providers.p]\napi_key = "secret"\nbase_url = "https://x"\n\n'
        '[models.p]\nprovider = "p"\nmodel = "m1"\n',
    )
    parsed = [{"name": "p", "api_key": "", "base_url": "", "model": ""}]

    configtoml.update_providers(path, parsed)
    configtoml.update_models(path, parsed)
    sw._clear_emptied_fields(path, parsed)

    loaded = tomllib.loads(path.read_text(encoding="utf-8"))
    assert "api_key" not in loaded["providers"]["p"]
    assert "base_url" not in loaded["providers"]["p"]
    assert "model" not in loaded["models"]["p"]


def test_untouched_empty_form_does_not_prune_config() -> None:
    """C1945: providers living only in config.toml survive a Save."""
    import tempfile

    with tempfile.TemporaryDirectory() as raw:
        tmp_path = Path(raw)
        toml_body = (
            'default_model = "m1"\n\n'
            '[providers.p]\ntype = "openai_legacy"\nbase_url = "https://x"\n\n'
            '[models.m1]\nprovider = "p"\nmodel = "m1"\n'
        )
        _write_toml(tmp_path, toml_body)
        (tmp_path / ".env").write_text("KIMO_WEB_PORT=8000\n", encoding="utf-8")
        controller = _FakeController(tmp_path, provider_rows=[])
        controller.initial_port = "8000"

        controller._save()

        loaded = tomllib.loads((tmp_path / "config.toml").read_text(encoding="utf-8"))
        assert "p" in loaded["providers"]
        assert "m1" in loaded["models"]
        assert controller.errors == []


def test_save_surfaces_compaction_write_failure(tmp_path=None) -> None:
    """C0676: a failed ratio write is reported and does not count as saved."""
    import tempfile

    with tempfile.TemporaryDirectory() as raw:
        tmp_path = Path(raw)
        (tmp_path / "config.toml").write_text("[loop_control]\n", encoding="utf-8")
        (tmp_path / ".env").write_text("KIMO_WEB_PORT=8000\n", encoding="utf-8")
        controller = _FakeController(tmp_path)
        controller.initial_port = "8000"
        controller.compaction_slider = SimpleNamespace(doubleValue=lambda: 0.8)
        controller._compaction_initial = 0.7

        def boom(*_args, **_kwargs):
            raise OSError("disk full")

        original = configtoml.set_compaction_ratio
        configtoml.set_compaction_ratio = boom
        try:
            controller._save()
        finally:
            configtoml.set_compaction_ratio = original

        assert any("auto-compaction" in e for e in controller.errors)
        assert controller.saved == []


def test_untouched_ratio_is_not_rewritten(tmp_path: Path) -> None:
    """C0676: a hand-edited ratio survives a Save that did not touch the slider."""
    path = _write_toml(tmp_path, "[loop_control]\ncompaction_trigger_ratio = 0.725\n")
    (tmp_path / ".env").write_text("KIMO_WEB_PORT=8000\n", encoding="utf-8")
    controller = _FakeController(tmp_path)
    controller.compaction_slider = SimpleNamespace(doubleValue=lambda: 0.725)
    # build_controller records the opened value rounded to two decimals
    controller._compaction_initial = round(0.725, 2)

    controller._save()

    loaded = tomllib.loads(path.read_text(encoding="utf-8"))
    assert loaded["loop_control"]["compaction_trigger_ratio"] == 0.725


def test_provider_without_model_is_rejected() -> None:
    """C1947: a partially filled provider row is an error, not a silent save."""
    rows = [_ProviderRow("p", api_key="k", model="")]
    controller = _FakeController(Path("/tmp"), provider_rows=rows)
    with pytest.raises(ValueError, match="model name"):
        controller._collect_updates()


def test_default_falls_back_when_initial_default_matches_nothing() -> None:
    """C1946: an unmatched initial default must not be written as default_model."""
    rows = [_ProviderRow("openai", api_key="k", model="gpt-4o")]
    controller = _FakeController(Path("/tmp"), provider_rows=rows, initial_default="stale")
    assert controller._collect_updates()["LLM_DEFAULT_PROVIDER"] == "openai"

    legacy = _FakeController(Path("/tmp"), provider_rows=rows, initial_default="openai_legacy")
    assert legacy._collect_updates()["LLM_DEFAULT_PROVIDER"] == "openai_legacy"


def test_rollback_restores_both_files_atomically(tmp_path: Path) -> None:
    """C0675: a failed sync restores .env and config.toml and says so."""
    config_body = '[providers.p]\ntype = "openai_legacy"\n'
    path = _write_toml(tmp_path, config_body)
    (tmp_path / ".env").write_text("KIMO_WEB_PORT=8000\n", encoding="utf-8")
    rows = [_ProviderRow("p2", api_key="k", model="m")]
    controller = _FakeController(tmp_path, provider_rows=rows)
    controller.initial_port = "8000"

    original = configtoml.update_providers

    def boom(*_args, **_kwargs):
        raise OSError("sync failed")

    configtoml.update_providers = boom
    try:
        controller._save()
    finally:
        configtoml.update_providers = original

    assert any("rolled back" in e for e in controller.errors)
    assert path.read_text(encoding="utf-8") == config_body
    assert (tmp_path / ".env").read_text(encoding="utf-8") == "KIMO_WEB_PORT=8000\n"
