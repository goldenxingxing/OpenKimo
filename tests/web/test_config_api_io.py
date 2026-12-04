"""Config API I/O discipline: file work off the event loop, serialized writes.

Three failure modes these pin:
* blocking file I/O on the event loop (every other request stalls behind a
  slow disk),
* two writers interleaving load -> mutate -> save and dropping one side's
  change (a read-modify-write lost update),
* the TOML endpoint accepting a body that is not TOML (wrong Content-Type, or
  a verbatim JSON payload) and writing it to disk.
"""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from kimo_cli.web.api import config as config_module


def _cfg() -> SimpleNamespace:
    return SimpleNamespace(
        providers={},
        models={},
        default_model="",
        default_thinking=False,
        loop_control=SimpleNamespace(compaction_trigger_ratio=0.7),
    )


@pytest.fixture(autouse=True)
def _no_access_checks(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config_module, "_ensure_config_access", lambda r: None)
    monkeypatch.setattr(config_module, "_ensure_sensitive_apis_allowed", lambda r: None)


@pytest.mark.asyncio
async def test_get_offloads_file_io(monkeypatch: pytest.MonkeyPatch) -> None:
    loop_thread = threading.get_ident()
    seen: list[int] = []

    def fake_build() -> object:
        seen.append(threading.get_ident())
        return "snapshot"

    monkeypatch.setattr(config_module, "_build_global_config", fake_build)

    result = await config_module.get_global_config(SimpleNamespace())

    assert result == "snapshot"
    assert seen and seen[0] != loop_thread


@pytest.mark.asyncio
async def test_get_toml_offloads_file_io(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    loop_thread = threading.get_ident()
    seen: list[int] = []
    target = tmp_path / "config.toml"
    target.write_text("default_thinking = true\n", encoding="utf-8")

    def fake_get_file():
        seen.append(threading.get_ident())
        return target

    monkeypatch.setattr(config_module, "get_config_file", fake_get_file)

    result = await config_module.get_config_toml(SimpleNamespace())

    assert "default_thinking" in result.content
    assert seen and all(t != loop_thread for t in seen)


@pytest.mark.asyncio
async def test_patch_read_modify_write_runs_off_the_event_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loop_thread = threading.get_ident()
    seen: list[int] = []

    monkeypatch.setattr(config_module, "get_effective_model_names", lambda: set())

    def fake_load() -> SimpleNamespace:
        seen.append(threading.get_ident())
        return _cfg()

    monkeypatch.setattr(config_module, "load_config", fake_load)
    monkeypatch.setattr(config_module, "save_config", lambda c: None)
    monkeypatch.setattr(
        config_module,
        "_build_global_config",
        lambda: config_module.GlobalConfig(
            default_model="", default_thinking=True, compaction_trigger_ratio=0.7, models=[]
        ),
    )

    class _Runner:
        async def restart_running_workers(self, **kw: object) -> SimpleNamespace:
            return SimpleNamespace(restarted_session_ids=[], skipped_busy_session_ids=[])

    request = config_module.UpdateGlobalConfigRequest(default_thinking=True)
    response = await config_module.update_global_config(
        request, SimpleNamespace(), runner=_Runner()
    )

    assert response.config.default_thinking is True
    assert seen and all(t != loop_thread for t in seen)


def test_write_lock_serializes_read_modify_write(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without the lock, two PATCHes interleave load/save and one wins silently."""
    monkeypatch.setattr(config_module, "get_effective_model_names", lambda: set())
    monkeypatch.setattr(config_module, "load_config", lambda: _cfg())
    overlap: list[bool] = []
    in_critical = threading.Event()

    def slow_save(c: object) -> None:
        if in_critical.is_set():
            overlap.append(True)
        in_critical.set()
        time.sleep(0.05)
        in_critical.clear()

    monkeypatch.setattr(config_module, "save_config", slow_save)

    request = config_module.UpdateGlobalConfigRequest(default_thinking=True)
    threads = [
        threading.Thread(target=config_module._apply_global_config_update, args=(request,))
        for _ in range(4)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert overlap == []


def test_toml_write_rejects_a_verbatim_json_body(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    monkeypatch.setattr(config_module, "get_config_file", lambda: tmp_path / "config.toml")

    with pytest.raises(HTTPException) as exc_info:
        config_module._write_config_toml('{"default_thinking": true}')

    assert exc_info.value.status_code == 400
    assert not (tmp_path / "config.toml").exists()


def test_toml_write_accepts_toml(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    target = tmp_path / "config.toml"
    monkeypatch.setattr(config_module, "get_config_file", lambda: target)

    config_module._write_config_toml("default_thinking = true\n")

    assert target.read_text(encoding="utf-8") == "default_thinking = true\n"


@pytest.mark.asyncio
async def test_toml_put_rejects_a_non_json_content_type() -> None:
    http_request = SimpleNamespace(headers={"content-type": "text/plain"})

    with pytest.raises(HTTPException) as exc_info:
        await config_module.update_config_toml(
            config_module.UpdateConfigTomlRequest(content="x"), http_request, runner=None
        )

    assert exc_info.value.status_code == 415
