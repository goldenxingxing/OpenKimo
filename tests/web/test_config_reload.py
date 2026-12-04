"""Applying a settings change to a live server instead of restarting it.

Two things make "restart nothing, interrupt nobody" actually work, and both are
easy to get subtly wrong: the server has to refresh its *own* environment (it
was frozen at spawn, and a stale copy resurrects providers the user deleted),
and a session that was busy when the change landed has to pick it up later
rather than never.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from kimo_cli.web.config_reload import (
    ENV_FILE_VAR,
    RELOADABLE_KEYS,
    _refresh_app_state,
    _signal_stamp,
    parse_env_file,
    refresh_environment,
)
from kimo_cli.web.runner import process as process_module
from kimo_cli.web.runner.process import KimoCLIRunner, SessionProcess


@pytest.fixture(autouse=True)
def _no_ambient_llm_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """The developer's own shell must not decide what these tests observe."""
    for key in RELOADABLE_KEYS:
        monkeypatch.delenv(key, raising=False)


def _write_env(tmp_path, body: str, monkeypatch) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(body, encoding="utf-8")
    monkeypatch.setenv(ENV_FILE_VAR, str(env_file))


def _live(proc: SessionProcess) -> SessionProcess:
    """Give the session a worker that is running, without spawning one."""
    proc._process = SimpleNamespace(returncode=None)  # type: ignore[assignment]  # noqa: SLF001
    return proc


def test_parses_the_lines_the_desktop_app_writes() -> None:
    parsed = parse_env_file(
        '# a comment\nLLM_PROVIDERS=[{"name":"openai"}]\nOPENAI_BASE_URL="https://x/v1"\n\nBROKEN\n'
    )

    assert parsed == {
        "LLM_PROVIDERS": '[{"name":"openai"}]',
        "OPENAI_BASE_URL": "https://x/v1",
    }


