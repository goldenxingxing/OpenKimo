"""Regression tests for OCR fix pkg_041."""

from __future__ import annotations

import inspect
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import MagicMock

import pytest
from kosong.message import ImageURLPart, Message
from kosong.tooling import ToolCall, ToolResult, ToolReturnValue

from kimo_cli.memory.entry import MemoryEntry
from kimo_cli.memory.storage import upsert_entry
from kimo_cli.session_state import TodoItemState
from kimo_cli.soul.dynamic_injections.cross_session_memory import (
    CrossSessionMemoryInjectionProvider,
)
from kimo_cli.soul.dynamic_injections.session_memory import SessionMemoryInjectionProvider
from kimo_cli.soul.dynamic_injections.todo_sync import TodoSyncInjectionProvider
from kimo_cli.soul.loop_detection import call_signature
from kimo_cli.wire.types import QuestionRequest


def _user(text: str) -> Message:
    from kosong.message import TextPart

    return Message(role="user", content=[TextPart(text=text)])


def _assistant(text: str = "step") -> Message:
    from kosong.message import TextPart

    return Message(role="assistant", content=[TextPart(text=text)])


# ---------------------------------------------------------------------------
# C0939 — cross-session snapshot is re-injected when history drops it
# ---------------------------------------------------------------------------


async def test_cross_session_snapshot_reinjected_after_history_clear(tmp_path: Path) -> None:
    upsert_entry(
        tmp_path / "persistent.jsonl",
        MemoryEntry(kind="user", scope="persistent", content="User prefers terse replies"),
    )
    soul = cs(SimpleNamespace(runtime=SimpleNamespace(user_memory_dir=tmp_path)))
    provider = CrossSessionMemoryInjectionProvider()

    first = await provider.get_injections([_user("hi")], soul)
    assert first and "User prefers terse replies" in first[0].content

    kept = [_user("hi"), _user(first[0].content)]
    assert await provider.get_injections(kept, soul) == []

    # /clear or a checkpoint rewind drops the snapshot without a compaction.
    again = await provider.get_injections([_user("new topic")], soul)
    assert again and "User prefers terse replies" in again[0].content


def cs(value: Any) -> Any:
    return cast(Any, value)


# ---------------------------------------------------------------------------
# C0943 — session memory is re-injected when history drops the reminder
# ---------------------------------------------------------------------------


async def test_session_memory_reinjected_after_history_clear() -> None:
    entry = MemoryEntry(kind="user", content="the user prefers terse answers")
    soul = SimpleNamespace(
        runtime=SimpleNamespace(
            session=SimpleNamespace(state=SimpleNamespace(session_memory=[entry]))
        )
    )
    provider = SessionMemoryInjectionProvider()

    first = await provider.get_injections([_user("hi")], cs(soul))
    assert first and "terse" in first[0].content

    kept = [_user("hi"), _user(first[0].content)]
    assert await provider.get_injections(kept, cs(soul)) == []

    again = await provider.get_injections([_user("fresh topic")], cs(soul))
    assert again and "terse" in again[0].content


# ---------------------------------------------------------------------------
# C2027 — a surviving sparse reminder must not starve the full list
# ---------------------------------------------------------------------------


async def test_todo_sync_reissues_full_list_when_only_sparse_survives() -> None:
    todos = [TodoItemState(title="item A", status="in_progress")]
    soul = cs(SimpleNamespace(is_subagent=False, todos=todos))
    provider = TodoSyncInjectionProvider()
    sparse = _user(
        "Todo sync: the persisted todo list still has open items "
        "(1 in_progress, 0 pending; full list earlier in context)."
    )

    result = await provider.get_injections([sparse, _assistant()], soul)

    assert len(result) == 1
    assert result[0].content.startswith("Todo sync check.")
    assert "- [in_progress] item A" in result[0].content


# ---------------------------------------------------------------------------
# C0951 — loop-detection signatures tolerate lone surrogates
# ---------------------------------------------------------------------------


