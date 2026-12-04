"""Regression tests for the batch-4 runner/store/sessions/mcp fixes."""

from __future__ import annotations

import asyncio
import contextlib
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

import kimo_cli.web.api.mcp as mcp_api
import kimo_cli.web.api.sessions as sessions_api
import kimo_cli.web.runner.process as process_module
import kimo_cli.web.store.sessions as store
from kimo_cli.web.runner.process import KimoCLIRunner, SessionProcess

# ---------------------------------------------------------------------------
# 1. read-loop error must not leave an alive-but-unread worker
# ---------------------------------------------------------------------------


def _alive_process() -> MagicMock:
    process = MagicMock()
    process.returncode = None
    process.wait = AsyncMock(return_value=0)

    def _terminate() -> None:
        process.returncode = 0

    process.terminate = MagicMock(side_effect=_terminate)
    process.kill = MagicMock(side_effect=_terminate)
    return process


@pytest.mark.asyncio
async def test_read_loop_error_tears_down_alive_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(process_module, "AUTO_RESTART_DELAY_S", 0.01)
    sp = SessionProcess(uuid4())
    process = _alive_process()
    # stdout.readline fails mid-turn: this is the read-loop error path.
    process.stdout.readline = AsyncMock(side_effect=OSError("pipe exploded"))
    process.stderr.read = AsyncMock(return_value=b"")
    sp._process = process
    sp._worker_started_at = time.monotonic() - 100.0
    sp.restart_worker = AsyncMock(return_value=True)  # type: ignore[method-assign]

    await sp._read_loop()
    await asyncio.sleep(0.05)

    # The worker was terminated and detached — not left alive with nobody
    # reading its stdout — and recovery was scheduled.
    process.terminate.assert_called_once()
    assert sp._process is None
    assert not sp.is_alive
    sp.restart_worker.assert_awaited()


@pytest.mark.asyncio
async def test_recovery_requires_healthy_reader_not_just_alive_process(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(process_module, "AUTO_RESTART_DELAY_S", 0.0)

    # Alive worker, dead/absent read loop -> must be recovered.
    sp = SessionProcess(uuid4())
    sp._process = _alive_process()
    sp._read_task = None
    sp._worker_started_at = None
    sp.restart_worker = AsyncMock(return_value=True)  # type: ignore[method-assign]
    await sp._auto_restart_after_unexpected_exit(sp._lifecycle_generation)
    sp.restart_worker.assert_awaited()

    # Alive worker with a running read loop -> healthy, left alone.
    sp2 = SessionProcess(uuid4())
    sp2._process = _alive_process()
    sp2._read_task = asyncio.create_task(asyncio.sleep(60))
    sp2._worker_started_at = None
    sp2.restart_worker = AsyncMock(return_value=True)  # type: ignore[method-assign]
    try:
        await sp2._auto_restart_after_unexpected_exit(sp2._lifecycle_generation)
        sp2.restart_worker.assert_not_awaited()
    finally:
        sp2._read_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await sp2._read_task


# ---------------------------------------------------------------------------
# 2. runner stop invalidates every session's delayed lifecycle and harvests
#    exceptions from completed stop tasks
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_runner_stop_invalidates_delayed_restart_of_idle_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(process_module, "AUTO_RESTART_DELAY_S", 0.02)
    runner = KimoCLIRunner()
    session_id = uuid4()
    sp = SessionProcess(session_id)
    # Not running: no process at all, but an auto-restart sleeper is armed.
    sp.restart_worker = AsyncMock(return_value=True)  # type: ignore[method-assign]
    runner._sessions[session_id] = sp

    sp._schedule_auto_restart()
    await runner.stop()
    await asyncio.sleep(0.06)

    sp.restart_worker.assert_not_awaited()


@pytest.mark.asyncio
async def test_runner_stop_harvests_stop_task_exceptions() -> None:
    runner = KimoCLIRunner()
    good = SessionProcess(uuid4())
    bad = SessionProcess(uuid4())
    bad.stop = AsyncMock(side_effect=RuntimeError("stop exploded"))  # type: ignore[method-assign]
    runner._sessions[good.session_id] = good
    runner._sessions[bad.session_id] = bad

    # Must not raise, and the failing task's exception must be retrieved
    # (otherwise asyncio logs "exception was never retrieved").
    await runner.stop()


# ---------------------------------------------------------------------------
# 3. work-dirs listing filtered by the caller's allowed roots, cached per user
# ---------------------------------------------------------------------------


def _fake_metadata(paths: list[str]) -> SimpleNamespace:
    return SimpleNamespace(work_dirs=[SimpleNamespace(path=p) for p in paths])


@pytest.fixture
def work_dirs_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path, Path]:
    root = tmp_path / "root"
    inside = root / "project"
    outside = tmp_path / "elsewhere"
    inside.mkdir(parents=True)
    outside.mkdir()
    monkeypatch.setenv("KIMO_WEB_ALLOWED_WORK_DIRS", str(root))
    monkeypatch.delenv("KIMO_DEFAULT_WORK_DIR", raising=False)
    # pytest's tmp_path lives under /var/folders on macOS, which the
    # temp-dir filter would hide; the filter is not what is on trial here.
    monkeypatch.setattr(sessions_api, "_is_temp_work_dir", lambda path: False)
    return root, inside, outside


