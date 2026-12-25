"""Regression tests for OCR fix package pkg_021.

Covers:
- src/kimo_cli/background/store.py: C0794, C1993, C1994, C1996
- src/kimo_cli/cli/plugin.py: C0085, C0086, C0813, C0814, C0815
- packages/kosong/src/kosong/utils/jsonschema.py: C0641, C0642, C0643, C0644, C1930
- packaging/make_local_signing_identity.sh: C0048, C0708, C0709, C0710, C1964
"""

from __future__ import annotations

import json
import subprocess
import tempfile
import zipfile
from pathlib import Path
from typing import Any

import pytest
import typer

from kimo_cli.background.models import TaskConsumerState, TaskControl, TaskRuntime
from kimo_cli.background.store import BackgroundTaskStore
from kimo_cli.cli import plugin as plugin_cli

ROOT = Path(__file__).resolve().parents[1]
SIGNING_SCRIPT = ROOT / "packaging" / "make_local_signing_identity.sh"


@pytest.fixture
def store(tmp_path: Path) -> BackgroundTaskStore:
    return BackgroundTaskStore(tmp_path / "tasks")


# --------------------------------------------------------------------------- #
# store.py
# --------------------------------------------------------------------------- #


def test_c0794_unreadable_consumer_is_not_replaced_by_empty_defaults(
    store: BackgroundTaskStore,
) -> None:
    task_id = "ctest0001"
    store.task_dir(task_id)
    store.write_consumer(
        task_id,
        TaskConsumerState(delivered_wiki_checkpoint_keys=["k1", "k2"], last_seen_output_size=42),
    )
    assert store.read_consumer(task_id).delivered_wiki_checkpoint_keys == ["k1", "k2"]

    # Corrupted file: the read must fail loudly instead of yielding empty dedupe
    # keys that a caller would write back over the real history.
    store.consumer_path(task_id).write_text(
        '{"delivered_wiki_checkpoint_keys": [', encoding="utf-8"
    )

    with pytest.raises(ValueError):
        store.read_consumer(task_id)


def test_c1993_read_output_advances_cursor_by_raw_bytes(
    store: BackgroundTaskStore, tmp_path: Path
) -> None:
    task_id = "ctest0002"
    log = tmp_path / "output.log"
    # b"a\xe4\xb8\xadb" — a multi-byte char straddling offset 2.
    log.write_bytes(b"a\xe4\xb8\xadb")

    first = store.read_output(task_id, 2, 2, status="running", path_override=log)
    assert first.text == ""
    assert first.next_offset == 4
    assert first.eof is False

    second = store.read_output(task_id, first.next_offset, 2, status="running", path_override=log)
    assert second.text == "b"
    assert second.next_offset == 5
    assert second.eof is True


def test_c1993_read_output_rejects_negative_max_bytes(
    store: BackgroundTaskStore, tmp_path: Path
) -> None:
    task_id = "ctest0003"
    log = tmp_path / "output.log"
    log.write_bytes(b"x" * 4096)

    chunk = store.read_output(task_id, 0, -1, status="running", path_override=log)

    assert chunk.text == ""
    assert chunk.next_offset == 0


def test_c1994_unreadable_runtime_blocks_non_terminal_overwrite(store: BackgroundTaskStore) -> None:
    task_id = "ctest0004"
    store.task_dir(task_id)
    store.runtime_path(task_id).write_text('{"status":"running"', encoding="utf-8")

    store.write_runtime(task_id, TaskRuntime(status="running", worker_pid=123))

    # The guard refuses to replace an unreadable runtime with a non-terminal one.
    assert store.runtime_path(task_id).read_text(encoding="utf-8") == '{"status":"running"'

    # A terminal state (e.g. recover() marking the task lost) may replace it.
    store.write_runtime(task_id, TaskRuntime(status="lost"))
    assert json.loads(store.runtime_path(task_id).read_text(encoding="utf-8"))["status"] == "lost"


def test_c1994_terminal_runtime_is_still_protected(store: BackgroundTaskStore) -> None:
    task_id = "ctest0005"
    store.task_dir(task_id)
    store.write_runtime(task_id, TaskRuntime(status="completed"))
    store.write_runtime(task_id, TaskRuntime(status="running"))

    assert (
        json.loads(store.runtime_path(task_id).read_text(encoding="utf-8"))["status"] == "completed"
    )


