"""Regression tests for F15 round-2 OCR fixes."""

from __future__ import annotations

import asyncio
import json
import subprocess
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from kimo_cli.background.manager import BackgroundTaskManager
from kimo_cli.background.models import TaskControl, TaskSpec
from kimo_cli.background.store import BackgroundTaskStore
from kimo_cli.background.worker import run_background_task_worker, terminate_process_tree_windows
from kimo_cli.web.im import api as im_api
from kimo_cli.web.im import parser as im_parser
from kimo_cli.web.runner.process import SessionProcess


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


# --------------------------------------------------------------------- #
# R63: taskkill TimeoutExpired must not escape terminate_process_tree_windows
# --------------------------------------------------------------------- #
def test_taskkill_timeout_is_caught(monkeypatch: pytest.MonkeyPatch) -> None:
    from kimo_cli.background import worker as worker_mod

    def fake_run(*args: Any, **kwargs: Any) -> Any:
        raise subprocess.TimeoutExpired(args[0], kwargs.get("timeout", 5))

    monkeypatch.setattr(worker_mod.subprocess, "run", fake_run)
    # Neither force=True nor force=False may raise TimeoutExpired.
    terminate_process_tree_windows(4321, force=False)
    terminate_process_tree_windows(4321, force=True)


@pytest.mark.anyio
async def test_posix_signal_offloaded_and_terminal_state_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kimo_cli.background import worker as worker_mod

    store = BackgroundTaskStore(tmp_path)
    spec = TaskSpec(
        id="b7654321",
        kind="bash",
        session_id="sess",
        description="sleep then killed",
        tool_call_id="tc1",
        command="sleep 30",
        shell_name="bash",
        shell_path="/bin/bash",
        cwd=str(tmp_path),
        timeout_s=60,
    )
    store.create_task(spec)

    main_tid = threading.get_ident()
    signal_tids: list[int] = []
    real_signal = worker_mod._signal_process_group_posix

    def recording_signal(pgid: int, sig: int) -> None:
        signal_tids.append(threading.get_ident())
        real_signal(pgid, sig)

    monkeypatch.setattr(worker_mod, "_signal_process_group_posix", recording_signal)

    worker_task = asyncio.create_task(
        run_background_task_worker(
            store.task_dir(spec.id),
            heartbeat_interval_ms=200,
            control_poll_interval_ms=50,
            kill_grace_period_ms=50,
        )
    )
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        rt = store.read_runtime(spec.id)
        if rt.child_pid and rt.status == "running":
            break
        await asyncio.sleep(0.02)
    else:
        worker_task.cancel()
        pytest.fail("worker did not start child in time")

    control = TaskControl(kill_requested_at=time.time(), force=True, kill_reason="test")
    store.write_control(spec.id, control)
    await asyncio.wait_for(worker_task, timeout=10)

    assert signal_tids, "expected POSIX group signal to be invoked"
    assert all(tid != main_tid for tid in signal_tids)
    final = store.read_runtime(spec.id)
    assert final.status == "killed"
    assert final.finished_at is not None


# --------------------------------------------------------------------- #
# R62: _mark_task_* must merge onto latest snapshot under the store lock
# --------------------------------------------------------------------- #
def _bare_manager_with_store(root: Path) -> tuple[BackgroundTaskManager, BackgroundTaskStore]:
    mgr = object.__new__(BackgroundTaskManager)
    store = BackgroundTaskStore(root)
    mgr._store = store
    return mgr, store


