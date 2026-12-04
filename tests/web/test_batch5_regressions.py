"""Regression tests for the fifth batch of reviewed backend findings.

Covers: adopt_proposal keeping its file I/O off the event loop, the TOML
endpoint refusing an empty body, the config reload acting on one env-file
snapshot, session handlers offloading blocking filesystem I/O, the sessions
cache being race-free and hand-out-safe, path resolution degrading instead of
500ing, and the IM bridge manager's done-callback identity guard and
serialized per-channel restart.
"""

from __future__ import annotations

import asyncio
import json
import os
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
from fastapi import HTTPException

# --------------------------------------------------------------------- #
# A1: adopt_proposal must not do its file/state I/O on the event loop
# --------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_adopt_proposal_runs_library_io_off_the_event_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kimo_cli.web.api import admin_evolution

    verify_dir = tmp_path / "verify_runs" / "prop1"
    verify_dir.mkdir(parents=True)
    (verify_dir / "evidence.json").write_text("{}", encoding="utf-8")

    loop_thread = threading.get_ident()
    threads: dict[str, int] = {}

    class _Library:
        def verify_runs_dir(self) -> Path:
            return tmp_path / "verify_runs"

        def adopt_proposal(self, proposal_id: str, evidence_path: Path, *, actor: str) -> None:
            threads["adopt"] = threading.get_ident()

        def current_generation_n(self) -> int:
            threads["generation"] = threading.get_ident()
            return 3

    monkeypatch.setattr(admin_evolution, "library", _Library())

    async def _open_gate() -> Any:
        return SimpleNamespace()

    monkeypatch.setattr(admin_evolution, "_gate_config", _open_gate)

    result = await admin_evolution.adopt_proposal("prop1", admin={"id": "u1"})

    assert result == {"adopted": "prop1", "generation_current": 3}
    assert threads["adopt"] != loop_thread
    assert threads["generation"] != loop_thread


# --------------------------------------------------------------------- #
# A2: an empty TOML body is rejected, never written
# --------------------------------------------------------------------- #


@pytest.mark.parametrize("body", ["", "   \n\t\n"])
def test_empty_toml_body_is_rejected_and_nothing_is_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str
) -> None:
    from kimo_cli.web.api import config as config_api

    config_file = tmp_path / "config.toml"
    config_file.write_text('default_model = "keep-me"\n', encoding="utf-8")
    monkeypatch.setattr(config_api, "get_config_file", lambda: config_file)

    with pytest.raises(HTTPException) as exc_info:
        config_api._write_config_toml(body)  # noqa: SLF001

    assert exc_info.value.status_code == 400
    assert config_file.read_text(encoding="utf-8") == 'default_model = "keep-me"\n'


# --------------------------------------------------------------------- #
# A3: one env-file snapshot drives both the environment and app.state
# --------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_apply_reload_reads_the_env_file_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kimo_cli.web import config_reload

    env_file = tmp_path / ".env"
    env_file.write_text(
        'LLM_PROVIDERS=[{"name":"fresh"}]\nKIMO_WEB_SESSION_TOKEN=tok1\n',
        encoding="utf-8",
    )
    monkeypatch.setenv(config_reload.ENV_FILE_VAR, str(env_file))
    # Snapshot and restore the reloadable keys ourselves: delenv() of a key
    # that is not set records nothing, so a key the reload *adds* would leak
    # into every later test (an app created there would demand the token).
    saved_env = {key: os.environ.get(key) for key in config_reload.RELOADABLE_KEYS}

    real_read = config_reload._read_env_values  # noqa: SLF001
    reads = 0

    def counting_read() -> dict[str, str] | None:
        nonlocal reads
        reads += 1
        return real_read()

    monkeypatch.setattr(config_reload, "_read_env_values", counting_read)

    class _Runner:
        async def restart_running_workers(self, *, reason: str, force: bool) -> Any:
            return SimpleNamespace(restarted_session_ids=[], skipped_busy_session_ids=[])

    app = SimpleNamespace(state=SimpleNamespace(session_token=None, lan_only=False))
    try:
        await config_reload.apply_reload(app, _Runner())

        assert reads == 1, "environment and app.state must share one snapshot"
        assert os.environ["LLM_PROVIDERS"] == '[{"name":"fresh"}]'
        assert app.state.session_token == "tok1"
    finally:
        for key, value in saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


# --------------------------------------------------------------------- #
# A4: session handlers offload their blocking filesystem I/O
# --------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_get_session_loads_off_the_event_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    from kimo_cli.web.api import sessions as sessions_api

    loop_thread = threading.get_ident()
    seen: list[int] = []

    def fake_load(session_id: Any) -> None:
        seen.append(threading.get_ident())
        return None

    monkeypatch.setattr(sessions_api, "load_session_by_id", fake_load)

    result = await sessions_api.get_session(uuid4(), SimpleNamespace(), SimpleNamespace())

    assert result is None
    assert seen and seen[0] != loop_thread


@pytest.mark.asyncio
async def test_startup_dir_metadata_read_runs_off_the_event_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kimo_cli.web import user_auth
    from kimo_cli.web.api import sessions as sessions_api

    loop_thread = threading.get_ident()
    seen: list[int] = []

    def fake_metadata() -> Any:
        seen.append(threading.get_ident())
        return SimpleNamespace(last_work_dir=None)

    monkeypatch.setattr(user_auth, "get_current_user", lambda req: None)
    monkeypatch.setattr(sessions_api, "load_metadata", fake_metadata)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(startup_dir=str(tmp_path))))

    assert await sessions_api.get_startup_dir(request) == str(tmp_path)
    assert seen and seen[0] != loop_thread