def test_c1996_unreadable_control_does_not_look_like_no_kill_request(
    store: BackgroundTaskStore,
) -> None:
    task_id = "ctest0006"
    store.task_dir(task_id)
    store.write_control(task_id, TaskControl(kill_requested_at=123.45))
    assert store.read_control(task_id).kill_requested_at == 123.45

    store.control_path(task_id).write_text("not json", encoding="utf-8")

    with pytest.raises(ValueError):
        store.read_control(task_id)


def test_c1996_missing_control_still_defaults(store: BackgroundTaskStore) -> None:
    assert store.read_control("cmissing01").kill_requested_at is None
    assert store.read_consumer("cmissing01").delivered_wiki_checkpoint_keys == []


def test_c1995_update_runtime_mutates_inside_lock(store: BackgroundTaskStore) -> None:
    task_id = "ctest0007"
    store.task_dir(task_id)
    store.write_runtime(task_id, TaskRuntime(status="running"))

    def _mutate(runtime: TaskRuntime) -> TaskRuntime:
        return runtime.model_copy(update={"heartbeat_at": 99.0})

    updated = store.update_runtime(task_id, _mutate)

    assert updated is not None
    assert updated.heartbeat_at == 99.0
    assert store.read_runtime(task_id).heartbeat_at == 99.0

    # Terminal runtimes are never mutated.
    store.write_runtime(task_id, TaskRuntime(status="completed"))
    assert store.update_runtime(task_id, _mutate) is None


# --------------------------------------------------------------------------- #
# plugin.py
# --------------------------------------------------------------------------- #


def test_c0086_gitlab_nested_group_url_splits_on_dash_delimiter() -> None:
    clone_url, subpath, branch = plugin_cli._parse_git_url(
        "https://gitlab.com/group/subgroup/repo/-/tree/main/plugin"
    )

    assert clone_url == "https://gitlab.com/group/subgroup/repo"
    assert branch == "main"
    assert subpath == "plugin"


def test_c0086_plain_github_url_is_unchanged() -> None:
    assert plugin_cli._parse_git_url("https://github.com/org/repo") == (
        "https://github.com/org/repo",
        None,
        None,
    )
    assert plugin_cli._parse_git_url("https://github.com/org/repo/tree/main/plugin") == (
        "https://github.com/org/repo",
        "plugin",
        "main",
    )


def test_c0815_ssh_and_scp_git_urls_are_accepted() -> None:
    assert plugin_cli._looks_like_git_url("ssh://git@github.com/org/repo")
    assert plugin_cli._looks_like_git_url("git@bitbucket.org:org/repo")
    assert plugin_cli._looks_like_git_url("https://github.com/org/repo")
    assert not plugin_cli._looks_like_git_url("/some/local/dir")
    assert not plugin_cli._looks_like_git_url("https://example.com/not-a-repo")


def test_c0815_ssh_url_reaches_git_clone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[list[str]] = []

    def _mkdtemp(prefix: str = "") -> str:
        d = tmp_path / f"{prefix}{len(seen)}"
        d.mkdir()
        return str(d)

    def _run(cmd: Any = None, *args: Any, **kwargs: Any) -> Any:
        if isinstance(cmd, (list, tuple)) and cmd and cmd[0] == "git":
            seen.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 1, "", "fatal: auth failed")
        raise AssertionError(f"unexpected subprocess call: {cmd}")

    monkeypatch.setattr(tempfile, "mkdtemp", _mkdtemp)
    monkeypatch.setattr(subprocess, "run", _run)

    with pytest.raises(typer.Exit):
        plugin_cli._resolve_source("ssh://git@github.com/org/repo")

    assert seen and seen[0][:3] == ["git", "clone", "--depth"]
    assert "ssh://git@github.com/org/repo" in seen[0]


def test_c0814_git_clone_is_non_interactive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: dict[str, Any] = {}

    def _mkdtemp(prefix: str = "") -> str:
        d = tmp_path / prefix
        d.mkdir()
        return str(d)

    def _run(cmd: Any = None, *args: Any, **kwargs: Any) -> Any:
        if isinstance(cmd, (list, tuple)) and cmd and cmd[0] == "git":
            captured.update(kwargs)
            return subprocess.CompletedProcess(cmd, 1, "", "fatal: could not read Username")
        raise AssertionError(f"unexpected subprocess call: {cmd}")

    monkeypatch.setattr(tempfile, "mkdtemp", _mkdtemp)
    monkeypatch.setattr(subprocess, "run", _run)

    with pytest.raises(typer.Exit):
        plugin_cli._resolve_source("https://github.com/org/repo")

    assert captured["stdin"] is subprocess.DEVNULL
    assert captured["env"]["GIT_TERMINAL_PROMPT"] == "0"