def test_loop_detection_signature_tolerates_lone_surrogates() -> None:
    call = ToolCall(
        id="tc-1",
        function=ToolCall.FunctionBody(name="Shell", arguments='{"command": "echo \ud83d"}'),
    )
    result = ToolResult(
        tool_call_id="tc-1",
        return_value=ToolReturnValue(
            is_error=False,
            output="\ud83d output",
            message="ok",
            display=[],
        ),
    )

    signature = call_signature(call, result)

    assert len(signature) == 64


# ---------------------------------------------------------------------------
# C0953 — image stripping keeps the real latest user message
# ---------------------------------------------------------------------------


def test_strip_image_parts_keeps_images_in_real_last_user_message() -> None:
    from kosong.message import TextPart

    from kimo_cli.soul.message import strip_image_parts

    image = ImageURLPart(image_url=ImageURLPart.ImageURL(url="data:image/png;base64,AAAA"))
    real = Message(role="user", content=[TextPart(text="look at this"), image])
    reminder = Message(
        role="user", content=[TextPart(text="<system-reminder>\ntodo sync\n</system-reminder>")]
    )

    stripped, count = strip_image_parts([real, reminder])

    assert count == 0
    assert any(isinstance(part, ImageURLPart) for part in stripped[0].content)


# ---------------------------------------------------------------------------
# C0988 — ask_user logs with stdlib %-style formatting
# ---------------------------------------------------------------------------


def test_ask_user_logs_with_percent_placeholder() -> None:
    from kimo_cli.tools.ask_user import AskUserQuestion

    source = inspect.getsource(AskUserQuestion.__call__)

    assert 'logger.exception("Failed to get user response for question %s", request.id)' in source
    assert "for question {}" not in source


# ---------------------------------------------------------------------------
# C1001 — zoom honours params.screenshot like the desktop branch
# ---------------------------------------------------------------------------


