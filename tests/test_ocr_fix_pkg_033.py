"""Regression tests for OCR fix package pkg_033."""

from __future__ import annotations

import contextlib
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

from kimo_cli.background.status_counts import (
    INTERRUPTED_NOTIFICATION_TYPES,
    _unseen_interrupted_count,
)
from kimo_cli.config import LLMProvider, get_default_config, load_config, save_config
from kimo_cli.hooks.engine import WireHookSubscription, normalize_wire_hook_timeout
from kimo_cli.mcp_store import _MCPCDocument, save_mcp_document
from kimo_cli.memory import paths as memory_paths
from kimo_cli.soul.denwarenji import DenwaRenji, DMail
from kimo_cli.web.runner.worker import resolve_session_agent_file
from kimo_cli.wiki.intent import detect_durable_intent, normalize_intent_text
from kimo_cli.wiki.schema import content_hash

REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# --------------------------------------------------------------------------- C0562
def test_feishu_config_rejects_non_bool_and_bad_timeout(tmp_path):
    config_mod = _load_module(
        "_feishu_config_pkg033",
        REPO_ROOT / "integrations" / "feishu-bridge" / "feishu_bridge" / "config.py",
    )
    base = {
        "feishu_app_id": "id",
        "feishu_app_secret": "secret",
        "openkimo_base_url": "http://127.0.0.1:5494",
        "data_dir": "data",
        "timeout_seconds": 600,
        "show_thinking": True,
        "group_chat_enabled": False,
    }
    (tmp_path / "config.json").write_text(json.dumps(base), encoding="utf-8")
    assert config_mod.load_config(tmp_path)["group_chat_enabled"] is False

    for bad in (
        {"group_chat_enabled": "false"},
        {"show_thinking": 1},
        {"data_dir": None},
        {"openkimo_base_url": None},
        {"timeout_seconds": "abc"},
        {"timeout_seconds": True},
        {"timeout_seconds": 0},
        {"timeout_seconds": -5},
    ):
        payload = {**base, **bad}
        (tmp_path / "config.json").write_text(json.dumps(payload), encoding="utf-8")
        with pytest.raises(SystemExit):
            config_mod.load_config(tmp_path)


# --------------------------------------------------------------------------- C0574
def test_kaos_path_derivation_keeps_flavor_after_backend_switch(monkeypatch):
    from pathlib import PurePosixPath, PureWindowsPath

    import kaos
    from kaos.path import KaosPath

    monkeypatch.setattr(kaos, "pathclass", lambda: PurePosixPath)
    path = KaosPath("/a/b/c")
    base = KaosPath("/a")

    monkeypatch.setattr(kaos, "pathclass", lambda: PureWindowsPath)
    assert isinstance(path._path, PurePosixPath)
    assert str(path.parent) == "/a/b"
    assert path.parent.is_absolute()
    assert str(path.joinpath("d")) == "/a/b/c/d"
    assert str(path.relative_to(base)) == "b/c"
    assert type((path / "d")._path) is PurePosixPath


# --------------------------------------------------------------------------- C0716
def test_build_web_checks_typescript_and_stale_node_modules(tmp_path, monkeypatch):
    build_web = _load_module("_build_web_pkg033", REPO_ROOT / "scripts" / "build_web.py")
    assert any(str(p).endswith("typescript.d.ts") for p in build_web.REQUIRED_WEB_TYPE_FILES)

    node_modules = tmp_path / "node_modules"
    node_modules.mkdir()
    marker = node_modules / ".package-lock.json"
    marker.write_text("{}", encoding="utf-8")
    package_json = tmp_path / "package.json"
    package_lock = tmp_path / "package-lock.json"
    package_json.write_text("{}", encoding="utf-8")
    package_lock.write_text("{}", encoding="utf-8")
    # The install marker is the newest file of a fresh install.
    marker.write_text("{}", encoding="utf-8")

    monkeypatch.setattr(build_web, "NODE_MODULES", node_modules)
    monkeypatch.setattr(build_web, "INSTALL_MARKER", marker)
    monkeypatch.setattr(build_web, "PACKAGE_JSON", package_json)
    monkeypatch.setattr(build_web, "PACKAGE_LOCK", package_lock)
    assert build_web.node_modules_is_stale() is False

    package_lock.write_text('{"lockfileVersion": 3}', encoding="utf-8")
    # Ensure the manifest is newer than the install marker regardless of fs resolution.
    import os

    os.utime(package_lock, (marker.stat().st_atime + 10, marker.stat().st_mtime + 10))
    assert build_web.node_modules_is_stale() is True


