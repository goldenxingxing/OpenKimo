"""Regression tests for W10 OCR fixes (M021, M022, M047, M049, C27)."""

from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from kaos.path import KaosPath

from kimo_cli.ui import theme as th

REPO_ROOT = Path(__file__).resolve().parents[2]
DEPS_MAKEFILE = REPO_ROOT / "src" / "kimo_cli" / "deps" / "Makefile"


# --- M021: scp-like git URLs without .git ------------------------------------


@pytest.mark.parametrize(
    "target, expected",
    [
        (
            "git@github.com:owner/repo",
            ("git@github.com:owner/repo", None, None),
        ),
        (
            "git@github.com:owner/repo/my-plugin",
            ("git@github.com:owner/repo", "my-plugin", None),
        ),
        (
            "git@gitlab.com:group/repo/-/tree/main/sub",
            ("git@gitlab.com:group/repo", "sub", "main"),
        ),
        (
            "git@github.com:org/repo.git",
            ("git@github.com:org/repo.git", None, None),
        ),
        (
            "git@github.com:org/repo.git/my-plugin",
            ("git@github.com:org/repo.git", "my-plugin", None),
        ),
        (
            "ssh://git@github.com/org/repo",
            ("ssh://git@github.com/org/repo", None, None),
        ),
        (
            "https://github.com/org/repo/tree/main/pkg",
            ("https://github.com/org/repo", "pkg", "main"),
        ),
    ],
)
def test_parse_git_url_scp_shorthand(
    target: str, expected: tuple[str, str | None, str | None]
) -> None:
    from kimo_cli.cli.plugin import _parse_git_url

    assert _parse_git_url(target) == expected


# --- M022: Makefile armv7l SHA256 and fail-closed ----------------------------