class _ExplodingStream:
    def __init__(self, error: Exception) -> None:
        self._error = error

    def __enter__(self) -> _ExplodingStream:
        return self

    def __exit__(self, *exc: Any) -> bool:
        return False

    def raise_for_status(self) -> None:
        return None

    def iter_bytes(self) -> Any:
        raise self._error


def test_c0085_download_write_error_cleans_tmp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import httpx

    dirs: list[Path] = []

    def _mkdtemp(prefix: str = "") -> str:
        d = tmp_path / f"{prefix}{len(dirs)}"
        d.mkdir()
        dirs.append(d)
        return str(d)

    monkeypatch.setattr(tempfile, "mkdtemp", _mkdtemp)
    monkeypatch.setattr(
        httpx, "stream", lambda *a, **kw: _ExplodingStream(OSError(28, "No space left on device"))
    )

    with pytest.raises(typer.Exit):
        plugin_cli._resolve_source("https://example.com/plugin.zip")

    assert all(not d.exists() for d in dirs)


def _make_zip(path: Path, entries: dict[str, bytes]) -> Path:
    with zipfile.ZipFile(path, "w") as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return path


def test_c0813_zip_extraction_failure_cleans_tmp(tmp_path: Path) -> None:
    zip_path = _make_zip(tmp_path / "p.zip", {"plugin.json": b"{}"})
    tmp = tmp_path / "extract"
    tmp.mkdir()

    def _boom(self: zipfile.ZipFile, path: Any = None, *a: Any, **kw: Any) -> None:
        raise RuntimeError("encrypted member")

    original = zipfile.ZipFile.extractall
    zipfile.ZipFile.extractall = _boom  # type: ignore[method-assign]
    try:
        with pytest.raises(typer.Exit):
            plugin_cli._extract_zip_to_plugin(zip_path, tmp)
    finally:
        zipfile.ZipFile.extractall = original  # type: ignore[method-assign]

    assert not tmp.exists()


def test_c0813_zip_entry_count_is_bounded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    zip_path = _make_zip(
        tmp_path / "many.zip", {"a.txt": b"a", "b.txt": b"b", "plugin.json": b"{}"}
    )
    tmp = tmp_path / "extract2"
    tmp.mkdir()
    monkeypatch.setattr(plugin_cli, "_MAX_ZIP_ENTRIES", 1)

    with pytest.raises(typer.Exit):
        plugin_cli._extract_zip_to_plugin(zip_path, tmp)

    assert not tmp.exists()


def test_c0813_zip_uncompressed_size_is_bounded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    zip_path = _make_zip(tmp_path / "big.zip", {"plugin.json": b"{}" * 100})
    tmp = tmp_path / "extract3"
    tmp.mkdir()
    monkeypatch.setattr(plugin_cli, "_MAX_ZIP_UNCOMPRESSED_BYTES", 10)

    with pytest.raises(typer.Exit):
        plugin_cli._extract_zip_to_plugin(zip_path, tmp)

    assert not tmp.exists()


# --------------------------------------------------------------------------- #
# kosong jsonschema
# --------------------------------------------------------------------------- #


def test_c0641_ref_sibling_description_is_kept() -> None:
    from kosong.utils.jsonschema import deref_json_schema
    from pydantic import BaseModel, Field

    class Sub(BaseModel):
        """Sub model docstring."""

        value: str

    class Params(BaseModel):
        sub: Sub = Field(description="field description")

    resolved = deref_json_schema(Params.model_json_schema())  # type: ignore[arg-type]

    assert resolved["properties"]["sub"]["description"] == "field description"  # type: ignore[index]
    assert "properties" in resolved["properties"]["sub"]  # type: ignore[index]


def test_c0641_ref_sibling_constraints_are_merged() -> None:
    from kosong.utils.jsonschema import deref_json_schema

    schema: dict[str, Any] = {
        "$defs": {
            "A": {
                "type": "object",
                "properties": {"a": {"type": "string"}},
                "required": ["a"],
            }
        },
        "$ref": "#/$defs/A",
        "properties": {"b": {"type": "string"}},
        "required": ["b"],
    }

    resolved = deref_json_schema(schema)

    assert sorted(resolved["required"]) == ["a", "b"]
    assert sorted(resolved["properties"].keys()) == ["a", "b"]


