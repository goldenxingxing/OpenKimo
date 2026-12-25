"""Regression tests for OCR fixes in pkg_038."""

from __future__ import annotations

import json
from pathlib import Path

import click
import pytest

ROOT = Path(__file__).resolve().parents[1]


# --------------------------------------------------------------------------
# C0598 / C0599 — kosong chat_provider error mapping and Retry-After parsing
# --------------------------------------------------------------------------


def test_proxy_error_maps_to_connection_error() -> None:
    import httpx
    from kosong.chat_provider import APIConnectionError, convert_httpx_error

    assert isinstance(httpx.ProxyError("tunnel refused"), httpx.TransportError)
    assert isinstance(convert_httpx_error(httpx.ProxyError("tunnel refused")), APIConnectionError)


def test_parse_retry_after_ignores_non_finite_values() -> None:
    from kosong.chat_provider import parse_retry_after

    # "nan" must not short-circuit to 0.0 and swallow the fallback header.
    assert parse_retry_after({"retry-after-ms": "nan", "retry-after": "10"}) == 10.0
    assert parse_retry_after({"retry-after": "inf"}) is None
    assert parse_retry_after({"retry-after-ms": "1e309"}) is None
    # Finite values keep working.
    assert parse_retry_after({"retry-after-ms": "1500"}) == 1.5
    assert parse_retry_after({"retry-after": "3"}) == 3.0


# --------------------------------------------------------------------------
# C0804 / C0805 — lazy subcommand order and stable help metadata
# --------------------------------------------------------------------------


def _lazy_group() -> click.Group:
    from kimo_cli.cli._lazy_group import LazySubcommandGroup

    @click.group(cls=LazySubcommandGroup)
    def cli() -> None:
        pass

    @cli.command()
    def acp() -> None:
        pass

    assert isinstance(cli, click.Group)
    return cli


def test_resolving_lazy_command_keeps_listed_order() -> None:
    group = _lazy_group()
    ctx = click.Context(group)
    before = group.list_commands(ctx)
    assert group.get_command(ctx, "evolve") is not None
    after = group.list_commands(ctx)
    assert after == before
    assert after[-1] == "evolve"
    assert before[0] == "acp"
    # The resolved command stays out of the eager command table.
    assert "evolve" not in group.commands


# --------------------------------------------------------------------------
# C0871 / C0872 — plugin helpers wrap read/write failures in PluginError
# --------------------------------------------------------------------------


def _plugin_dir(tmp_path: Path) -> Path:
    plugin_dir = tmp_path / "p"
    plugin_dir.mkdir(parents=True, exist_ok=True)
    (plugin_dir / "plugin.json").write_text(
        json.dumps({"name": "demo", "version": "1.0.0"}), encoding="utf-8"
    )
    return plugin_dir


