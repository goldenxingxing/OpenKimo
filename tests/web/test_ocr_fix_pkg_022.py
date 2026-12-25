"""Regression tests for OCR fix pkg_022: web/api/sessions.py."""

from __future__ import annotations

import asyncio
import inspect
import time
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

from kaos.path import KaosPath

from kimo_cli.metadata import Metadata, WorkDirMeta
from kimo_cli.session_state import load_session_state, save_session_state
from kimo_cli.web.api import sessions as sv
from kimo_cli.web.models import UpdateSessionRequest

# ---- C0177: the last_session_id check happens inside the metadata lock ----


def test_clear_last_session_id_only_clears_its_own_session(monkeypatch) -> None:
    meta = Metadata(work_dirs=[WorkDirMeta(path="/work", last_session_id="newer-session")])
    saved: list[Metadata] = []
    monkeypatch.setattr(sv, "load_metadata", lambda: meta)
    monkeypatch.setattr(sv, "save_metadata", lambda m: saved.append(m))

    token = sv._clear_last_session_guard.set("deleted-session")
    try:
        sv._clear_last_session_id("/work")
    finally:
        sv._clear_last_session_guard.reset(token)
    assert meta.work_dirs[0].last_session_id == "newer-session"

    token = sv._clear_last_session_guard.set("newer-session")
    try:
        sv._clear_last_session_id("/work")
    finally:
        sv._clear_last_session_guard.reset(token)
    assert meta.work_dirs[0].last_session_id is None


# ---- C0178: a garbage auth offer does not hide a later valid one ----


def test_garbage_auth_offer_does_not_hide_valid_token() -> None:
    ws = SimpleNamespace(headers={"sec-websocket-protocol": "kimo-auth.!!!!, kimo-auth.dG9rZW4="})
    assert sv._websocket_auth_token(ws) == "token"


def test_empty_auth_offer_is_skipped() -> None:
    ws = SimpleNamespace(headers={"sec-websocket-protocol": "kimo-auth., kimo-auth.dG9rZW4="})
    assert sv._websocket_auth_token(ws) == "token"


# ---- C1236: the container response stream limit is configured ----


def test_container_response_line_limit_is_raised() -> None:
    assert sv.CONTAINER_RESPONSE_LINE_LIMIT >= 16 * 1024 * 1024
    assert "limit=CONTAINER_RESPONSE_LINE_LIMIT" in inspect.getsource(sv)


# ---- C1237: concurrent PATCHes must not lose each other's updates ----


async def test_concurrent_patches_keep_both_updates(tmp_path: Path, monkeypatch) -> None:
    from kimo_cli import session_state as state_mod

    session_dir = tmp_path / "session"
    session_dir.mkdir()
    work_dir = KaosPath.unsafe_from_local_path(tmp_path)

    real_load = state_mod.load_session_state

    def slow_load(path: Path):
        # Widen the window between load and save so the two PATCHes interleave
        # if the read-modify-write is not serialized.
        time.sleep(0.05)
        return real_load(path)

    monkeypatch.setattr(state_mod, "load_session_state", slow_load)

    kimo_session = SimpleNamespace(
        id=str(uuid4()),
        dir=session_dir,
        work_dir=work_dir,
        work_dir_meta=SimpleNamespace(path=str(tmp_path), last_session_id=None),
        context_file=session_dir / "context.jsonl",
    )
    fake_session = SimpleNamespace(kimo_cli_session=kimo_session, title="t")
    runner = SimpleNamespace(get_session=lambda sid: None)

    monkeypatch.setattr(sv, "get_editable_session", lambda *a, **kw: fake_session)
    monkeypatch.setattr(sv, "load_session_by_id", lambda sid: fake_session)
    monkeypatch.setattr(sv, "invalidate_sessions_cache", lambda: None)

    session_id = uuid4()
    await asyncio.gather(
        sv.update_session(
            session_id,
            UpdateSessionRequest(title="Renamed"),
            None,  # type: ignore[arg-type]
            runner,  # type: ignore[arg-type]
        ),
        sv.update_session(
            session_id,
            UpdateSessionRequest(archived=True),
            None,  # type: ignore[arg-type]
            runner,  # type: ignore[arg-type]
        ),
    )

    final = load_session_state(session_dir)
    assert final.custom_title == "Renamed"
    assert final.archived is True


def test_sequential_state_writes_are_visible(tmp_path: Path) -> None:
    session_dir = tmp_path / "s"
    session_dir.mkdir()
    state = load_session_state(session_dir)
    state.custom_title = "A"
    save_session_state(state, session_dir)
    assert load_session_state(session_dir).custom_title == "A"
