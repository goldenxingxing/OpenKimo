"""Regression tests for the sixth batch of reviewed backend findings.

Covers: auto-archive surviving a single unwritable session without 500ing the
session list, the title derivation being reused within an index-cache
generation instead of re-reading wire.jsonl per search, delete_session moving
its metadata read-modify-write off the event loop, the discovered-agents
endpoint enforcing the caller's allowed work-dir roots, LLM_PROVIDERS skipping
non-mapping elements and unknown provider types instead of 500ing, and the
config reload degrading a non-UTF-8 env file to a None snapshot while still
restarting workers.

Second round: the admin-evolution audit read and generation flock/audit
writes running off the event loop, the open-in ancestor search surviving a
failing candidate resolve, the container launch build running in the
threadpool, the branding endpoints staying threadpool-bound, the memory
archive in-flight guard surviving a stale done callback, and the IM runner's
question task not masking the turn result.
"""

from __future__ import annotations

import os
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
from fastapi import HTTPException

# --------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------- #


def _index_entry(tmp_path: Path, name: str, *, age_days: int = 30) -> Any:
    from kimo_cli.session_state import SessionState
    from kimo_cli.web.store import sessions as store

    session_dir = tmp_path / name
    session_dir.mkdir()
    context_file = session_dir / "context.jsonl"
    context_file.write_text("", encoding="utf-8")
    # The file mtime must agree with the scanned last_updated: run_auto_archive
    # re-reads activity from disk and would otherwise see a brand-new session.
    stale = time.time() - age_days * 86400
    os.utime(context_file, (stale, stale))
    return store.SessionIndexEntry(
        session_id=uuid4(),
        session_dir=session_dir,
        context_file=context_file,
        work_dir=str(tmp_path),
        work_dir_meta=SimpleNamespace(),  # type: ignore[arg-type]
        last_updated=datetime.now(tz=UTC) - timedelta(days=age_days),
        title="Untitled",
        state=SessionState(),
    )


# --------------------------------------------------------------------- #
# 1: a single failing session must not abort the auto-archive pass
# --------------------------------------------------------------------- #


def test_auto_archive_records_failure_and_completes_the_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kimo_cli.session_state import SessionState
    from kimo_cli.web.store import sessions as store

    bad = _index_entry(tmp_path, "bad")
    good = _index_entry(tmp_path, "good")
    monkeypatch.setattr(store, "_build_sessions_index", lambda: [bad, good])
    monkeypatch.setattr(store, "load_session_state", lambda d: SessionState())

    saved: list[Path] = []

    def fake_save(state: SessionState, session_dir: Path) -> None:
        if session_dir == bad.session_dir:
            raise OSError("read-only filesystem")
        saved.append(session_dir)

    monkeypatch.setattr(store, "save_session_state", fake_save)
    monkeypatch.setattr(store, "_last_auto_archive_time", 0.0)

    # No raise: the failing session is recorded, the good one is archived.
    assert store.run_auto_archive() == 1
    assert saved == [good.session_dir]

    # The throttle timestamp advanced despite the failure: an immediate
    # second call is a no-op instead of another full scan (which used to
    # 500 every session-list GET).
    def fail_scan() -> list[Any]:
        pytest.fail("throttled run must not rescan")

    monkeypatch.setattr(store, "_build_sessions_index", fail_scan)
    assert store.run_auto_archive() == 0


def test_auto_archive_load_failure_also_only_skips_that_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kimo_cli.session_state import SessionState
    from kimo_cli.web.store import sessions as store

    bad = _index_entry(tmp_path, "bad")
    good = _index_entry(tmp_path, "good")
    monkeypatch.setattr(store, "_build_sessions_index", lambda: [bad, good])

    def fake_load(session_dir: Path) -> SessionState:
        if session_dir == bad.session_dir:
            raise OSError("permission denied")
        return SessionState()

    saved: list[Path] = []
    monkeypatch.setattr(store, "load_session_state", fake_load)
    monkeypatch.setattr(store, "save_session_state", lambda s, d: saved.append(d))
    monkeypatch.setattr(store, "_last_auto_archive_time", 0.0)

    assert store.run_auto_archive() == 1
    assert saved == [good.session_dir]