def test_mark_task_preserves_fresh_heartbeat_fields(tmp_path: Path) -> None:
    mgr, store = _bare_manager_with_store(tmp_path)
    spec = TaskSpec(
        id="b1122334",
        kind="bash",
        session_id="sess",
        description="race test",
        tool_call_id="tc",
        command="sleep 5",
        shell_name="bash",
        shell_path="/bin/bash",
        cwd=str(tmp_path),
    )
    store.create_task(spec)
    runtime = store.read_runtime(spec.id)
    runtime.status = "running"
    runtime.heartbeat_at = 111.5
    runtime.last_progress_at = 99.5
    runtime.stalled_at = 120.0
    runtime.stall_diagnostics = {"idle_s": 20.5}
    store.write_runtime(spec.id, runtime)

    # Verify the read-modify-write happens inside the store runtime lock so no
    # concurrent lock-respecting heartbeat write can land mid-update.
    import contextlib
    import unittest.mock as mock

    lock_state = {"depth": 0}
    real_lock = store._runtime_lock

    @contextlib.contextmanager
    def tracking_lock(task_id: str):
        with real_lock(task_id):
            lock_state["depth"] += 1
            try:
                yield
            finally:
                lock_state["depth"] -= 1

    real_read = store.read_runtime

    def checked_read(task_id: str) -> Any:
        assert lock_state["depth"] > 0, "read_runtime must run under _runtime_lock"
        return real_read(task_id)

    from kimo_cli.background import store as store_mod

    real_atomic = store_mod.atomic_json_write

    def checked_atomic(data: Any, path: Path, **kw: Any) -> None:
        assert lock_state["depth"] > 0, "runtime write must run under _runtime_lock"
        real_atomic(data, path, **kw)

    with (
        mock.patch.object(store, "_runtime_lock", tracking_lock),
        mock.patch.object(store, "read_runtime", side_effect=checked_read),
        mock.patch.object(store_mod, "atomic_json_write", side_effect=checked_atomic),
    ):
        mgr._mark_task_completed(spec.id)

    done = real_read(spec.id)
    assert done.status == "completed"
    assert done.heartbeat_at == 111.5
    assert done.last_progress_at == 99.5
    assert done.stall_diagnostics == {"idle_s": 20.5}


def test_mark_task_running_under_lock_skips_terminal(tmp_path: Path) -> None:
    mgr, store = _bare_manager_with_store(tmp_path)
    spec = TaskSpec(
        id="b9988776",
        kind="bash",
        session_id="sess",
        description="terminal guard",
        tool_call_id="tc",
        command="true",
        shell_name="bash",
        shell_path="/bin/bash",
        cwd=str(tmp_path),
    )
    store.create_task(spec)
    mgr._mark_task_killed(spec.id, "done")
    mgr._mark_task_running(spec.id)
    assert store.read_runtime(spec.id).status == "killed"


