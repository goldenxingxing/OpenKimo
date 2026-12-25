"""OCR fix package pkg_035: plugin manager regressions.

- C0873: symlinked plugin entries are handled as links, not followed to the target.
- C0874: backup cleanup clears read-only files and logs failures instead of swallowing them.
- C0875: dot-prefixed staging/backup artifacts are skipped by list/refresh.
- C0876: remove_plugin tolerates read-only files and wraps OSError in PluginError.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import kimo_cli.plugin.manager as manager_module
from kimo_cli.plugin import PluginError
from kimo_cli.plugin.manager import (
    install_plugin,
    list_plugins,
    refresh_plugin_configs,
    remove_plugin,
)


def _write_plugin(directory: Path, name: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "plugin.json").write_text(
        json.dumps({"name": name, "version": "1.0.0"}), encoding="utf-8"
    )
    return directory


def _make_source(tmp_path: Path, name: str) -> Path:
    src = tmp_path / "source" / name
    _write_plugin(src, name)
    return src


def test_symlink_to_sibling_is_unlinked_not_its_target(tmp_path: Path) -> None:
    plugins_dir = tmp_path / "plugins"
    target = _write_plugin(plugins_dir / "bar", "bar")
    (plugins_dir / "foo").symlink_to(target, target_is_directory=True)

    # Both entries resolve to the same manifest, but the link is still listed.
    assert [spec.name for spec in list_plugins(plugins_dir)] == ["bar", "bar"]

    remove_plugin("foo", plugins_dir)

    assert not (plugins_dir / "foo").exists()
    assert not (plugins_dir / "foo").is_symlink()
    assert (target / "plugin.json").is_file()


def test_install_over_symlink_keeps_target_intact(tmp_path: Path) -> None:
    plugins_dir = tmp_path / "plugins"
    target = _write_plugin(plugins_dir / "bar", "bar")
    (plugins_dir / "foo").symlink_to(target, target_is_directory=True)
    src = _make_source(tmp_path, "foo")

    install_plugin(
        source=src,
        plugins_dir=plugins_dir,
        host_values={},
        host_name="kimo-cli",
        host_version="1.0.0",
    )

    assert (target / "plugin.json").is_file()
    assert not (plugins_dir / "foo").is_symlink()
    assert (plugins_dir / "foo" / "plugin.json").is_file()


def test_list_and_refresh_skip_dot_prefixed_backups(tmp_path: Path) -> None:
    plugins_dir = tmp_path / "plugins"
    _write_plugin(plugins_dir / "real", "real")
    backup = _write_plugin(plugins_dir / ".real.old-abc12345", "real")

    assert [spec.name for spec in list_plugins(plugins_dir)] == ["real"]
    refresh_plugin_configs(plugins_dir, {"api_key": "x"})
    assert backup.is_dir()


def test_backup_cleanup_failure_is_logged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    plugins_dir = tmp_path / "plugins"
    src = _make_source(tmp_path, "demo")
    install_plugin(
        source=src,
        plugins_dir=plugins_dir,
        host_values={},
        host_name="kimo-cli",
        host_version="1.0.0",
    )

    warnings: list[str] = []
    monkeypatch.setattr(
        manager_module.logger,
        "warning",
        lambda message, **kwargs: warnings.append(str(message)),
    )
    original_remove = manager_module._remove_path

    def _failing_remove(path: Path) -> None:
        if ".old-" in path.name:
            raise PermissionError("in use")
        original_remove(path)

    monkeypatch.setattr(manager_module, "_remove_path", _failing_remove)

    install_plugin(
        source=src,
        plugins_dir=plugins_dir,
        host_values={},
        host_name="kimo-cli",
        host_version="1.0.0",
    )

    assert any("backup" in message for message in warnings)


def test_remove_plugin_clears_readonly_files(tmp_path: Path) -> None:
    plugins_dir = tmp_path / "plugins"
    plugin_dir = _write_plugin(plugins_dir / "demo", "demo")
    readonly = plugin_dir / "readonly.txt"
    readonly.write_text("x", encoding="utf-8")
    readonly.chmod(0o444)

    remove_plugin("demo", plugins_dir)

    assert not plugin_dir.exists()


def test_remove_plugin_wraps_os_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    plugins_dir = tmp_path / "plugins"
    _write_plugin(plugins_dir / "demo", "demo")

    def _denied(path: Path) -> None:
        raise PermissionError("denied")

    monkeypatch.setattr(manager_module, "_remove_path", _denied)

    with pytest.raises(PluginError) as exc_info:
        remove_plugin("demo", plugins_dir)
    assert isinstance(exc_info.value.__cause__, PermissionError)