def test_a_changed_provider_reaches_this_process(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("LLM_PROVIDERS", '[{"name":"openai","api_key":"old"}]')
    _write_env(tmp_path, 'LLM_PROVIDERS=[{"name":"openai","api_key":"new"}]\n', monkeypatch)

    changed = refresh_environment()

    assert changed == {"LLM_PROVIDERS"}
    assert os.environ["LLM_PROVIDERS"] == '[{"name":"openai","api_key":"new"}]'


def test_a_deleted_provider_is_removed_not_merely_left_behind(tmp_path, monkeypatch) -> None:
    """The whole reason the env is refreshed at all.

    `_build_global_config` merges env providers back into `config.toml` on every
    request, so a key left in place would write the deleted provider back to
    disk and hand it to every worker spawned afterwards. Deleting the last
    provider drops the line from `.env` entirely (`write_env` removes a key set
    to ""), so absence -- not an empty value -- is what has to be honoured.
    """
    monkeypatch.setenv("LLM_PROVIDERS", '[{"name":"openai"},{"name":"gone"}]')
    _write_env(tmp_path, "OPENAI_BASE_URL=https://x/v1\n", monkeypatch)

    changed = refresh_environment()

    assert "LLM_PROVIDERS" in changed
    assert "LLM_PROVIDERS" not in os.environ


def test_a_settings_file_cannot_rewrite_arbitrary_variables(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("PATH_SENTINEL", "untouched")
    _write_env(tmp_path, "PATH_SENTINEL=hijacked\nKIMO_WEB_PORT=9999\n", monkeypatch)
    monkeypatch.setenv("KIMO_WEB_PORT", "5494")

    changed = refresh_environment()

    assert changed == set()
    assert os.environ["PATH_SENTINEL"] == "untouched"
    # The port is bound; claiming to reload it would be a lie.
    assert os.environ["KIMO_WEB_PORT"] == "5494"


def test_no_env_file_means_nothing_to_refresh(monkeypatch) -> None:
    monkeypatch.delenv(ENV_FILE_VAR, raising=False)

    assert refresh_environment() == set()


@pytest.mark.asyncio
async def test_a_busy_session_is_deferred_not_dropped() -> None:
    """A prompt in flight must not be interrupted, and must not be forgotten."""
    runner = KimoCLIRunner()
    session_id = uuid4()
    proc = _live(SessionProcess(session_id))
    proc._in_flight_prompt_ids.add("prompt-1")  # noqa: SLF001 - simulating a live prompt
    restarted: list[str | None] = []

    async def _record(*, reason: str | None = None) -> None:
        restarted.append(reason)

    proc.restart_worker = _record  # type: ignore[method-assign]
    runner._sessions[session_id] = proc  # noqa: SLF001 - no worker to spawn in a test

    summary = await runner.restart_running_workers(reason="config_reload", force=False)

    assert summary.restarted_session_ids == []
    assert summary.skipped_busy_session_ids == [session_id]
    assert restarted == []
    assert proc._deferred_restart_reason == "config_reload"  # noqa: SLF001


@pytest.mark.asyncio
async def test_the_deferred_restart_lands_when_the_prompt_finishes() -> None:
    session_id = uuid4()
    proc = _live(SessionProcess(session_id))
    proc._in_flight_prompt_ids.add("prompt-1")  # noqa: SLF001
    restarted: list[str | None] = []

    async def _record(*, reason: str | None = None, expected_generation: int | None = None) -> None:
        restarted.append(reason)

    proc.restart_worker = _record  # type: ignore[method-assign]
    proc.defer_restart("config_reload")

    # Still busy: nothing happens yet.
    proc._settle_deferred_restart()  # noqa: SLF001
    await asyncio.sleep(0)
    assert restarted == []

    # The prompt finishes.
    proc._in_flight_prompt_ids.clear()  # noqa: SLF001
    proc._settle_deferred_restart()  # noqa: SLF001
    assert proc._deferred_restart_task is not None  # noqa: SLF001
    await proc._deferred_restart_task  # noqa: SLF001

    assert restarted == ["config_reload"]


@pytest.mark.asyncio
async def test_touching_the_signal_applies_the_change(tmp_path, monkeypatch) -> None:
    """The whole loop: the desktop app touches a file, sessions pick the change up.

    Every other test here covers one half. This is the part that silently does
    nothing if the poll loop is wrong -- and silently doing nothing is exactly
    the failure the reload exists to replace.
    """
    from types import SimpleNamespace

    from kimo_cli.web import config_reload

    monkeypatch.setenv(config_reload.APP_DATA_DIR_VAR, str(tmp_path))
    monkeypatch.setattr(config_reload, "POLL_INTERVAL_S", 0.01)
    _write_env(tmp_path, 'LLM_PROVIDERS=[{"name":"added"}]\n', monkeypatch)

    applied = asyncio.Event()

    class _Runner:
        async def restart_running_workers(self, *, reason: str, force: bool):
            assert force is False, "a reload must never interrupt a busy session"
            applied.set()
            return SimpleNamespace(restarted_session_ids=[], skipped_busy_session_ids=[])

    app = SimpleNamespace(state=SimpleNamespace())
    watcher = asyncio.create_task(config_reload.watch_for_reload(app, _Runner()))
    try:
        await asyncio.sleep(0.05)
        assert not applied.is_set(), "nothing was requested yet"

        (tmp_path / config_reload.RELOAD_SIGNAL_NAME).write_text("1", encoding="utf-8")
        await asyncio.wait_for(applied.wait(), timeout=2.0)
    finally:
        watcher.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await watcher

    assert os.environ["LLM_PROVIDERS"] == '[{"name":"added"}]'


def _settings_file(tmp_path, monkeypatch, body: str):
    env_file = tmp_path / ".env"
    env_file.write_text(body, encoding="utf-8")
    monkeypatch.setenv(ENV_FILE_VAR, str(env_file))


def test_lan_only_survives_a_reload_however_it_is_spelled(tmp_path, monkeypatch) -> None:
    """create_app accepts 1/true/yes/on; the reload used to accept only "true".

    run_web_server writes the literal "1", so a LAN-restricted deployment
    started restricted and stopped being restricted at the first reload.
    """
    app = SimpleNamespace(state=SimpleNamespace(lan_only=True, session_token="t"))

    for spelling in ("1", "true", "TRUE", "yes", "on"):
        app.state.lan_only = False
        _settings_file(tmp_path, monkeypatch, f"KIMO_WEB_LAN_ONLY={spelling}\n")
        _refresh_app_state(app)
        assert app.state.lan_only is True, spelling

    _settings_file(tmp_path, monkeypatch, "KIMO_WEB_LAN_ONLY=false\n")
    _refresh_app_state(app)
    assert app.state.lan_only is False


def test_a_settings_file_that_omits_the_token_does_not_turn_auth_off(tmp_path, monkeypatch) -> None:
    """Absence is not "no token". It used to set app.state.session_token to
    None, which switches the middleware's token check off for the life of the
    process — a settings save that opened the server up."""
    app = SimpleNamespace(state=SimpleNamespace(lan_only=False, session_token="the-token"))
    _settings_file(tmp_path, monkeypatch, "KIMO_WEB_LAN_ONLY=false\n")

    _refresh_app_state(app)

    assert app.state.session_token == "the-token"


def test_clearing_the_token_on_purpose_still_turns_auth_off(tmp_path, monkeypatch) -> None:
    """An explicit empty value means at a reload what it means at startup.

    create_app reads `os.environ.get(...) or None`, so empty is "no token".
    Telling that apart from absence is why this reads the settings file rather
    than the environment: refresh_environment deletes the key either way.
    """
    app = SimpleNamespace(state=SimpleNamespace(lan_only=False, session_token="the-token"))
    _settings_file(tmp_path, monkeypatch, "KIMO_WEB_SESSION_TOKEN=\n")

    _refresh_app_state(app)

    assert app.state.session_token is None


@pytest.mark.asyncio
async def test_model_override_lookup_does_not_block_the_event_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = KimoCLIRunner()
    session_id = uuid4()
    proc = _live(SessionProcess(session_id))
    proc.restart_worker = AsyncMock(return_value=True)  # type: ignore[method-assign]
    runner._sessions[session_id] = proc  # noqa: SLF001
    event_loop_thread = threading.get_ident()
    lookup_threads: list[int] = []

    def lookup(_session_id) -> None:
        lookup_threads.append(threading.get_ident())
        return None

    monkeypatch.setattr(process_module, "load_session_by_id", lookup)
    summary = await runner.restart_running_workers(
        reason="config_reload",
        force=False,
        skip_model_override=True,
    )

    assert lookup_threads and lookup_threads[0] != event_loop_thread
    assert summary.restarted_session_ids == [session_id]


@pytest.mark.asyncio
async def test_restart_failure_is_not_swallowed_or_reported_as_success() -> None:
    runner = KimoCLIRunner()
    session_id = uuid4()
    proc = _live(SessionProcess(session_id))
    proc.restart_worker = AsyncMock(side_effect=RuntimeError("restart failed"))  # type: ignore[method-assign]
    runner._sessions[session_id] = proc  # noqa: SLF001

    with pytest.raises(RuntimeError, match="restart failed"):
        await runner.restart_running_workers(reason="config_reload", force=False)


@pytest.mark.asyncio
async def test_restart_summary_excludes_a_prompt_that_won_the_idle_race() -> None:
    runner = KimoCLIRunner()
    session_id = uuid4()
    proc = _live(SessionProcess(session_id))
    runner._sessions[session_id] = proc  # noqa: SLF001

    async def defer_for_new_prompt(*, reason: str | None = None) -> bool:
        proc._in_flight_prompt_ids.add("new-prompt")  # noqa: SLF001
        proc.defer_restart(reason or "restart")
        return False

    proc.restart_worker = defer_for_new_prompt  # type: ignore[method-assign]
    summary = await runner.restart_running_workers(reason="config_reload", force=False)

    assert summary.restarted_session_ids == []
    assert summary.skipped_busy_session_ids == [session_id]


def test_double_quoted_escapes_are_unescaped() -> None:
    """`KEY="a\\nb"` must arrive as a newline; single quotes stay literal."""
    parsed = parse_env_file(
        'QUOTED="say \\"hi\\""\n'
        'NEWLINE="a\\nb"\n'
        'BACKSLASH="a\\\\b"\n'
        "SINGLE='a\\nb'\n"
        'UNKNOWN="a\\qb"\n'
    )

    assert parsed["QUOTED"] == 'say "hi"'
    assert parsed["NEWLINE"] == "a\nb"
    assert parsed["BACKSLASH"] == "a\\b"
    assert parsed["SINGLE"] == "a\\nb"  # single quotes stay literal
    assert parsed["UNKNOWN"] == "a\\qb"  # unknown escape keeps its backslash


async def test_same_size_same_mtime_rewrite_still_changes_the_stamp(tmp_path) -> None:
    """The stamp used to be (mtime, size): a same-length rewrite inside the
    same timestamp tick was invisible, and the reload it asked for never ran."""
    signal = tmp_path / "reload.signal"
    signal.write_text("aaaa", encoding="utf-8")
    os.utime(signal, (1_000_000_000, 1_000_000_000))
    first = await _signal_stamp(signal)

    signal.write_text("bbbb", encoding="utf-8")  # same size...
    os.utime(signal, (1_000_000_000, 1_000_000_000))  # ...same mtime
    second = await _signal_stamp(signal)

    assert first is not None and second is not None
    assert first != second
    assert await _signal_stamp(tmp_path / "missing") is None