# --------------------------------------------------------------------------- C0749
def _run_python(script: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        check=False,
        cwd=str(REPO_ROOT),
    )


def test_kimo_cli_logger_respects_prior_enable():
    enabled_first = _run_python(
        "from loguru import logger as real\n"
        "real.enable('kimo_cli')\n"
        "import kimo_cli\n"
        "kimo_cli.logger.debug('probe')\n"
        "print(('kimo_cli.', False) in real._core.activation_list)\n"
    )
    assert enabled_first.returncode == 0, enabled_first.stderr
    assert enabled_first.stdout.strip().splitlines()[-1] == "False"

    default_disabled = _run_python(
        "from loguru import logger as real\n"
        "import kimo_cli\n"
        "kimo_cli.logger.debug('probe')\n"
        "print(('kimo_cli.', False) in real._core.activation_list)\n"
    )
    assert default_disabled.returncode == 0, default_disabled.stderr
    assert default_disabled.stdout.strip().splitlines()[-1] == "True"


# --------------------------------------------------------------------------- C0792
def test_status_counts_ignores_unhashable_event_type(tmp_path):
    notifications = tmp_path / "notifications"
    broken = notifications / "task-1"
    broken.mkdir(parents=True)
    (broken / "event.json").write_text(json.dumps({"type": []}), encoding="utf-8")
    (broken / "delivery.json").write_text(json.dumps({"sinks": {}}), encoding="utf-8")
    assert _unseen_interrupted_count(notifications) == 0

    valid_type = sorted(INTERRUPTED_NOTIFICATION_TYPES)[0]
    good = notifications / "task-2"
    good.mkdir()
    (good / "event.json").write_text(json.dumps({"type": valid_type}), encoding="utf-8")
    (good / "delivery.json").write_text(json.dumps({"sinks": {}}), encoding="utf-8")
    assert _unseen_interrupted_count(notifications) == 1


# --------------------------------------------------------------------------- C0845
def test_wire_hook_timeout_is_clamped():
    assert normalize_wire_hook_timeout(0) == 30
    assert normalize_wire_hook_timeout(-5) == 30
    assert normalize_wire_hook_timeout(86400) == 600
    assert normalize_wire_hook_timeout(5) == 5
    assert WireHookSubscription(id="a", event="PreToolUse", timeout=0).timeout == 30
    assert WireHookSubscription(id="a", event="PreToolUse", timeout=86400).timeout == 600


# --------------------------------------------------------------------------- C2004
def test_save_mcp_document_refreshes_base_between_saves(monkeypatch):
    from kimo_cli import mcp_store

    disk: dict[str, dict] = {}
    monkeypatch.setattr(mcp_store, "mcp_mutation_lock", contextlib.nullcontext)
    monkeypatch.setattr(mcp_store, "validate_mcp_document", lambda *a, **k: None)
    monkeypatch.setattr(mcp_store, "_read_mcp_document", lambda: json.loads(json.dumps(disk)))
    monkeypatch.setattr(
        mcp_store, "save_mcp_text", lambda content: disk.__setitem__("doc", json.loads(content))
    )
    monkeypatch.setattr(mcp_store, "get_global_mcp_config_file", lambda: Path("unused.json"))

    document = _MCPCDocument({"mcpServers": {"a": {"url": "https://a1.example/mcp"}}})
    document["mcpServers"]["a"]["url"] = "https://a2.example/mcp"
    save_mcp_document(document)
    assert disk["doc"]["mcpServers"]["a"]["url"] == "https://a2.example/mcp"

    # Reverting an already-saved edit must be written, not silently dropped.
    document["mcpServers"]["a"]["url"] = "https://a1.example/mcp"
    save_mcp_document(document)
    assert disk["doc"]["mcpServers"]["a"]["url"] == "https://a1.example/mcp"

    # A server added in an earlier save must be deletable in a later one.
    document["mcpServers"]["b"] = {"url": "https://b.example/mcp"}
    save_mcp_document(document)
    assert "b" in disk["doc"]["mcpServers"]
    del document["mcpServers"]["b"]
    save_mcp_document(document)
    assert "b" not in disk["doc"]["mcpServers"]


# --------------------------------------------------------------------------- C0861
def test_memory_share_root_defaults_to_kimo_dir(monkeypatch):
    monkeypatch.delenv("KIMO_SHARE_DIR", raising=False)
    assert memory_paths._share_root() == Path.home() / ".kimo"
    monkeypatch.setenv("KIMO_SHARE_DIR", str(Path.home() / ".kimo"))
    assert memory_paths._share_root() == Path.home() / ".kimo"


