"""Regression tests for packaging/app_main_win/settings.html (OCR pkg_003).

Drives the real page through jsdom (see the sibling harness) — one case per
verified finding in packages/pkg_003.json.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
HARNESS = ROOT / "tests" / "settings_html_harness__ocr_fix_pkg_003.mjs"
NODE = shutil.which("node")
JSDOM = ROOT / "web" / "node_modules" / "jsdom"

pytestmark = pytest.mark.skipif(
    NODE is None or not JSDOM.is_dir(),
    reason="node + web/node_modules/jsdom are required for the settings.html harness",
)


def run_case(name: str) -> dict:
    assert NODE is not None
    proc = subprocess.run(
        [NODE, str(HARNESS), name],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_max_context_accepts_scientific_notation():
    # C0042: parseInt("1e6") stored max_context_size: 1.
    assert run_case("maxctx_scientific")["saved"] == 1_000_000


def test_port_confirm_text_says_cancel_also_saves():
    # C0043: the prompt claimed the changes were already in effect and Cancel
    # still saved; it now says so explicitly.
    result = run_case("port_confirm")
    assert result["saveCalls"] == 1
    assert result["savedPort"] == "6000"
    assert "already in effect" not in result["confirmMessage"]
    assert "Cancel also saves" in result["confirmMessage"]


def test_save_disables_button_and_ignores_second_click():
    # C0044: overlapping save_env calls from a double click.
    result = run_case("double_click")
    assert result["disabledDuringSave"] is True
    assert result["saveCalls"] == 1


def test_incomplete_default_row_is_rejected():
    # C0683: skipping the default row fell back to its own name as default.
    result = run_case("default_row_incomplete")
    assert result["defaultChecked"] is True
    assert result["saveCalls"] == 0
    assert "default" in result["error"].lower()
    assert result["error"]


def test_missing_capabilities_default_to_none():
    # C0684: absent capabilities defaulted to all four flags.
    result = run_case("caps_missing_defaults_empty")
    assert result["checked"] == []
    assert result["saved"] == []


def test_unknown_capability_is_preserved():
    # C0685: capability flags this build does not render were stripped.
    result = run_case("caps_unknown_preserved")
    assert result["checked"] == ["image_in"]
    assert "audio_in" in result["saved"]
    assert "image_in" in result["saved"]


def test_empty_load_result_keeps_save_disabled():
    # C1953: load_env() returns {} on failure; Save must not wipe the settings.
    result = run_case("load_env_empty_disables_save")
    assert result["saveDisabled"] is True
    assert result["saveCalls"] == 0
    assert "Failed to load settings" in result["error"]


def test_untouched_mask_with_trailing_space_saves_the_real_key():
    # C1954: trimmed comparison turned the mask into the stored key.
    result = run_case("key_trailing_space_untouched")
    assert result["savedKey"] == "sk-abc  "


def test_partial_mask_edit_is_rejected_and_mask_is_selected_on_focus():
    # C1954: bullets spliced into a new key were saved verbatim.
    result = run_case("key_partial_mask_edit_rejected")
    start, end, length = result["selection"]
    assert (start, end) == (0, length)
    assert result["saveCalls"] == 0
    assert "masked" in result["error"]


def test_yaml_providers_are_refused_instead_of_wiped():
    # C1955: a YAML LLM_PROVIDERS used to render an empty list with Save enabled.
    result = run_case("yaml_providers_refused")
    assert result["cardCount"] == 0
    assert result["saveDisabled"] is True
    assert result["saveCalls"] == 0
    assert "LLM_PROVIDERS" in result["error"]


def test_blank_providers_still_falls_back_to_legacy_keys():
    # C1955: only a genuinely blank LLM_PROVIDERS may fall back to legacy keys.
    result = run_case("blank_providers_uses_legacy")
    assert result["cardCount"] == 1
    assert result["saveDisabled"] is False