async def test_observe_zoom_without_screenshot_returns_no_images(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from kimo_cli.tools.computer import observe
    from kimo_cli.tools.computer.observe import ComputerObserve, Params

    async def fake_call(tool: str, args: dict[str, Any]) -> Any:
        return SimpleNamespace(is_error=False, text="tree", images=[b"png"])

    monkeypatch.setattr(observe.shared, "call", fake_call)
    monkeypatch.setattr(observe.shared, "ok", lambda **kwargs: kwargs)

    tool = object.__new__(ComputerObserve)
    tool._capabilities = set()
    tool._max_dim = 768
    tool._with_frame = lambda key, text, images: (text, images)

    no_shot = await tool._window(Params(pid=1, window_id=2, zoom=[0, 0, 10, 10], screenshot=False))
    with_shot = await tool._window(Params(pid=1, window_id=2, zoom=[0, 0, 10, 10], screenshot=True))

    assert no_shot["images"] == []
    assert with_shot["images"] == [b"png"]


# ---------------------------------------------------------------------------
# C1048 — EnterPlanMode forwards custom feedback instead of a bare decline
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_enter_plan_mode_forwards_custom_feedback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kimo_cli.tools.plan.enter import EnterPlanMode

    async def wait(*_args: Any, **_kwargs: Any) -> dict[str, str]:
        return {"Enter plan mode?": "just implement it carefully"}

    monkeypatch.setattr("kimo_cli.tools.plan.enter.get_wire_or_none", lambda: MagicMock())
    monkeypatch.setattr("kimo_cli.tools.plan.enter.wire_send", lambda msg: None)
    monkeypatch.setattr(
        "kimo_cli.tools.plan.enter.get_current_tool_call_or_none",
        lambda: ToolCall(
            id="tc-1", function=ToolCall.FunctionBody(name="EnterPlanMode", arguments=None)
        ),
    )
    monkeypatch.setattr(QuestionRequest, "wait", wait)

    tool = EnterPlanMode()
    plan_mode = {"on": False}

    async def enable() -> bool:
        plan_mode["on"] = True
        return True

    tool.bind(enable, lambda: tmp_path / "plan.md", lambda: plan_mode["on"])

    result = await tool(tool.params())

    assert not result.is_error
    assert "just implement it carefully" in str(result.output)
    assert plan_mode["on"] is False


# ---------------------------------------------------------------------------
# C1087 / C1092 — kitty quiet flag and mermaid temp-file cleanup
# ---------------------------------------------------------------------------


def test_kitty_preview_suppresses_responses() -> None:
    from kimo_cli.ui.shell.image_preview import encode_kitty

    escape = encode_kitty(b"\x89PNG\r\n\x1a\nrest", chunk_size=8)

    assert escape.startswith("\x1b_Ga=T,f=100,t=d,q=3,m=")


def test_mermaid_failure_removes_temp_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kimo_cli.ui.shell import mermaid_render as mr

    created: list[Path] = []
    real_mkstemp = mr.tempfile.mkstemp

    def fake_mkstemp(**_kwargs: Any) -> tuple[int, str]:
        fd, name = real_mkstemp(dir=tmp_path, prefix="kimo-mermaid-", suffix=".png")
        created.append(Path(name))
        return fd, name

    monkeypatch.setattr(mr, "find_mmdc", lambda: "/usr/bin/mmdc")
    monkeypatch.setattr(mr.tempfile, "mkstemp", fake_mkstemp)
    monkeypatch.setattr(
        mr.subprocess,
        "run",
        lambda *a, **k: SimpleNamespace(returncode=1, stderr="boom", stdout=""),
    )

    with pytest.raises(mr.MermaidRenderError):
        mr.render_mermaid_to_png("graph TD; A-->B")

    assert created and not created[0].exists()


# ---------------------------------------------------------------------------
# C1126 — unknown display blocks: text by presence, wiki blocks formatted
# ---------------------------------------------------------------------------


def test_unknown_block_text_uses_text_presence_and_wiki_fields() -> None:
    from kosong.tooling import BriefDisplayBlock

    from kimo_cli.ui.shell.visualize._approval_panel import _unknown_block_text

    assert _unknown_block_text(BriefDisplayBlock(text="")) == ""
    wiki = SimpleNamespace(summary="Add two pages", pages=["a.md", "b.md"])
    assert _unknown_block_text(wiki) == "Add two pages\n- a.md\n- b.md"


# ---------------------------------------------------------------------------
# C1135 — steering reports whether the input was consumed
# ---------------------------------------------------------------------------


def test_handle_immediate_steer_reports_consumption() -> None:
    from kimo_cli.ui.shell.prompt import PromptMode, UserInput
    from kimo_cli.ui.shell.visualize import _PromptLiveView

    view = object.__new__(_PromptLiveView)
    view._turn_ended = False
    view._btw_runner = lambda q, cb=None: None  # pyright: ignore[reportAttributeAccessIssue]
    view._flush_prompt_refresh = lambda: None
    view._pending_local_steer_count = 0
    steered: list[Any] = []
    view._steer = lambda content: steered.append(content)

    refused = view.handle_immediate_steer(
        UserInput(mode=PromptMode.AGENT, command="/help", resolved_command="/help", content=[])
    )
    accepted = view.handle_immediate_steer(
        UserInput(
            mode=PromptMode.AGENT, command="fix this", resolved_command="fix this", content=[]
        )
    )

    assert refused is False
    assert accepted is True
    assert len(steered) == 1


# ---------------------------------------------------------------------------
# C1152 — fenced code does not open a release section
# ---------------------------------------------------------------------------


def test_changelog_heading_inside_code_fence_is_not_a_release() -> None:
    from kimo_cli.utils.changelog import parse_changelog

    md = (
        "# Changelog\n\n## 1.0\n\n### Added\n\n- item\n\n"
        "```markdown\n## not a version\n```\n\n## 0.9\n\n- old\n"
    )

    assert set(parse_changelog(md)) == {"1.0", "0.9"}


# ---------------------------------------------------------------------------
# C1180 — terminal title tolerates a closed stderr
# ---------------------------------------------------------------------------


def test_terminal_title_tolerates_closed_stderr(monkeypatch: pytest.MonkeyPatch) -> None:
    from kimo_cli.utils import proctitle

    class _Closed:
        def isatty(self) -> bool:
            return True

        def write(self, _text: str) -> int:
            raise ValueError("I/O operation on closed file")

        def flush(self) -> None:
            raise ValueError("I/O operation on closed file")

    monkeypatch.setattr(proctitle.sys, "stderr", _Closed())

    proctitle.set_terminal_title("OpenKimo")


# ---------------------------------------------------------------------------
# C1191 — quoted spans are never rewritten
# ---------------------------------------------------------------------------


def test_null_redirect_rewrite_skips_quoted_spans() -> None:
    from kimo_cli.utils.shell_quoting import rewrite_windows_null_redirect

    quoted = 'git commit -m "Avoid 2>nul; use /dev/null"'
    mixed = "echo 'a >nul' 2>nul"

    assert rewrite_windows_null_redirect(quoted, on_windows=True) == quoted
    assert rewrite_windows_null_redirect(mixed, on_windows=True) == "echo 'a >nul' 2>/dev/null"


# ---------------------------------------------------------------------------
# C1196 — short multi-line text is normalized before the early return
# ---------------------------------------------------------------------------


def test_shorten_middle_normalizes_newlines_before_width_check() -> None:
    from kimo_cli.utils.string import shorten_middle

    assert shorten_middle("ab\ncd", 5) == "ab cd"


# ---------------------------------------------------------------------------
# C1211 — tool stats from failed sessions are not counted
# ---------------------------------------------------------------------------


def test_statistics_ignores_tool_events_from_unreadable_sessions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kimo_cli.vis.api import statistics

    session_dir = tmp_path / "session-1"
    session_dir.mkdir()
    wire = session_dir / "wire.jsonl"
    # One valid line, then bytes that are not UTF-8: reading the session fails.
    wire.write_bytes(b'{"a":1}\n' + b"\xff\n")

    def fake_parse(line: str) -> Any:
        return SimpleNamespace(
            timestamp=1000.0,
            message=SimpleNamespace(
                type="ToolCall",
                payload={"id": "t1", "function": {"name": "Shell"}},
            ),
        )

    def fake_collect(msg_type: str, payload: dict[str, Any], out: list[Any]) -> None:
        out.append((msg_type, payload))

    monkeypatch.setattr(statistics, "parse_wire_file_line", fake_parse)
    monkeypatch.setattr(statistics, "collect_events", fake_collect)
    monkeypatch.setattr(statistics, "iter_session_dirs", lambda: [(session_dir, "h", None)])
    statistics._cache.clear()

    result = statistics.get_statistics()

    assert result["tool_usage"] == []
    assert result["total_sessions"] == 0


# ---------------------------------------------------------------------------
# C1217 — stored-page validation failures are server faults, not 422
# ---------------------------------------------------------------------------


async def test_admin_wiki_get_page_maps_stored_422_to_500(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fastapi import HTTPException

    from kimo_cli.web.api import admin_wiki

    async def fake_call(fn: Any) -> Any:
        raise HTTPException(422, detail="bad page")

    monkeypatch.setattr(admin_wiki, "_call", fake_call)

    with pytest.raises(HTTPException) as raised:
        await admin_wiki.get_wiki_page("concepts/x.md", admin={})

    assert raised.value.status_code == 500
    with pytest.raises(HTTPException) as invalid:
        await admin_wiki.get_wiki_page("../escape.md", admin={})
    assert invalid.value.status_code == 422


# ---------------------------------------------------------------------------
# C1218 — legacy / degraded rows still pay the dummy KDF
# ---------------------------------------------------------------------------


def test_degraded_hash_schemes_pay_the_dummy_kdf(monkeypatch: pytest.MonkeyPatch) -> None:
    from kimo_cli.web.api import auth_user

    calls: list[str] = []

    def spy(plain: str, hashed: str) -> bool:
        calls.append(hashed)
        return False

    monkeypatch.setattr(auth_user, "verify_password", spy)
    monkeypatch.setattr(auth_user._crud, "_pwd_context", None)

    auth_user._verify_password_with_dummy("pw", "sha256$salt$digest")
    assert len(calls) == 2
    calls.clear()

    auth_user._verify_password_with_dummy("pw", "$2y$12$bcryptrow")
    assert len(calls) == 2
    calls.clear()

    monkeypatch.setattr(auth_user._crud, "_pwd_context", object())
    auth_user._verify_password_with_dummy("pw", "$2y$12$bcryptrow")
    assert len(calls) == 1


# ---------------------------------------------------------------------------
# C1220 — a configured shell path makes the Shell tool available
# ---------------------------------------------------------------------------


async def test_capabilities_counts_shell_path_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kimo_cli.web.api import capabilities

    shell = tmp_path / "mysh"
    shell.write_text("#!/bin/sh\n", encoding="utf-8")

    async def no_git_bash() -> bool:
        return False

    async def no_bundled() -> None:
        return None

    monkeypatch.setenv(capabilities.SHELL_PATH_ENV, str(shell))
    monkeypatch.setattr(capabilities, "_get_git_bash_cached", no_git_bash)
    monkeypatch.setattr(capabilities, "find_bundled_shell", no_bundled)

    result = await capabilities.get_system_capabilities()

    assert result.shell_available is True

    monkeypatch.setenv(capabilities.SHELL_PATH_ENV, str(tmp_path / "missing"))
    assert (await capabilities.get_system_capabilities()).shell_available is False


# ---------------------------------------------------------------------------
# C1247 — a failing restart does not reject the reload
# ---------------------------------------------------------------------------


async def test_config_reload_survives_restart_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    from kimo_cli.web import config_reload

    class _Runner:
        async def restart_running_workers(self, **_kwargs: Any) -> Any:
            raise RuntimeError("boom")

    monkeypatch.setattr(config_reload, "_read_env_values", lambda: None)
    app = SimpleNamespace(state=SimpleNamespace())

    await config_reload.apply_reload(app, _Runner())


# ---------------------------------------------------------------------------
# C1249 — passlib backend failures are logged
# ---------------------------------------------------------------------------


def test_passlib_verify_failure_is_logged(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kimo_cli.web.db import crud

    class _Broken:
        def verify(self, plain: str, hashed: str) -> bool:
            raise RuntimeError("backend missing")

    monkeypatch.setattr(crud, "_pwd_context", _Broken())

    with caplog.at_level("ERROR"):
        assert crud.verify_password("secret", "$2y$12$bcryptrow") is False

    assert "Password verification failed" in caplog.text


# ---------------------------------------------------------------------------
# C1256 — IM channel updates read and write in one transaction
# ---------------------------------------------------------------------------


def test_update_channel_reads_and_writes_in_one_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from kimo_cli.web.im import db as im_db

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    im_db._ensure_tables(conn)
    conn.execute(
        "INSERT INTO im_channels (type, name, app_id, app_secret, enabled, config,"
        " created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        ("feishu", "old name", "app", "secret", 0, "{}", 1.0, 1.0),
    )
    conn.commit()
    sessions = 0

    @contextmanager
    def fake_session() -> Iterator[sqlite3.Connection]:
        nonlocal sessions
        sessions += 1
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise

    def _no_second_session(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("update_channel opened a second session")

    monkeypatch.setattr(im_db, "db_session", fake_session)
    monkeypatch.setattr(im_db, "get_channel", _no_second_session)

    row = im_db.update_channel(1, app_secret="rotated", config={"a": 1})

    assert row is not None
    assert row.app_secret == "rotated"
    assert row.name == "old name"
    assert row.config["a"] == 1
    assert sessions == 1


# ---------------------------------------------------------------------------
# C1315 — wiki telemetry logging failures never escape
# ---------------------------------------------------------------------------


def test_wiki_telemetry_logging_failure_never_escapes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from kimo_cli.wiki import telemetry

    class _BrokenLogger:
        def opt(self, **_kwargs: Any) -> _BrokenLogger:
            raise RuntimeError("sink down")

    def broken_track(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("track down")

    monkeypatch.setattr(telemetry, "logger", _BrokenLogger())
    monkeypatch.setattr(telemetry, "track", broken_track)

    telemetry.track_wiki_event("wiki_committed", page_count=1)