# --------------------------------------------------------------------------- C2026
def test_pending_dmail_is_dropped_at_new_step_boundary():
    denwa = DenwaRenji()
    denwa.set_n_checkpoints(3)
    denwa.send_dmail(DMail(message="hello", checkpoint_id=1))
    denwa.set_n_checkpoints(3)
    assert denwa.fetch_pending_dmail() is None


# --------------------------------------------------------------------------- C2054
async def test_visualize_keeps_reading_after_step_interrupted(monkeypatch):
    import importlib

    visualize_mod = importlib.import_module("kimo_cli.ui.print.visualize")
    from kimo_cli.utils.aioqueue import QueueShutDown
    from kimo_cli.wire.types import StepInterrupted

    class _FakeUI:
        def __init__(self, messages):
            self._messages = list(messages)

        async def receive(self):
            if not self._messages:
                raise QueueShutDown
            return self._messages.pop(0)

    class _FakeWire:
        def __init__(self, ui):
            self._ui = ui

        def ui_side(self, merge=False):
            return self._ui

    class _FakeHandler:
        def __init__(self):
            self.fed = []
            self.flushed = False

        def feed(self, msg):
            self.fed.append(msg)

        def flush(self):
            self.flushed = True

    handlers: list[_FakeHandler] = []

    def _factory():
        handler = _FakeHandler()
        handlers.append(handler)
        return handler

    monkeypatch.setattr(visualize_mod, "JsonPrinter", _factory)
    trailing = object()
    ui = _FakeUI([StepInterrupted(), trailing])
    await visualize_mod.visualize("stream-json", False, _FakeWire(ui))
    assert handlers[0].flushed is True
    assert handlers[0].fed[-1] is trailing


# --------------------------------------------------------------------------- C1110
def test_apply_setup_result_preserves_provider_options(tmp_path):
    from pydantic import SecretStr

    from kimo_cli.auth.platforms import ModelInfo, Platform, managed_provider_key
    from kimo_cli.ui.shell import setup as setup_mod

    config_file = tmp_path / "config.toml"
    platform = Platform(id="ocrfix", name="OCR Fix Platform", base_url="https://api.example/v1")
    provider_key = managed_provider_key(platform.id)
    config = get_default_config()
    config.providers[provider_key] = LLMProvider(
        type="openai_legacy",
        base_url="https://old.example/v1",
        api_key=SecretStr("old-key"),
        env={"EXTRA": "1"},
        custom_headers={"X-Test": "yes"},
        reasoning_key="thinking_content",
        replay_reasoning=False,
    )
    save_config(config, config_file)

    model = ModelInfo(
        id="m1",
        context_length=1000,
        supports_reasoning=False,
        supports_image_in=False,
        supports_video_in=False,
        display_name="M1",
    )
    result = setup_mod._SetupResult(
        platform=platform,
        api_key=SecretStr("new-key"),
        selected_model=model,
        models=[model],
        thinking=False,
    )
    setup_mod._apply_setup_result(result, config_file=config_file)

    saved = load_config(config_file)
    provider = saved.providers[provider_key]
    assert provider.api_key.get_secret_value() == "new-key"
    assert provider.base_url == "https://api.example/v1"
    assert provider.env == {"EXTRA": "1"}
    assert provider.custom_headers == {"X-Test": "yes"}
    assert provider.reasoning_key == "thinking_content"
    assert provider.replay_reasoning is False


# --------------------------------------------------------------------------- C1286
def test_resolve_session_agent_file_falls_back_when_missing(tmp_path):
    missing = tmp_path / "gone.yaml"
    assert resolve_session_agent_file({"agent_spec_path": str(missing)}) is None
    existing = tmp_path / "agent.yaml"
    existing.write_text("name: demo\n", encoding="utf-8")
    assert resolve_session_agent_file({"agent_spec_path": str(existing)}) == existing
    assert resolve_session_agent_file({}) is None


# --------------------------------------------------------------------------- C1299
def test_long_intent_normalized_hash_covers_whole_statement():
    prefix = "Remember this " + "a" * 4090
    first = prefix + " rule A"
    second = prefix + " rule B"
    intent_a = detect_durable_intent(first)
    intent_b = detect_durable_intent(second)
    assert intent_a is not None and intent_b is not None
    assert intent_a.raw_hash != intent_b.raw_hash
    assert intent_a.normalized_hash != intent_b.normalized_hash
    assert intent_a.normalized_hash == content_hash(normalize_intent_text(first).encode("utf-8"))


