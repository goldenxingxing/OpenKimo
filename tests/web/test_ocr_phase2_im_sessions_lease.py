"""Regression tests for the OCR phase-2 IM runner / session fixes.

C1277: IM turns honour the session's model/thinking/agent overrides, the
global MCP config, and the resumed flag (new session vs bound session).
C1278: every IM turn claims the session epoch lease, passes it to KimoCLI,
clears it afterwards, and reports a friendly error when another runner takes
the session over mid-turn.
C1254: deleting a channel stops its adapter and deletes the row under the same
channel lock, so a concurrent restart cannot spawn an adapter for a dead row.
C1287: auto-archive re-reads activity from disk instead of trusting the (possibly
stale) scanned last_updated.
"""

from __future__ import annotations

import asyncio
import json
import os
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest

from kimo_cli.web.im import manager as manager_mod
from kimo_cli.web.im import runner as im_runner
from kimo_cli.web.im.manager import ImBridgeManager


def _fake_session(tmp_path: Path) -> Any:
    return SimpleNamespace(id="s1", dir=tmp_path, wire_file=SimpleNamespace(lease=None))


class _Kimo:
    """Stub KimoCLI: records the create kwargs, yields an optional text reply."""

    calls: list[dict[str, Any]] = []
    created: list[Any] = []

    @staticmethod
    async def create(session: object, **kwargs: Any) -> _Kimo:
        _Kimo.calls.append(kwargs)
        _Kimo.created.append(session)
        return _Kimo()

    async def run(self, user_input: object, cancel_event: object) -> Any:
        if False:  # pragma: no cover - make this an async generator
            yield None

    async def close(self) -> None:
        pass


@pytest.fixture(autouse=True)
def _stub_kimo(monkeypatch: pytest.MonkeyPatch) -> None:
    _Kimo.calls = []
    _Kimo.created = []
    monkeypatch.setattr(im_runner, "KimoCLI", _Kimo)
    monkeypatch.setattr(im_runner, "_global_mcp_configs", lambda: [])


# --------------------------------------------------------------------- #
# C1277: overrides + resumed
# --------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_turn_passes_session_overrides_and_yolo_wire(tmp_path: Path) -> None:
    agent = tmp_path / "agent.yaml"
    agent.write_text("name: custom\n", encoding="utf-8")
    (tmp_path / "session_config.json").write_text(
        json.dumps({"thinking": True, "agent_spec_path": str(agent)}), encoding="utf-8"
    )

    await im_runner.ImTurnRunner()._run(_fake_session(tmp_path), [])  # noqa: SLF001

    assert len(_Kimo.calls) == 1
    kwargs = _Kimo.calls[0]
    assert kwargs["thinking"] is True
    assert kwargs["agent_file"] == agent
    assert kwargs["yolo"] is True
    assert kwargs["ui_mode"] == "wire"
    assert kwargs["resumed"] is False