def test_write_model_override_merges_the_existing_config(tmp_path: Path) -> None:
    """The offloaded writer keeps the read-modify-write semantics."""
    from kimo_cli.web.api.sessions import _write_model_override  # noqa: SLF001

    cfg_file = tmp_path / "session_config.json"
    cfg_file.write_text('{"thinking": true}', encoding="utf-8")

    _write_model_override(tmp_path, "model-x")

    assert json.loads(cfg_file.read_text(encoding="utf-8")) == {
        "thinking": True,
        "model": "model-x",
    }


# --------------------------------------------------------------------- #
# A5: the sessions caches are race-free and hand out copies
# --------------------------------------------------------------------- #


def test_sessions_index_cache_builds_once_under_concurrency(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from kimo_cli.web.store import sessions as store

    store.invalidate_sessions_cache()
    builds = 0
    barrier = threading.Barrier(4)

    def fake_build() -> list[Any]:
        nonlocal builds
        builds += 1
        time.sleep(0.05)  # widen the check-then-act window
        return []

    monkeypatch.setattr(store, "_build_sessions_index", fake_build)

    def worker() -> None:
        barrier.wait()
        store._load_sessions_index_cached()  # noqa: SLF001

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    store.invalidate_sessions_cache()
    assert builds == 1, "a cache miss must be built once, not once per waiter"


def test_cached_session_lists_are_handed_out_as_copies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from kimo_cli.web.store import sessions as store

    entry = SimpleNamespace(title="t")
    monkeypatch.setattr(store, "_build_sessions_index", lambda: [entry])
    store.invalidate_sessions_cache()
    try:
        first = store._load_sessions_index_cached()  # noqa: SLF001
        first.append("pollution")  # type: ignore[arg-type]
        assert store._load_sessions_index_cached() == [entry]  # noqa: SLF001
    finally:
        store.invalidate_sessions_cache()


# --------------------------------------------------------------------- #
# B1: an unresolvable literal path degrades to "not found", not a 500
# --------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_resolve_literal_path_with_nul_byte_degrades_to_not_found() -> None:
    from kimo_cli.web.api.open_in import ResolvePathRequest, resolve_path

    # Path.resolve() raises ValueError for an embedded NUL (and RuntimeError
    # for a symlink loop on older Pythons); neither may escape as a 500.
    response = await resolve_path(ResolvePathRequest(path="bad\x00name"))

    assert response.found is False


# --------------------------------------------------------------------- #
# B2: a stale done callback must not clobber the replacement runtime
# --------------------------------------------------------------------- #


def test_stale_done_callback_cannot_clobber_the_replacement_runtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kimo_cli.web.im.manager import ImBridgeManager, _ChannelRuntime  # noqa: SLF001

    monkeypatch.setenv("KIMO_SHARE_DIR", str(tmp_path))
    manager = ImBridgeManager()
    stale = _ChannelRuntime(
        task=SimpleNamespace(), status={"running": False, "last_error": "old crash"}
    )
    replacement = _ChannelRuntime(
        task=SimpleNamespace(), status={"running": True, "last_error": None}
    )
    manager._runtimes[1] = replacement  # noqa: SLF001

    manager._remember(1, stale)  # noqa: SLF001

    assert manager._runtimes[1] is replacement  # noqa: SLF001
    assert 1 not in manager._last  # noqa: SLF001

    # The current runtime's own callback still pops and records as before.
    manager._remember(1, replacement)  # noqa: SLF001
    assert 1 not in manager._runtimes  # noqa: SLF001
    assert manager._last[1]["running"] is False  # noqa: SLF001
    assert manager._last[1]["last_error"] is None  # noqa: SLF001


# --------------------------------------------------------------------- #
# B3: concurrent restarts of one channel leave exactly one live adapter
# --------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_concurrent_restarts_leave_exactly_one_live_adapter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kimo_cli.web.im import db
    from kimo_cli.web.im.manager import ImBridgeManager

    monkeypatch.setenv("KIMO_SHARE_DIR", str(tmp_path))

    adapters: list[Any] = []

    class _Adapter:
        def __init__(self) -> None:
            self.cancelled = False

        async def start(self, ctx: Any) -> None:
            try:
                await asyncio.Event().wait()  # run until cancelled
            except asyncio.CancelledError:
                self.cancelled = True
                raise

    def build(self: Any, channel: Any) -> _Adapter:
        adapter = _Adapter()
        adapters.append(adapter)
        return adapter

    monkeypatch.setattr(ImBridgeManager, "_build_adapter", build)
    channel = db.ImChannelRow(
        id=1, type="feishu", name="ch", app_id="a", app_secret="s", enabled=True
    )
    monkeypatch.setattr("kimo_cli.web.im.manager.db.get_channel", lambda channel_id: channel)

    manager = ImBridgeManager()
    manager._spawn(channel)  # noqa: SLF001
    await asyncio.sleep(0)  # let the first adapter start

    await asyncio.gather(manager.restart_channel(1), manager.restart_channel(1))
    await asyncio.sleep(0)

    live = [adapter for adapter in adapters if not adapter.cancelled]
    assert len(live) == 1, "two concurrent restarts must not leave a stray adapter"
    assert list(manager._runtimes) == [1]  # noqa: SLF001

    await manager.stop()