def test_work_dirs_filtered_by_caller_allowed_roots(
    work_dirs_env: tuple[Path, Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    root, inside, outside = work_dirs_env
    sessions_api.invalidate_work_dirs_cache()
    monkeypatch.setattr(
        sessions_api,
        "load_metadata",
        lambda: _fake_metadata([str(inside), str(outside), str(root)]),
    )
    user = {"id": "user-1", "role": "user", "auth_mode": "password"}

    result = sessions_api._get_work_dirs_sync(user)

    assert str(inside) in result
    assert str(root) in result
    assert str(outside) not in result


def test_work_dirs_cache_isolated_across_users(
    work_dirs_env: tuple[Path, Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, inside, outside = work_dirs_env
    sessions_api.invalidate_work_dirs_cache()
    monkeypatch.setattr(
        sessions_api, "load_metadata", lambda: _fake_metadata([str(inside), str(outside)])
    )
    user = {"id": "user-1", "role": "user", "auth_mode": "password"}

    user_result = sessions_api._get_work_dirs_sync(user)
    admin_result = sessions_api._get_work_dirs_sync({"id": "root", "role": "admin"})
    anon_result = sessions_api._get_work_dirs_sync(None)

    assert str(outside) not in user_result
    # Admins and anonymous/static-token callers keep the full picker (the
    # documented single-user compatibility in may_access_work_dir).
    assert str(outside) in admin_result
    assert str(outside) in anon_result
    # Different callers got their own cache entries — no cross-user bleed.
    # Anonymous shares the full-access partition: no anonymous-specific entry.
    assert set(sessions_api._work_dirs_cache) == {
        "user-1",
        sessions_api._WORK_DIRS_FULL_ACCESS_KEY,
    }


# ---------------------------------------------------------------------------
# 4. metadata read-modify-write holds a thread lock
# ---------------------------------------------------------------------------


def test_update_last_session_id_holds_metadata_lock(monkeypatch: pytest.MonkeyPatch) -> None:
    seen_locked: list[bool] = []
    saved: list[object] = []

    def fake_load() -> SimpleNamespace:
        seen_locked.append(sessions_api._metadata_rmw_lock.locked())
        metadata = SimpleNamespace(
            get_work_dir_meta=lambda wd: None,
            new_work_dir_meta=lambda wd: SimpleNamespace(last_session_id=None),
            work_dirs=[],
        )
        return metadata

    monkeypatch.setattr(sessions_api, "load_metadata", fake_load)
    monkeypatch.setattr(sessions_api, "save_metadata", lambda m: saved.append(m))

    session = SimpleNamespace(
        kimo_cli_session=SimpleNamespace(work_dir="/tmp/wd", id="sid-1"),
    )
    sessions_api._update_last_session_id(session)

    assert seen_locked == [True]
    assert len(saved) == 1


def test_delete_session_clears_last_session_id_under_lock(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    pytest.importorskip("fastapi")
    seen_locked: list[bool] = []
    session_id = uuid4()
    wd = SimpleNamespace(path="/tmp/wd", last_session_id=str(session_id))
    metadata = SimpleNamespace(work_dirs=[wd])

    def fake_load() -> SimpleNamespace:
        seen_locked.append(sessions_api._metadata_rmw_lock.locked())
        return metadata

    monkeypatch.setattr(sessions_api, "load_metadata", fake_load)
    monkeypatch.setattr(sessions_api, "save_metadata", lambda m: None)

    session_dir = tmp_path / "sessions" / "abc"
    session_dir.mkdir(parents=True)
    session = SimpleNamespace(
        kimo_cli_session=SimpleNamespace(
            work_dir_meta=wd,
            dir=session_dir,
            context_file=session_dir / "context.jsonl",
        ),
    )
    monkeypatch.setattr(sessions_api, "get_editable_session", lambda *a, **k: session)
    monkeypatch.setattr(sessions_api, "invalidate_sessions_cache", lambda: None)

    runner = SimpleNamespace(
        get_session=lambda sid: None,
        forget_session=AsyncMock(),
    )
    request = SimpleNamespace()

    asyncio.run(sessions_api.delete_session(session_id, request, runner))

    assert wd.last_session_id is None
    assert seen_locked and all(seen_locked)
    assert not session_dir.exists()


# ---------------------------------------------------------------------------
# 5/6/7/8. store auto-archive: throttle, stale state, delete race, legacy layout
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _reset_auto_archive(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(store, "_last_auto_archive_time", 0.0)


def _make_session_dir(sessions_root: Path, *, days_old: int) -> tuple[Path, Path]:
    session_dir = sessions_root / str(uuid4())
    session_dir.mkdir()
    context = session_dir / "context.jsonl"
    context.write_text("{}\n", encoding="utf-8")
    wire = session_dir / "wire.jsonl"
    wire.write_text("{}\n", encoding="utf-8")
    old = time.time() - days_old * 86400
    import os

    os.utime(context, (old, old))
    os.utime(wire, (old, old))
    return session_dir, context


def _install_fake_metadata(monkeypatch: pytest.MonkeyPatch, sessions_root: Path) -> None:
    wd = SimpleNamespace(path="/tmp/wd", readable_sessions_dirs=[sessions_root])
    monkeypatch.setattr(store, "load_metadata", lambda: SimpleNamespace(work_dirs=[wd]))


def test_auto_archive_throttled_and_single_flight(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sessions_root = tmp_path / "sessions"
    sessions_root.mkdir()
    _make_session_dir(sessions_root, days_old=30)
    _install_fake_metadata(monkeypatch, sessions_root)

    assert store.run_auto_archive() == 1
    # Immediately afterwards the throttle blocks a second run.
    assert store.run_auto_archive() == 0


def test_auto_archive_concurrent_runners_do_not_double_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sessions_root = tmp_path / "sessions"
    sessions_root.mkdir()
    _make_session_dir(sessions_root, days_old=30)
    _install_fake_metadata(monkeypatch, sessions_root)

    entered = threading.Event()
    release = threading.Event()
    scans = 0
    real_build = store._build_sessions_index

    def slow_build() -> list[store.SessionIndexEntry]:
        nonlocal scans
        scans += 1
        entered.set()
        release.wait(timeout=5)
        return real_build()

    monkeypatch.setattr(store, "_build_sessions_index", slow_build)

    results: list[int] = []
    t1 = threading.Thread(target=lambda: results.append(store.run_auto_archive()))
    t1.start()
    assert entered.wait(timeout=5)
    # Second call while the first holds the scan must not scan again.
    assert store.run_auto_archive() == 0
    release.set()
    t1.join(timeout=5)

    assert results == [1]
    assert scans == 1


def test_auto_archive_does_not_overwrite_concurrent_user_update(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A state change landing after the index scan must win over the stale copy."""
    sessions_root = tmp_path / "sessions"
    sessions_root.mkdir()
    session_dir, _ = _make_session_dir(sessions_root, days_old=30)
    _install_fake_metadata(monkeypatch, sessions_root)

    real_load = store.load_session_state
    loads = 0

    def racing_load(dir_path: Path) -> store.SessionState:
        # The index scan sees the old state; by the time auto-archive
        # re-reads before writing, the user has exempted the session.
        nonlocal loads
        loads += 1
        state = real_load(dir_path)
        if loads > 1:
            state.auto_archive_exempt = True
        return state

    monkeypatch.setattr(store, "load_session_state", racing_load)

    assert store.run_auto_archive() == 0
    assert not (session_dir / "state.json").exists() or not real_load(session_dir).archived


def test_auto_archive_skips_session_deleted_mid_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sessions_root = tmp_path / "sessions"
    sessions_root.mkdir()
    session_dir, context = _make_session_dir(sessions_root, days_old=30)
    _install_fake_metadata(monkeypatch, sessions_root)

    real_should = store._should_auto_archive
    checked = 0

    def deleting_should(last_updated, state) -> bool:
        nonlocal checked
        checked += 1
        if checked == 1:
            # Simulate the delete racing us right after the index scan.
            import shutil

            shutil.rmtree(session_dir)
        return real_should(last_updated, state)

    monkeypatch.setattr(store, "_should_auto_archive", deleting_should)

    assert store.run_auto_archive() == 0
    assert not context.exists()
    # The deleted session was not resurrected by a state write.
    assert not session_dir.exists()


def test_auto_archive_covers_legacy_layout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Legacy sessions (context directly below the root) get archived too."""
    sessions_root = tmp_path / "sessions"
    sessions_root.mkdir()
    legacy_id = uuid4()
    legacy_context = sessions_root / f"{legacy_id}.jsonl"
    legacy_context.write_text("{}\n", encoding="utf-8")
    import os

    old = time.time() - 30 * 86400
    os.utime(legacy_context, (old, old))
    _install_fake_metadata(monkeypatch, sessions_root)

    assert store.run_auto_archive() == 1

    # The per-session directory was created to hold the archived state; the
    # legacy context file itself is untouched.
    session_dir = sessions_root / str(legacy_id)
    assert legacy_context.exists()
    state = store.load_session_state(session_dir)
    assert state.archived


def test_index_skips_session_deleted_between_glob_and_stat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sessions_root = tmp_path / "sessions"
    sessions_root.mkdir()
    session_dir, context = _make_session_dir(sessions_root, days_old=1)
    _install_fake_metadata(monkeypatch, sessions_root)

    real_stat = Path.stat

    def vanishing_stat(self: Path, *args, **kwargs):
        if self == context or self == session_dir / "wire.jsonl":
            raise FileNotFoundError(str(self))
        return real_stat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", vanishing_stat)

    # Must not raise; the vanished session is simply skipped.
    entries = store._build_sessions_index()
    assert entries == []


# ---------------------------------------------------------------------------
# 9. deleting a legacy session removes its root-level context file
# ---------------------------------------------------------------------------


def test_delete_session_removes_legacy_context_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    sessions_root = tmp_path / "sessions"
    sessions_root.mkdir()
    session_id = uuid4()
    legacy_context = sessions_root / f"{session_id}.jsonl"
    legacy_context.write_text("{}\n", encoding="utf-8")
    session_dir = sessions_root / str(session_id)  # may not even exist

    wd = SimpleNamespace(path="/tmp/wd", last_session_id=None)
    metadata = SimpleNamespace(work_dirs=[wd])
    monkeypatch.setattr(sessions_api, "load_metadata", lambda: metadata)
    monkeypatch.setattr(sessions_api, "save_metadata", lambda m: None)
    monkeypatch.setattr(sessions_api, "invalidate_sessions_cache", lambda: None)

    session = SimpleNamespace(
        kimo_cli_session=SimpleNamespace(
            work_dir_meta=wd,
            dir=session_dir,
            context_file=legacy_context,
        ),
    )
    monkeypatch.setattr(sessions_api, "get_editable_session", lambda *a, **k: session)

    runner = SimpleNamespace(get_session=lambda sid: None, forget_session=AsyncMock())
    asyncio.run(sessions_api.delete_session(session_id, SimpleNamespace(), runner))

    # The leftover root-level context file is gone: the session cannot
    # reappear in the next index scan.
    assert not legacy_context.exists()


# ---------------------------------------------------------------------------
# 10. mcp mutation lock wait + critical section run off the event loop
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_mcp_mutation_lock_runs_off_event_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    entered_in: list[int] = []
    mutator_in: list[int] = []

    @contextlib.contextmanager
    def fake_lock():
        entered_in.append(threading.get_ident())
        yield

    monkeypatch.setattr(mcp_api, "mcp_mutation_lock", fake_lock)

    def mutator() -> dict[str, object]:
        mutator_in.append(threading.get_ident())
        return {"ok": True}

    loop_thread = threading.get_ident()
    result = await mcp_api._run_mutation(mutator)

    assert result == {"ok": True}
    # Neither the cross-process lock acquisition nor the critical section
    # ran on the event loop thread.
    assert entered_in and entered_in[0] != loop_thread
    assert mutator_in and mutator_in[0] == entered_in[0]


@pytest.mark.asyncio
async def test_mcp_create_mutation_goes_through_thread(monkeypatch: pytest.MonkeyPatch) -> None:
    saved: list[dict] = []
    lock_threads: list[int] = []

    @contextlib.contextmanager
    def fake_lock():
        lock_threads.append(threading.get_ident())
        yield

    monkeypatch.setattr(mcp_api, "mcp_mutation_lock", fake_lock)
    monkeypatch.setattr(mcp_api, "load_mcp_document", lambda: {"mcpServers": {}})
    monkeypatch.setattr(mcp_api, "save_mcp_document", lambda doc: saved.append(dict(doc)))
    monkeypatch.setattr(mcp_api, "validate_mcp_document", lambda doc: None)

    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(restrict_sensitive_apis=False))
    )
    runner = SimpleNamespace(
        restart_running_workers=AsyncMock(
            return_value=SimpleNamespace(restarted_session_ids=[], skipped_busy_session_ids=[])
        )
    )
    body = mcp_api.CreateMCPServerRequest(name="srv", config={"url": "http://localhost:9/mcp"})

    loop_thread = threading.get_ident()
    response = await mcp_api.create_mcp_server(body, request, runner)

    assert saved and "srv" in saved[0]["mcpServers"]
    assert lock_threads and lock_threads[0] != loop_thread
    assert any(s.name == "srv" for s in response.servers.servers)