@pytest.mark.asyncio
async def test_run_turn_resumes_bound_sessions_but_not_new_ones(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    session = _fake_session(tmp_path)
    created_flags = iter([True, False])

    async def fake_load(
        channel_id: int, external_id: str, display: str, label: str
    ) -> tuple[Any, bool]:
        return session, next(created_flags)

    monkeypatch.setattr(im_runner, "_load_or_create_session", fake_load)
    runner = im_runner.ImTurnRunner()

    for _ in range(2):
        await runner.run_turn(
            channel_id=1,
            channel_label="t",
            external_id="ext",
            display_name="ext",
            user_input=[],
            timeout_seconds=5,
        )

    assert [call["resumed"] for call in _Kimo.calls] == [False, True]


# --------------------------------------------------------------------- #
# C1278: session lease
# --------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_turn_claims_and_releases_the_session_lease(tmp_path: Path) -> None:
    session = _fake_session(tmp_path)
    runner = im_runner.ImTurnRunner()

    await runner._run(session, [])  # noqa: SLF001

    lease_file = tmp_path / "lease.json"
    assert json.loads(lease_file.read_text(encoding="utf-8"))["epoch"] == 1
    assert _Kimo.calls[0]["session_lease"].epoch == 1
    assert session.wire_file.lease is None, "the lease must not stay attached to the session"

    await runner._run(session, [])  # noqa: SLF001

    assert json.loads(lease_file.read_text(encoding="utf-8"))["epoch"] == 2
    assert _Kimo.calls[1]["session_lease"].epoch == 2


@pytest.mark.asyncio
async def test_losing_the_lease_mid_turn_is_reported_friendly(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from kimo_cli.session_lease import LeaseLostError, claim_session_lease

    closed: list[bool] = []

    class _LostKimo(_Kimo):
        @staticmethod
        async def create(session: object, **kwargs: Any) -> _LostKimo:
            return _LostKimo()

        async def run(self, user_input: object, cancel_event: object) -> Any:
            # Another runner (a restart, or a web worker) claims the session.
            claim_session_lease(tmp_path)
            raise LeaseLostError("another worker owns this session")
            yield None  # pragma: no cover

        async def close(self) -> None:
            closed.append(True)

    monkeypatch.setattr(im_runner, "KimoCLI", _LostKimo)
    session = _fake_session(tmp_path)

    with pytest.raises(im_runner.LeaseLostToAnotherRunnerError) as err:
        await im_runner.ImTurnRunner()._run(session, [])  # noqa: SLF001

    assert "另一个运行实例" in str(err.value)
    assert closed == [True], "the kimo instance is closed even when the lease was lost"
    assert session.wire_file.lease is None


# --------------------------------------------------------------------- #
# C1254: channel deletion is atomic under the channel lock
# --------------------------------------------------------------------- #


class _RecordingAdapter:
    instances: list[_RecordingAdapter] = []

    def __init__(self) -> None:
        self.started = False
        _RecordingAdapter.instances.append(self)

    async def start(self, ctx: Any) -> None:
        self.started = True
        ctx.on_status(None)
        await asyncio.Event().wait()

    async def stop(self) -> None:
        pass


def _channel_row(channel_id: int = 1) -> Any:
    return SimpleNamespace(
        id=channel_id,
        type="feishu",
        name="ch",
        app_id="cli_x",
        app_secret="sec",
        enabled=True,
        config={},
    )


@pytest.mark.asyncio
async def test_delete_channel_stops_adapter_and_deletes_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _RecordingAdapter.instances.clear()
    monkeypatch.setattr(
        ImBridgeManager, "_build_adapter", lambda self, channel: _RecordingAdapter()
    )
    deleted: list[int] = []
    monkeypatch.setattr(
        manager_mod.db, "delete_channel", lambda channel_id: deleted.append(channel_id)
    )
    manager = ImBridgeManager()
    manager._spawn(_channel_row(1))  # noqa: SLF001
    await asyncio.sleep(0)
    task = manager._runtimes[1].task

    await manager.delete_channel(1)

    assert task.done(), "the adapter task is stopped before the row is deleted"
    assert manager._runtimes == {}
    assert deleted == [1]


@pytest.mark.asyncio
async def test_delete_channel_holds_the_channel_lock_against_restart(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A restart landing during the delete must not spawn an adapter for a dead row."""
    _RecordingAdapter.instances.clear()
    monkeypatch.setattr(
        ImBridgeManager, "_build_adapter", lambda self, channel: _RecordingAdapter()
    )
    deleted = False
    delete_started = threading.Event()
    release_delete = threading.Event()
    channel = _channel_row(7)

    def slow_delete(channel_id: int) -> None:
        nonlocal deleted
        delete_started.set()
        release_delete.wait(timeout=5)
        deleted = True

    monkeypatch.setattr(manager_mod.db, "delete_channel", slow_delete)
    monkeypatch.setattr(
        manager_mod.db, "get_channel", lambda channel_id: None if deleted else channel
    )
    manager = ImBridgeManager()
    manager._spawn(channel)
    await asyncio.sleep(0)
    assert len(_RecordingAdapter.instances) == 1

    delete_task = asyncio.create_task(manager.delete_channel(7))
    while not delete_started.is_set():
        await asyncio.sleep(0.01)
    restart_task = asyncio.create_task(manager.restart_channel(7))
    # The restart must be waiting on the channel lock, not racing the delete.
    await asyncio.sleep(0.05)
    assert not restart_task.done(), "restart must wait for the delete to finish"
    release_delete.set()
    await asyncio.gather(delete_task, restart_task)

    assert len(_RecordingAdapter.instances) == 1, "no adapter spawned for the deleted channel"
    assert manager._runtimes == {}
    assert manager.status(7) == {"running": False, "last_error": None}


# --------------------------------------------------------------------- #
# C1287: auto-archive re-reads activity from disk
# --------------------------------------------------------------------- #


def _entry(tmp_path: Path, name: str, *, file_age_days: int, scanned_age_days: int) -> Any:
    from kimo_cli.session_state import SessionState
    from kimo_cli.web.store import sessions as store

    session_dir = tmp_path / name
    session_dir.mkdir()
    context_file = session_dir / "context.jsonl"
    context_file.write_text("", encoding="utf-8")
    mtime = time.time() - file_age_days * 86400
    os.utime(context_file, (mtime, mtime))
    return store.SessionIndexEntry(
        session_id=uuid4(),
        session_dir=session_dir,
        context_file=context_file,
        work_dir=str(tmp_path),
        work_dir_meta=SimpleNamespace(),  # type: ignore[arg-type]
        last_updated=datetime.now(tz=UTC) - timedelta(days=scanned_age_days),
        title="Untitled",
        state=SessionState(),
    )


def test_auto_archive_rechecks_activity_instead_of_trusting_the_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kimo_cli.session_state import SessionState
    from kimo_cli.web.store import sessions as store

    stale = _entry(tmp_path, "active", file_age_days=0, scanned_age_days=30)
    idle = _entry(tmp_path, "idle", file_age_days=30, scanned_age_days=30)
    monkeypatch.setattr(store, "_build_sessions_index", lambda: [stale, idle])
    monkeypatch.setattr(store, "load_session_state", lambda d: SessionState())
    saved: list[Path] = []
    monkeypatch.setattr(store, "save_session_state", lambda s, d: saved.append(d))
    monkeypatch.setattr(store, "_last_auto_archive_time", 0.0)

    assert store.run_auto_archive() == 1
    assert saved == [idle.session_dir], "the session used just now must not be archived"