# --------------------------------------------------------------------- #
# R224: unknown /api paths return JSON 404 instead of SPA index.html
# --------------------------------------------------------------------- #
def test_unknown_api_paths_return_404_json(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KIMO_SHARE_DIR", str(tmp_path))
    monkeypatch.setenv("KIMO_USE_CONTAINERS", "false")
    monkeypatch.delenv("KIMO_WEB_SESSION_TOKEN", raising=False)
    monkeypatch.setenv("KIMO_INITIAL_ADMIN_PASSWORD", "f15-test-admin-password")
    from kimo_cli.web.app import STATIC_DIR, create_app

    if not (STATIC_DIR / "index.html").exists():
        pytest.skip("web static assets not built")

    with TestClient(create_app()) as client:
        for path in ("/api/nonexistent", "/api", "/api/config/nonexistent"):
            resp = client.get(path)
            assert resp.status_code == 404, path
            assert "text/html" not in resp.headers.get("content-type", "")
        spa = client.get("/some-spa-route")
        assert spa.status_code == 200
        assert "text/html" in spa.headers.get("content-type", "")


# --------------------------------------------------------------------- #
# R232 + R239: IM db / media I/O offloaded to threads; large PNG saved as .png
# --------------------------------------------------------------------- #
@pytest.mark.anyio
async def test_im_db_calls_run_off_event_loop_thread() -> None:
    main_tid = threading.get_ident()
    tids: list[int] = []

    def fake_get_channel(channel_id: int) -> Any:
        tids.append(threading.get_ident())
        return SimpleNamespace(id=channel_id)

    async def noop_async(*args: Any, **kwargs: Any) -> None:
        return None

    fake_manager = SimpleNamespace(
        status=lambda cid: {"running": False},
        restart_channel=noop_async,
        remove_channel=noop_async,
    )
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(im_bridge=fake_manager)))

    import unittest.mock as mock

    row = SimpleNamespace(
        id=1,
        type="feishu",
        name="c",
        enabled=True,
        app_id="a",
        app_secret="",
        config={"timeout_seconds": 600},
    )
    with (
        mock.patch.object(
            im_api.db,
            "list_channels",
            side_effect=lambda: tids.append(threading.get_ident()) or [row],
        ),
        mock.patch.object(im_api.db, "get_channel", side_effect=fake_get_channel),
        mock.patch.object(
            im_api.db,
            "get_whitelist",
            side_effect=lambda cid: tids.append(threading.get_ident()) or ["ou_1"],
        ),
        mock.patch.object(
            im_api.db, "add_whitelist", side_effect=lambda *a: tids.append(threading.get_ident())
        ),
        mock.patch.object(
            im_api.db, "delete_pending", side_effect=lambda *a: tids.append(threading.get_ident())
        ),
    ):
        channels = await im_api.list_channels(request)
        assert len(channels) == 1
        wl = await im_api.get_whitelist(1)
        assert wl.open_ids == ["ou_1"]
        await im_api.approve_pending(1, "ou_1")

    assert tids and all(tid != main_tid for tid in tids)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("header", "expected_suffix"),
    [
        (b"\x89PNG\r\n\x1a\n", ".png"),
        (b"\xff\xd8\xff\xe0", ".jpg"),
        (b"GIF89a", ".gif"),
        (b"RIFF\x24\x00\x00\x00WEBPVP8 ", ".webp"),
    ],
)
async def test_large_image_saved_with_sniffed_suffix_and_off_loop(
    tmp_path: Path, header: bytes, expected_suffix: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    payload = header + b"\x00" * (2_000_000 - len(header))

    class FakeAPI:
        async def download_message_resource(self, *args: Any, **kwargs: Any) -> bytes:
            return payload

    main_tid = threading.get_ident()
    write_tids: list[int] = []
    real_write_bytes = Path.write_bytes

    def spy_write_bytes(self: Path, data: bytes) -> int:
        write_tids.append(threading.get_ident())
        return real_write_bytes(self, data)

    monkeypatch.setattr(Path, "write_bytes", spy_write_bytes)
    parser = im_parser.MessageParser(FakeAPI(), tmp_path)  # type: ignore[arg-type]
    parts = await parser.parse("m1", "image", json.dumps({"image_key": "img_k"}))

    assert parts and parts[0]["type"] == "text"
    saved = [p for p in tmp_path.iterdir() if p.is_file()]
    assert len(saved) == 1
    assert saved[0].suffix == expected_suffix
    assert saved[0].read_bytes() == payload
    assert write_tids and all(tid != main_tid for tid in write_tids)


# --------------------------------------------------------------------- #
# R243: concurrent drain_pending_prompt must not double-send or drop entries
# --------------------------------------------------------------------- #
def _prompt_raw(prompt_id: str) -> str:
    return json.dumps(
        {
            "jsonrpc": "2.0",
            "method": "prompt",
            "id": prompt_id,
            "params": {"user_input": prompt_id},
        }
    )


@pytest.mark.anyio
async def test_concurrent_drain_does_not_duplicate_or_drop_prompts() -> None:
    sp = SessionProcess(uuid4())
    sent: list[str] = []

    async def slow_send(message: str) -> None:
        # Yield before registering in-flight, like send_message awaiting start().
        await asyncio.sleep(0.03)
        sent.append(message)
        sp._in_flight_prompt_ids.add(json.loads(message)["id"])

    sp.send_message = slow_send  # type: ignore[method-assign]
    sp.enqueue_prompt("a", _prompt_raw("a"))
    sp.enqueue_prompt("b", _prompt_raw("b"))

    # Two overlapping drains race past the initial idle check simultaneously.
    await asyncio.gather(sp.drain_pending_prompt(), sp.drain_pending_prompt())
    assert sent == [_prompt_raw("a")]
    assert [pid for pid, _ in sp._pending_prompts] == ["b"]

    # Clear in-flight and drain the rest from multiple callers at once.
    sp._in_flight_prompt_ids.clear()
    await asyncio.gather(
        sp.drain_pending_prompt(),
        sp.drain_pending_prompt(),
        sp.drain_pending_prompt(),
    )
    assert sorted(sent) == sorted([_prompt_raw("a"), _prompt_raw("b")])
    assert sp.pending_prompt_count == 0