# --------------------------------------------------------------------------- C0526 / C1897
def test_release_workflows_pin_setup_uv_and_serialize_docs_publish():
    yaml = pytest.importorskip("yaml")
    pinned = "astral-sh/setup-uv@162b8acf397cb069dec09a3f5a9847cf71cfa46a"

    pykaos = yaml.safe_load(
        (REPO_ROOT / ".github" / "workflows" / "release-pykaos.yml").read_text(encoding="utf-8")
    )
    pykaos_uses = [
        step["uses"]
        for job in pykaos["jobs"].values()
        for step in job.get("steps", [])
        if step.get("uses", "").startswith("astral-sh/setup-uv@")
    ]
    # C1897: no floating tag/major refs for a third-party action.
    assert pykaos_uses == [pinned]

    kosong = yaml.safe_load(
        (REPO_ROOT / ".github" / "workflows" / "release-kosong.yml").read_text(encoding="utf-8")
    )
    docs = kosong["jobs"]["docs"]
    # C0526: every kosong tag writes the same gh-pages root, so the job must be
    # serialized across tags (not by ref, which is what the workflow level uses)
    # and a superseded tag must not overwrite the newest docs.
    concurrency = docs["concurrency"]
    assert concurrency["group"] == "kosong-docs-gh-pages"
    assert "${{" not in concurrency["group"]
    assert concurrency["cancel-in-progress"] is False
    publish = next(step for step in docs["steps"] if step.get("name") == "Publish docs to gh-pages")
    assert "ls-remote --tags" in publish["run"]
    assert "not the newest kosong release" in publish["run"]


# --------------------------------------------------------------------------- C1911
def test_jupyter_kernel_init_failure_propagates(monkeypatch):
    import types

    class FakeClient:
        def start_channels(self):
            pass

        def wait_for_ready(self, timeout=5):
            pass

    class FakeManager:
        connection_file = "kernel-fake.json"

        def start_kernel(self):
            pass

        def client(self):
            return FakeClient()

    psutil_stub = types.ModuleType("psutil")
    manager_stub = types.ModuleType("jupyter_client.manager")
    manager_stub.KernelManager = FakeManager  # type: ignore[attr-defined]
    package_stub = types.ModuleType("jupyter_client")
    package_stub.manager = manager_stub  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "psutil", psutil_stub)
    monkeypatch.setitem(sys.modules, "jupyter_client", package_stub)
    monkeypatch.setitem(sys.modules, "jupyter_client.manager", manager_stub)

    spec = importlib.util.spec_from_file_location(
        "pkg033_jupyter_kernel", REPO_ROOT / "app" / "jupyter_kernel.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    kernel = module.JupyterKernel.__new__(module.JupyterKernel)
    kernel.km = None
    kernel.kc = None
    kernel.connection_file = None
    kernel._starting = False
    shutdowns: list[bool] = []
    monkeypatch.setattr(kernel, "shutdown", lambda: shutdowns.append(True))
    monkeypatch.setattr(
        kernel,
        "execute",
        lambda code, timeout=30: module.ExecutionResult(
            success=False, output="", error="Timeout waiting for kernel"
        ),
    )

    # C1911: a failed init cell used to be swallowed, so the caller believed the
    # kernel was ready. It must raise and shut the half-started kernel down.
    with pytest.raises(RuntimeError, match="Kernel initialization did not complete"):
        kernel._start_kernel()
    assert shutdowns


# --------------------------------------------------------------------------- C0862
def test_save_metadata_preserves_other_process_field_updates(tmp_path, monkeypatch):
    from kimo_cli import metadata as metadata_mod
    from kimo_cli.metadata import Metadata, WorkDirMeta

    metadata_file = tmp_path / "kimo.json"
    monkeypatch.setattr(metadata_mod, "get_metadata_file", lambda: metadata_file)

    seed = Metadata(
        work_dirs=[WorkDirMeta(path="/wd", kaos="local", last_session_id="s1")],
        last_work_dir="/wd",
    )
    metadata_mod.save_metadata(seed)

    session_writer = metadata_mod.load_metadata()
    workdir_writer = metadata_mod.load_metadata()

    workdir_writer.last_work_dir = "/other"
    metadata_mod.save_metadata(workdir_writer)

    # A snapshot loaded before the other writer saved must not roll back
    # last_work_dir when it only changed last_session_id.
    session_writer.work_dirs[0].last_session_id = "s2"
    metadata_mod.save_metadata(session_writer)

    on_disk = metadata_mod.load_metadata()
    assert on_disk.last_work_dir == "/other"
    assert on_disk.work_dirs[0].last_session_id == "s2"

    # Deleting an entry is persisted rather than re-added from the stale copy.
    remover = metadata_mod.load_metadata()
    remover.work_dirs.clear()
    metadata_mod.save_metadata(remover)
    assert metadata_mod.load_metadata().work_dirs == []
