"""Regression tests for session deletion and fork error handling."""

from __future__ import annotations

import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import HTTPException
from kaos.path import KaosPath

from kimo_cli.web.api import sessions as sessions_api

pytestmark = pytest.mark.asyncio


def _runner() -> SimpleNamespace:
    return SimpleNamespace(
        get_session=lambda session_id: None,
        forget_session=AsyncMock(),
    )


async def test_delete_session_rmtree_runs_off_the_event_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id = uuid4()
    session_dir = tmp_path / "session"
    session_dir.mkdir()
    (session_dir / "context.jsonl").write_text("data", encoding="utf-8")
    session = SimpleNamespace(
        kimo_cli_session=SimpleNamespace(
            dir=session_dir,
            context_file=session_dir / "context.jsonl",
            work_dir_meta=SimpleNamespace(last_session_id="another-session", path="work"),
        )
    )
    runner = _runner()
    monkeypatch.setattr(sessions_api, "load_session_by_id", lambda requested_id: session)

    removing_threads: list[threading.Thread] = []
    real_rmtree = sessions_api.shutil.rmtree

    def record_rmtree(path: Path) -> None:
        removing_threads.append(threading.current_thread())
        real_rmtree(path)

    monkeypatch.setattr(sessions_api.shutil, "rmtree", record_rmtree)

    await sessions_api.delete_session(session_id, SimpleNamespace(), runner)  # type: ignore[arg-type]

    assert removing_threads and removing_threads[0] is not threading.main_thread()
    assert not session_dir.exists()
    runner.forget_session.assert_awaited_once_with(session_id)


async def test_fork_missing_work_dir_meta_returns_http_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    work_dir = KaosPath.unsafe_from_local_path(tmp_path)
    source = SimpleNamespace(
        title="Source",
        kimo_cli_session=SimpleNamespace(dir=tmp_path / "source", work_dir=work_dir),
    )
    monkeypatch.setattr(sessions_api, "load_session_by_id", lambda requested_id: source)
    monkeypatch.setattr("kimo_cli.session_fork.fork_session", AsyncMock(return_value=str(uuid4())))
    metadata = SimpleNamespace(get_work_dir_meta=lambda path: None)
    monkeypatch.setattr("kimo_cli.metadata.load_metadata", lambda: metadata)

    with pytest.raises(HTTPException) as raised:
        await sessions_api.fork_session_endpoint(
            uuid4(),
            sessions_api.ForkSessionRequest(turn_index=0),
            SimpleNamespace(),  # type: ignore[arg-type]
            _runner(),  # type: ignore[arg-type]
        )

    assert raised.value.status_code == 500
    assert raised.value.detail == "Work directory metadata not found for the forked session"