def test_inject_config_wraps_decode_and_write_errors(tmp_path: Path, monkeypatch) -> None:
    from kimo_cli.plugin import PluginError, PluginSpec, inject_config

    spec = PluginSpec(
        name="demo",
        version="1.0.0",
        config_file="config.json",
        inject={"api_key": "key"},
    )

    plugin_dir = _plugin_dir(tmp_path / "bad")
    (plugin_dir / "config.json").write_bytes(b"\xff\xfe not utf-8")
    with pytest.raises(PluginError):
        inject_config(plugin_dir, spec, {"api_key": "v"})

    plugin_dir = _plugin_dir(tmp_path / "ro")
    (plugin_dir / "config.json").write_text("{}", encoding="utf-8")

    def boom(*_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(Path, "write_text", boom)
    with pytest.raises(PluginError):
        inject_config(plugin_dir, spec, {"api_key": "v"})


def test_write_runtime_wraps_decode_and_write_errors(tmp_path: Path, monkeypatch) -> None:
    from kimo_cli.plugin import PluginError, PluginRuntime, write_runtime

    plugin_dir = tmp_path / "bad"
    plugin_dir.mkdir()
    (plugin_dir / "plugin.json").write_bytes(b"\xff\xfe not utf-8")
    with pytest.raises(PluginError):
        write_runtime(plugin_dir, PluginRuntime(host="h", host_version="1"))

    plugin_dir = _plugin_dir(tmp_path / "ro")
    runtime = PluginRuntime(host="h", host_version="1")

    def boom(*_args, **_kwargs):
        raise OSError("read-only file system")

    monkeypatch.setattr(Path, "write_text", boom)
    with pytest.raises(PluginError):
        write_runtime(plugin_dir, runtime)


# --------------------------------------------------------------------------
# C0941 — only <system-reminder>-wrapped text counts as a plan reminder
# --------------------------------------------------------------------------


def test_plan_reminder_requires_system_reminder_wrapper() -> None:
    from kosong.message import Message, TextPart

    from kimo_cli.soul.dynamic_injections.plan_mode import (
        _full_reminder,
        _has_plan_reminder,
        _sparse_reminder,
    )

    quoted = f"<system-reminder>\n{_sparse_reminder()}\n</system-reminder>"
    assert _has_plan_reminder(Message(role="user", content=[TextPart(text=quoted)]))

    # A user pasting CLI output quoting the wording, or a compaction summary
    # that mentions it after its own text, is not an injected reminder.
    pasted = f"here is what the CLI printed:\n{_sparse_reminder()}\n"
    assert not _has_plan_reminder(Message(role="user", content=[TextPart(text=pasted)]))
    summary = (
        f"Summary of the session so far. The reminder said: {_full_reminder().split(chr(10))[0]}"
    )
    assert not _has_plan_reminder(Message(role="user", content=[TextPart(text=summary)]))
    # A bare reminder as the whole message (hand-built / legacy shape) matches.
    assert _has_plan_reminder(Message(role="user", content=[TextPart(text=_sparse_reminder())]))

    # Several reminders joined into one TextPart still match.
    joined = (
        f"<system-reminder>\nunrelated\n</system-reminder>\n\n"
        f"<system-reminder>\n{_full_reminder()}\n</system-reminder>"
    )
    assert _has_plan_reminder(Message(role="user", content=[TextPart(text=joined)]))


# --------------------------------------------------------------------------
# C0009 / C0517 / C0017 / C0539 / C0540 / C0541 / C0542 / C1903 — CI + config
# --------------------------------------------------------------------------


def _read(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


def test_docs_pages_workflow_uses_supported_node_and_npm_cache() -> None:
    text = _read(".github/workflows/docs-pages.yml")
    assert 'node-version: "20"' not in text
    assert 'node-version: "24"' in text
    assert "cache: npm" in text
    assert "cache-dependency-path: docs/package-lock.json" in text
    # actions/cache on node_modules is negated by npm ci.
    assert "actions/cache@" not in text
    assert "docs/node_modules" not in text


def test_typos_workflow_has_timeout_and_pinned_action() -> None:
    text = _read(".github/workflows/typos.yml")
    assert "timeout-minutes: 5" in text
    assert "crate-ci/typos@v1.38.1" not in text
    assert "crate-ci/typos@80c8a4945eec0f6d464eaf9e65ed98ef085283d1" in text


def test_gitignore_covers_generated_build_info_and_windows_dist() -> None:
    text = _read(".gitignore")
    assert "src/kimo_cli/_build_info.py" in text
    assert "src/kimi_cli/_build_info.py" not in text
    assert "/dist-win/" in text


def test_typos_config_keeps_pyproject_exclusions() -> None:
    text = _read(".typos.toml")
    assert '"kimo.spec"' in text
    assert '"pyinstaller.py"' in text
    # Words only needed by the excluded pdf-viewer bundle are not whitelisted.
    for word in ("temporar", "profil"):
        assert f"{word} = " not in text