def test_c0642_array_index_pointer_is_resolved() -> None:
    from kosong.utils.jsonschema import deref_json_schema

    schema: dict[str, Any] = {
        "allOf": [{"type": "object", "properties": {"x": {"type": "string"}}}],
        "properties": {"v": {"$ref": "#/allOf/0"}},
    }

    resolved = deref_json_schema(schema)

    assert resolved["properties"]["v"]["properties"]["x"] == {"type": "string"}


def test_c0643_anchor_fragment_is_resolved_or_left_alone() -> None:
    from kosong.utils.jsonschema import deref_json_schema

    anchored: dict[str, Any] = {
        "$defs": {"S": {"$anchor": "myAnchor", "type": "string"}},
        "properties": {"v": {"$ref": "#myAnchor"}},
    }
    resolved = deref_json_schema(anchored)
    assert resolved["properties"]["v"].get("type") == "string"

    unknown: dict[str, Any] = {"properties": {"v": {"$ref": "#nope"}}}
    kept = deref_json_schema(unknown)
    assert kept["properties"]["v"] == {"$ref": "#nope"}


def test_c0643_double_slash_pointer_keeps_empty_token() -> None:
    from kosong.utils.jsonschema import deref_json_schema

    schema: dict[str, Any] = {
        "": {"foo": {"type": "integer"}},
        "properties": {"v": {"$ref": "#//foo"}},
    }

    resolved = deref_json_schema(schema)

    assert resolved["properties"]["v"] == {"type": "integer"}


def test_c0644_ensure_property_types_walks_defs_and_conditionals() -> None:
    from kosong.utils.jsonschema import ensure_property_types

    schema: dict[str, Any] = {
        "type": "object",
        "properties": {"e": {"$ref": "#/$defs/E"}},
        "$defs": {"E": {"enum": ["a", "b"]}},
        "then": {"properties": {"c": {"enum": [1, 2]}}},
        "dependentSchemas": {"e": {"properties": {"d": {"enum": [True]}}}},
    }

    result = ensure_property_types(schema)

    assert result["$defs"]["E"]["type"] == "string"
    assert result["then"]["properties"]["c"]["type"] == "integer"
    assert result["dependentSchemas"]["e"]["properties"]["d"]["type"] == "boolean"


def test_c1930_ref_siblings_are_traversed_and_defs_kept() -> None:
    from kosong.utils.jsonschema import deref_json_schema

    schema: dict[str, Any] = {
        "$defs": {
            "A": {"type": "object", "properties": {"x": {"type": "string"}}},
            "B": {"type": "string"},
        },
        "$ref": "#/$defs/A",
        "allOf": [{"$ref": "#/$defs/B"}],
    }

    resolved = deref_json_schema(schema)

    assert resolved["allOf"][0] == {"type": "string"}
    assert "#/$defs/B" not in json.dumps(resolved)


# --------------------------------------------------------------------------- #
# packaging/make_local_signing_identity.sh
# --------------------------------------------------------------------------- #


def _script() -> str:
    return SIGNING_SCRIPT.read_text(encoding="utf-8")


def test_script_syntax_is_valid() -> None:
    result = subprocess.run(["bash", "-n", str(SIGNING_SCRIPT)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_c0708_trust_is_limited_to_code_signing() -> None:
    lines = [line for line in _script().splitlines() if "add-trusted-cert" in line]
    assert lines
    for line in lines:
        if line.lstrip().startswith("#"):
            continue
        assert "-p codeSign" in line


def test_c1964_import_does_not_grant_all_applications_access() -> None:
    lines = [
        line
        for line in _script().splitlines()
        if "security import" in line and line.lstrip().startswith("security import")
    ]
    assert lines
    for line in lines:
        assert " -A " not in f" {line} "
        assert "-T /usr/bin/codesign" in line


def test_c0710_find_identity_is_scoped_to_the_target_keychain() -> None:
    script = _script()
    assert 'find-identity -v -p codesigning "$KEYCHAIN"' in script
    assert "find-identity -v -p codesigning |" not in script
    assert "find-identity -v -p codesigning 2>/dev/null |" not in script


def test_c0048_existing_untrusted_certificate_is_reused_not_duplicated() -> None:
    script = _script()
    assert 'security find-certificate -c "$NAME" "$KEYCHAIN"' in script
    assert "trust_code_signing" in script
    # No early-exit grep that can SIGPIPE find-identity under `pipefail`.
    assert "grep -qF" not in script


def test_c0709_pkcs12_uses_portable_algorithms() -> None:
    script = _script()
    assert "-keypbe PBE-SHA1-3DES" in script
    assert "-certpbe PBE-SHA1-3DES" in script
    assert "-macalg sha1" in script