def _make_print_vars(*extra_args: str) -> str:
    stdin = 'print-vars:\n\t@echo "$(RG_TARGET)|$(RG_SHA256)|$(RG_URL)"\n'
    proc = subprocess.run(
        [
            "make",
            "-s",
            "-f",
            str(DEPS_MAKEFILE),
            "-f",
            "-",
            *extra_args,
            "print-vars",
        ],
        input=stdin,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def test_makefile_armv7l_has_sha256_and_valid_target() -> None:
    target, sha256, url = _make_print_vars("OS=Linux", "ARCH=armv7l").split("|")
    assert sha256 == "126182ae4c85892546aaabc406f2f9271c609ec7fd6603055783456b339a8f9e"
    assert len(sha256) == 64
    assert target in url
    assert "arm-unknown-linux-gnueabihf" not in url


def test_makefile_default_platform_dry_run_and_empty_sha_fail_closed(tmp_path: Path) -> None:
    # Default host dry-run must still succeed without make parse errors.
    proc = subprocess.run(
        ["make", "-f", str(DEPS_MAKEFILE), "-n", "download-ripgrep"],
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr

    # Explicitly clearing RG_SHA256 must abort the recipe before downloading.
    proc = subprocess.run(
        [
            "make",
            "-f",
            str(DEPS_MAKEFILE),
            "OS=Linux",
            "ARCH=armv7l",
            "RG_SHA256=",
            f"BIN_DIR={tmp_path / 'bin'}",
            f"TMP_DIR={tmp_path / 'tmp'}",
            "download-ripgrep",
        ],
        capture_output=True,
        text=True,
    )
    assert proc.returncode != 0
    assert "RG_SHA256" in proc.stderr
    assert not (tmp_path / "bin").exists()
    assert not (tmp_path / "tmp").exists()


# --- M047: setup writes to the active config file ----------------------------


def _setup_result():
    from pydantic import SecretStr

    from kimo_cli.auth.platforms import ModelInfo, Platform
    from kimo_cli.ui.shell.setup import _SetupResult

    platform = Platform(id="testplat", name="TestPlat", base_url="https://api.example.com")
    model = ModelInfo(
        id="m1",
        context_length=8192,
        supports_reasoning=False,
        supports_image_in=False,
        supports_video_in=False,
    )
    return _SetupResult(
        platform=platform,
        api_key=SecretStr("sk-test-key"),
        selected_model=model,
        models=[model],
        thinking=False,
    )


def test_apply_setup_result_writes_custom_config_only(tmp_path: Path, monkeypatch) -> None:
    from kimo_cli.config import get_default_config, load_config, save_config
    from kimo_cli.ui.shell.setup import _apply_setup_result

    default_file = tmp_path / "default_config.toml"
    custom_file = tmp_path / "custom_config.toml"
    save_config(get_default_config(), default_file)
    custom_cfg = get_default_config()
    custom_cfg.default_editor = "vim"
    save_config(custom_cfg, custom_file)
    default_before = default_file.read_bytes()

    monkeypatch.setattr("kimo_cli.config.get_config_file", lambda: default_file)

    _apply_setup_result(_setup_result(), config_file=custom_file)

    assert default_file.read_bytes() == default_before
    reloaded = load_config(custom_file)
    assert reloaded.default_editor == "vim"
    assert reloaded.models[reloaded.default_model].provider
    assert reloaded.models[reloaded.default_model].model == "m1"


async def test_login_passes_runtime_source_file(monkeypatch, tmp_path: Path) -> None:
    from kimo_cli.ui.shell import oauth

    custom_file = tmp_path / "custom.toml"
    fake_soul = SimpleNamespace(
        runtime=SimpleNamespace(config=SimpleNamespace(source_file=custom_file))
    )
    fake_app = SimpleNamespace(soul=SimpleNamespace(runtime=fake_soul.runtime))

    monkeypatch.setattr(oauth, "ensure_kimo_soul", lambda app: fake_soul)
    monkeypatch.setattr(oauth, "select_platform", AsyncMock(return_value=_setup_result().platform))
    setup_mock = AsyncMock(return_value=False)
    monkeypatch.setattr(oauth, "setup_platform", setup_mock)

    await oauth.login(fake_app, "")

    assert setup_mock.await_count == 1
    assert setup_mock.await_args.kwargs["config_file"] == custom_file


async def test_login_inline_config_does_not_touch_default(monkeypatch) -> None:
    from kimo_cli.ui.shell import oauth

    fake_soul = SimpleNamespace(runtime=SimpleNamespace(config=SimpleNamespace(source_file=None)))
    fake_app = SimpleNamespace(soul=SimpleNamespace(runtime=fake_soul.runtime))

    monkeypatch.setattr(oauth, "ensure_kimo_soul", lambda app: fake_soul)
    monkeypatch.setattr(oauth, "select_platform", AsyncMock(return_value=_setup_result().platform))
    setup_mock = AsyncMock(return_value=True)
    monkeypatch.setattr(oauth, "setup_platform", setup_mock)
    print_mock = Mock()
    monkeypatch.setattr(oauth.console, "print", print_mock)

    await oauth.login(fake_app, "")

    setup_mock.assert_not_awaited()
    assert "config file" in str(print_mock.call_args.args[0]).lower()


# --- M049: theme override validation -----------------------------------------


@pytest.fixture(autouse=True)
def _reset_custom_theme():
    th.clear_custom_theme()
    th.set_active_theme("dark")
    yield
    th.clear_custom_theme()
    th.set_active_theme("dark")


def test_theme_invalid_overrides_skipped_with_defaults_kept(tmp_path: Path) -> None:
    from prompt_toolkit.styles import Style as PTKStyle

    theme_file = tmp_path / "broken.toml"
    theme_file.write_text(
        """
name = "broken"
[diff]
add_bg = ["#12261e"]
del_bg = "not-a-real-color"
[toolbar]
cwd = "fg:#zzzzzz"
tip = 42
[mcp]
connected = "fg:#00ff00"
[prompt]
"bottom-toolbar" = "None"
"running-prompt-separator" = "fg:#123456"
[task_browser]
header = { fg = "#ffffff" }
""",
        encoding="utf-8",
    )
    custom = th.load_custom_theme(theme_file)
    th.set_custom_theme(custom)

    # Invalid entries dropped from the loaded overrides; valid ones kept.
    assert "add_bg" not in custom.diff
    assert "del_bg" not in custom.diff
    assert "cwd" not in custom.toolbar
    assert "tip" not in custom.toolbar
    assert custom.mcp["connected"] == "fg:#00ff00"
    assert "bottom-toolbar" not in custom.prompt
    assert custom.prompt["running-prompt-separator"] == "fg:#123456"
    assert "header" not in custom.task_browser

    # All getters must produce renderable styles without raising.
    assert th.get_diff_colors() == th._DIFF_DARK
    assert th.get_toolbar_colors().cwd == th._TOOLBAR_DARK.cwd
    assert th.get_mcp_prompt_colors().connected == "fg:#00ff00"
    assert isinstance(th.get_prompt_style(), PTKStyle)
    assert isinstance(th.get_task_browser_style(), PTKStyle)


def test_theme_direct_custom_theme_invalid_values_do_not_crash() -> None:
    th.set_custom_theme(
        th.CustomTheme(
            name="direct",
            diff={"add_bg": "definitely-not-a-color"},
            toolbar={"cwd": "not a color"},  # type: ignore[dict-item]
            mcp={"connected": None},  # type: ignore[dict-item]
            prompt={"bottom-toolbar": "None"},
            task_browser={"header": "bg:bogus"},
        )
    )
    assert th.get_diff_colors() == th._DIFF_DARK
    assert th.get_toolbar_colors() == th._TOOLBAR_DARK
    assert th.get_mcp_prompt_colors() == th._MCP_PROMPT_DARK
    th.get_prompt_style()
    th.get_task_browser_style()


# --- C27: invalid session IDs do not raise -----------------------------------


@pytest.mark.parametrize("target", ["bad session id!", "会话 中文", "foo;bar`baz`"])
async def test_resolve_import_source_invalid_session_id_returns_message(
    target: str, tmp_path: Path
) -> None:
    from kimo_cli.utils.export import resolve_import_source

    result = await resolve_import_source(target, "current-id", KaosPath(str(tmp_path)))
    assert isinstance(result, str)
    assert "not a valid file path or session ID" in result