# --------------------------------------------------------------------- #
# 9: a title derived within the cache generation is not re-derived
# --------------------------------------------------------------------- #


def test_ensure_title_does_not_rederive_within_cache_generation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kimo_cli.web.store import sessions as store

    entry = _index_entry(tmp_path, "s")
    calls = 0

    def fake_derive(session_dir: Path) -> str:
        nonlocal calls
        calls += 1
        return "Derived title"

    monkeypatch.setattr(store, "_derive_title_from_wire", fake_derive)

    store._ensure_title(entry, refresh=True)  # noqa: SLF001
    store._ensure_title(entry, refresh=True)  # noqa: SLF001
    store._ensure_title(entry, refresh=False)  # noqa: SLF001

    assert calls == 1
    assert entry.title == "Derived title"


def test_ensure_title_caches_a_derived_untitled_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A wire file with no user input derives "Untitled"; searching again must
    not re-open that wire file on every pass either."""
    from kimo_cli.web.store import sessions as store

    entry = _index_entry(tmp_path, "s")
    calls = 0

    def fake_derive(session_dir: Path) -> str:
        nonlocal calls
        calls += 1
        return "Untitled"

    monkeypatch.setattr(store, "_derive_title_from_wire", fake_derive)

    store._ensure_title(entry, refresh=True)  # noqa: SLF001
    store._ensure_title(entry, refresh=True)  # noqa: SLF001

    assert calls == 1


# --------------------------------------------------------------------- #
# 4: delete_session's metadata RMW runs off the event loop, lock included
# --------------------------------------------------------------------- #


def test_clear_last_session_id_updates_metadata(monkeypatch: pytest.MonkeyPatch) -> None:
    from kimo_cli.web.api import sessions as api_sessions

    wd = SimpleNamespace(path="/wd", last_session_id="some-session")
    metadata = SimpleNamespace(work_dirs=[wd])
    saved: list[Any] = []
    monkeypatch.setattr(api_sessions, "load_metadata", lambda: metadata)
    monkeypatch.setattr(api_sessions, "save_metadata", lambda m: saved.append(m))

    api_sessions._clear_last_session_id("/wd")  # noqa: SLF001

    assert wd.last_session_id is None
    assert saved == [metadata]


@pytest.mark.asyncio
async def test_delete_session_clears_last_session_id_off_the_event_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kimo_cli.web.api import sessions as api_sessions

    session_id = uuid4()
    session = SimpleNamespace(
        kimo_cli_session=SimpleNamespace(
            work_dir_meta=SimpleNamespace(path="/wd", last_session_id=str(session_id)),
            dir=tmp_path / "sess",
            context_file=tmp_path / "sess" / "context.jsonl",
        )
    )
    monkeypatch.setattr(api_sessions, "get_editable_session", lambda *a, **k: session)
    monkeypatch.setattr(api_sessions, "invalidate_sessions_cache", lambda: None)

    loop_thread = threading.get_ident()
    seen: dict[str, Any] = {}

    def fake_clear(work_dir_path: str) -> None:
        seen["thread"] = threading.get_ident()
        seen["path"] = work_dir_path

    monkeypatch.setattr(api_sessions, "_clear_last_session_id", fake_clear)

    class _Runner:
        def get_session(self, sid: object) -> None:
            return None

        async def forget_session(self, sid: object) -> None:
            return None

    await api_sessions.delete_session(
        session_id,
        SimpleNamespace(),  # type: ignore[arg-type]
        runner=_Runner(),  # type: ignore[arg-type]
    )

    assert seen["path"] == "/wd"
    assert seen["thread"] != loop_thread


# --------------------------------------------------------------------- #
# 5: discovered-agents work_dir is authorized against the caller's roots
# --------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_discovered_agents_enforces_allowed_roots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import kimo_cli.web.user_auth as user_auth
    from kimo_cli.web.api import sessions as api_sessions

    root = tmp_path / "allowed"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    monkeypatch.setenv("KIMO_WEB_ALLOWED_WORK_DIRS", str(root))
    monkeypatch.delenv("KIMO_DEFAULT_WORK_DIR", raising=False)
    monkeypatch.setattr(api_sessions, "_discover_agents_sync", lambda wd: None or [])

    # A plain authenticated user may only scan inside their allowed roots.
    monkeypatch.setattr(
        user_auth, "user_from_connection", lambda conn: {"id": "u1", "role": "user"}
    )
    with pytest.raises(HTTPException) as exc_info:
        await api_sessions.get_discovered_agents(
            SimpleNamespace(),  # type: ignore[arg-type]
            work_dir=str(outside),
        )
    assert exc_info.value.status_code == 403

    assert (
        await api_sessions.get_discovered_agents(
            SimpleNamespace(),  # type: ignore[arg-type]
            work_dir=str(root),
        )
        == []
    )
    # A descendant of an allowed root is fine too.
    assert (
        await api_sessions.get_discovered_agents(
            SimpleNamespace(),  # type: ignore[arg-type]
            work_dir=str(root / "sub"),
        )
        == []
    )


@pytest.mark.asyncio
async def test_discovered_agents_keeps_single_user_and_anonymous_compatible(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import kimo_cli.web.user_auth as user_auth
    from kimo_cli.web.api import sessions as api_sessions

    outside = tmp_path / "anywhere"
    outside.mkdir()
    monkeypatch.setenv("KIMO_WEB_ALLOWED_WORK_DIRS", str(tmp_path / "allowed"))
    monkeypatch.delenv("KIMO_DEFAULT_WORK_DIR", raising=False)
    monkeypatch.setattr(api_sessions, "_discover_agents_sync", lambda wd: None or [])

    # Anonymous / static-token deployments: unchanged.
    monkeypatch.setattr(user_auth, "user_from_connection", lambda conn: None)
    assert (
        await api_sessions.get_discovered_agents(
            SimpleNamespace(),  # type: ignore[arg-type]
            work_dir=str(outside),
        )
        == []
    )

    # local_owner (desktop single-user): unchanged.
    monkeypatch.setattr(
        user_auth, "user_from_connection", lambda conn: {"id": "u1", "auth_mode": "local"}
    )
    assert (
        await api_sessions.get_discovered_agents(
            SimpleNamespace(),  # type: ignore[arg-type]
            work_dir=str(outside),
        )
        == []
    )


# --------------------------------------------------------------------- #
# 6 & 7: LLM_PROVIDERS bad entries degrade to skip + warning, never a 500
# --------------------------------------------------------------------- #


def _patch_config_load(monkeypatch: pytest.MonkeyPatch, env_list: list[Any]) -> SimpleNamespace:
    from kimo_cli.web.api import config as config_module

    cfg = SimpleNamespace(
        providers={},
        models={},
        default_model="",
        default_thinking=False,
        loop_control=SimpleNamespace(compaction_trigger_ratio=0.7),
    )
    monkeypatch.setattr(config_module, "parse_llm_providers_env", lambda: env_list)
    monkeypatch.setattr(config_module, "load_config", lambda: cfg)
    monkeypatch.setattr(config_module, "save_config", lambda c: None)
    monkeypatch.delenv("LLM_DEFAULT_PROVIDER", raising=False)
    return cfg


def test_llm_providers_skips_non_mapping_entries(monkeypatch: pytest.MonkeyPatch) -> None:
    from kimo_cli.web.api import config as config_module

    _patch_config_load(
        monkeypatch,
        [
            "just-a-string",
            42,
            {"name": "ds", "type": "openai_legacy", "model": "ds", "api_key": "k"},
        ],
    )

    gc = config_module._build_global_config()  # noqa: SLF001

    assert {m.name for m in gc.models} == {"ds"}


def test_llm_providers_skips_unknown_provider_type(monkeypatch: pytest.MonkeyPatch) -> None:
    from kimo_cli.web.api import config as config_module

    cfg = _patch_config_load(
        monkeypatch,
        [
            {"name": "bad", "type": "not_a_provider", "model": "bad", "api_key": "k"},
            {"name": "ok", "type": "openai_legacy", "model": "ok", "api_key": "k"},
        ],
    )

    gc = config_module._build_global_config()  # noqa: SLF001

    assert {m.name for m in gc.models} == {"ok"}
    assert "bad" not in cfg.providers
    assert gc.default_model == "ok"


# --------------------------------------------------------------------- #
# 8: a non-UTF-8 env file degrades to a None snapshot, restart still runs
# --------------------------------------------------------------------- #


def test_read_env_values_returns_none_for_non_utf8_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kimo_cli.web import config_reload

    env_file = tmp_path / ".env"
    env_file.write_bytes(b"LLM_PROVIDERS=\xff\xfe\x00broken")
    monkeypatch.setenv(config_reload.ENV_FILE_VAR, str(env_file))

    assert config_reload._read_env_values() is None  # noqa: SLF001


@pytest.mark.asyncio
async def test_bad_env_file_still_restarts_workers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kimo_cli.web import config_reload

    env_file = tmp_path / ".env"
    env_file.write_bytes(b"\xff\xfe\x00 not utf-8 at all")
    monkeypatch.setenv(config_reload.ENV_FILE_VAR, str(env_file))

    restarted: list[str] = []

    class _Runner:
        async def restart_running_workers(self, *, reason: str, force: bool) -> Any:
            restarted.append(reason)
            return SimpleNamespace(restarted_session_ids=["s1"], skipped_busy_session_ids=[])

    app = SimpleNamespace(state=SimpleNamespace())
    await config_reload.apply_reload(app, _Runner())

    assert restarted == ["config_reload"]


# --------------------------------------------------------------------- #
# 10: admin-evolution /actions reads the audit log off the event loop
# --------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_actions_reads_audit_log_off_the_event_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from kimo_cli.evolution import library
    from kimo_cli.web.api import admin_evolution

    loop_thread = threading.get_ident()
    seen: dict[str, Any] = {}

    def fake_read_actions(limit: int = 50) -> list[dict[str, Any]]:
        seen["thread"] = threading.get_ident()
        seen["limit"] = limit
        return [{"action": "switch"}]

    monkeypatch.setattr(library, "read_actions", fake_read_actions)

    result = await admin_evolution.get_actions(limit=5, admin={})

    assert result == [{"action": "switch"}]
    assert seen["limit"] == 5
    assert seen["thread"] != loop_thread


# --------------------------------------------------------------------- #
# 11 & 12: rollback/advance flock + audit append off the event loop
# --------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_rollback_runs_flock_and_audit_off_the_event_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from kimo_cli.evolution import library
    from kimo_cli.web.api import admin_evolution

    async def _open_gate() -> None:
        return None

    monkeypatch.setattr(admin_evolution, "_gate_config", _open_gate)
    loop_thread = threading.get_ident()
    threads: dict[str, int] = {}

    def fake_rollback() -> int:
        threads["flock"] = threading.get_ident()
        return 3

    def fake_log(action: str, actor: str, detail: object = None) -> None:
        threads["audit"] = threading.get_ident()

    monkeypatch.setattr(library, "rollback_generation", fake_rollback)
    monkeypatch.setattr(library, "log_action", fake_log)

    result = await admin_evolution.rollback(admin={"username": "root"})

    assert result["generation_current"] == 3
    assert threads["flock"] != loop_thread
    assert threads["audit"] != loop_thread

    # The ValueError -> 400 mapping survives the offload.
    def fail_rollback() -> int:
        raise ValueError("Already at the first generation")

    monkeypatch.setattr(library, "rollback_generation", fail_rollback)
    with pytest.raises(HTTPException) as exc_info:
        await admin_evolution.rollback(admin={"username": "root"})
    assert exc_info.value.status_code == 400


@pytest.mark.asyncio
async def test_advance_runs_flock_and_audit_off_the_event_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from kimo_cli.evolution import library
    from kimo_cli.web.api import admin_evolution

    async def _open_gate() -> None:
        return None

    monkeypatch.setattr(admin_evolution, "_gate_config", _open_gate)
    loop_thread = threading.get_ident()
    threads: dict[str, int] = {}

    def fake_advance() -> int:
        threads["flock"] = threading.get_ident()
        return 5

    def fake_log(action: str, actor: str, detail: object = None) -> None:
        threads["audit"] = threading.get_ident()

    monkeypatch.setattr(library, "advance_generation", fake_advance)
    monkeypatch.setattr(library, "log_action", fake_log)

    result = await admin_evolution.advance(admin={"username": "root"})

    assert result["generation_current"] == 5
    assert threads["flock"] != loop_thread
    assert threads["audit"] != loop_thread

    def fail_advance() -> int:
        raise ValueError("Already at the newest generation")

    monkeypatch.setattr(library, "advance_generation", fail_advance)
    with pytest.raises(HTTPException) as exc_info:
        await admin_evolution.advance(admin={"username": "root"})
    assert exc_info.value.status_code == 400


# --------------------------------------------------------------------- #
# 13: toggle (set-enabled) state write + audit append off the event loop
# --------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_toggle_adopted_writes_and_audit_run_off_the_event_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kimo_cli.evolution import library
    from kimo_cli.web.api import admin_evolution

    async def _open_gate() -> None:
        return None

    monkeypatch.setattr(admin_evolution, "_gate_config", _open_gate)
    monkeypatch.setattr(library, "adopted_dir", lambda: tmp_path)
    (tmp_path / "abc123").mkdir()

    loop_thread = threading.get_ident()
    threads: dict[str, int] = {}

    def fake_set_enabled(adopted_id: str, enabled: bool) -> None:
        threads["write"] = threading.get_ident()

    def fake_log(action: str, actor: str, detail: object = None) -> None:
        threads["audit"] = threading.get_ident()

    monkeypatch.setattr(library, "set_adopted_enabled", fake_set_enabled)
    monkeypatch.setattr(library, "log_action", fake_log)

    result = await admin_evolution.toggle_adopted(
        "abc123",
        admin_evolution.SwitchRequest(enabled=False),
        admin={"username": "root"},
    )

    assert result == {"adopted_id": "abc123", "enabled": False}
    assert threads["write"] != loop_thread
    assert threads["audit"] != loop_thread


# --------------------------------------------------------------------- #
# 14: open-in ancestor candidate resolve failure degrades, never a 500
# --------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_resolve_ancestor_candidate_resolve_error_degrades(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kimo_cli.web.api import open_in as open_in_api

    work_root = tmp_path / "proj"
    work_root.mkdir()
    monkeypatch.chdir(work_root)
    # Keep the basename fallbacks out of this test (mdfind/BFS are covered
    # elsewhere); the ancestor-candidate loop is what is under test.
    monkeypatch.setattr(open_in_api, "_find_by_basename", lambda root, name: None)
    monkeypatch.setattr(open_in_api, "_global_by_basename", lambda root, name: None)

    resolved_root = work_root.resolve()
    # The candidate joined onto the first ancestor of the work root.
    bad_candidate = resolved_root.parent / "output" / "report.docx"

    original_resolve = Path.resolve

    def flaky_resolve(self: Path, strict: bool = False) -> Path:
        if self == bad_candidate:
            raise RuntimeError("Symlink loop from a hostile ancestor")
        return original_resolve(self, strict)

    monkeypatch.setattr(Path, "resolve", flaky_resolve)

    response = await open_in_api.resolve_path(
        open_in_api.ResolvePathRequest(path="output/report.docx", work_dir=str(work_root))
    )

    # The failing candidate is skipped; remaining ancestors miss and the
    # search degrades to "not found" instead of raising.
    assert response.found is False
    assert response.resolved is None


# --------------------------------------------------------------------- #
# 15: container launch build (glob/read/mkdir probing) off the event loop
# --------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_container_build_launch_runs_off_the_event_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import AsyncMock

    from kimo_cli.web.runner import container as container_mod

    proc = container_mod.ContainerSessionProcess(uuid4())
    monkeypatch.setattr(proc, "_cleanup_container", AsyncMock())

    loop_thread = threading.get_ident()
    seen: dict[str, Any] = {}

    def fake_build() -> tuple[list[str], dict[str, str]]:
        seen["thread"] = threading.get_ident()
        raise RuntimeError("probe failed")

    monkeypatch.setattr(proc, "_build_docker_launch", fake_build)

    with pytest.raises(RuntimeError, match="probe failed"):
        await proc.start()

    assert seen["thread"] != loop_thread


# --------------------------------------------------------------------- #
# 16: branding sqlite stays in the threadpool (plain-def endpoints)
# --------------------------------------------------------------------- #


def test_branding_endpoints_run_sqlite_off_the_event_loop() -> None:
    """FastAPI runs plain-``def`` endpoints in the threadpool; an ``async def``
    endpoint doing blocking sqlite would run on the event loop — and the
    public one sits on the login-page hot path."""
    import inspect

    from kimo_cli.web.api import branding

    for endpoint in (
        branding.get_public_branding,
        branding.get_admin_branding,
        branding.update_branding,
        branding.reset_branding,
    ):
        assert not inspect.iscoroutinefunction(endpoint)


# --------------------------------------------------------------------- #
# 17: a stale archive done callback must not pop a newer task's guard
# --------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_stale_archive_done_callback_keeps_newer_guard() -> None:
    import asyncio as _asyncio

    from kimo_cli.web.api import memory as memory_api

    key = ("owner", "session")
    stale = _asyncio.create_task(_asyncio.sleep(0))
    newer = _asyncio.create_task(_asyncio.sleep(0))
    try:
        memory_api._inflight_archives[key] = newer  # noqa: SLF001

        # The stale task's callback fires after the newer task took the slot:
        # the newer guard must survive.
        memory_api._release_inflight_archive(key, stale)  # noqa: SLF001
        assert memory_api._inflight_archives[key] is newer  # noqa: SLF001

        # The task that actually owns the slot still releases it.
        memory_api._release_inflight_archive(key, newer)  # noqa: SLF001
        assert key not in memory_api._inflight_archives  # noqa: SLF001
    finally:
        memory_api._inflight_archives.pop(key, None)  # noqa: SLF001
        await _asyncio.gather(stale, newer)


# --------------------------------------------------------------------- #
# 18: a failed IM question task must not mask the turn's collected text
# --------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_im_question_task_failure_does_not_mask_turn_result(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A QuestionRequest is auto-answered inline and the reply text is kept.

    Regression: the old design ran a separate auto-answer task subscribed to
    ``runtime.root_wire_hub`` — a hub that only carries ApprovalRequest. A
    QuestionRequest travels on the wire stream, so the hub subscription never
    saw it and the turn hung until the channel timeout (observed on DingTalk:
    "thinking" then nothing). The fix answers the question inline on the wire
    stream instead, so no reply text is lost and nothing hangs.
    """
    from kosong.message import TextPart

    from kimo_cli.web.im import runner as im_runner
    from kimo_cli.wire.types import QuestionItem, QuestionOption, QuestionRequest

    class _StubKimo:
        @staticmethod
        async def create(session: object, **kwargs: object) -> _StubKimo:
            return _StubKimo()

        async def run(self, user_input: object, cancel_event: object) -> Any:
            yield QuestionRequest(
                id="q1",
                tool_call_id="t1",
                questions=[
                    QuestionItem(
                        question="继续吗？",
                        header="",
                        options=[QuestionOption(label="是", description="")],
                        multi_select=False,
                    )
                ],
            )
            yield TextPart(text="answer text")

        async def close(self) -> None:
            pass

    monkeypatch.setattr(im_runner, "KimoCLI", _StubKimo)

    session = SimpleNamespace(id="s1", dir=tmp_path, wire_file=SimpleNamespace(lease=None))
    result = await im_runner.ImTurnRunner()._run(session, [])  # type: ignore[arg-type]

    assert result == "answer text"
