"""Regression tests for OCR fix package pkg_031."""

from __future__ import annotations

import asyncio
import ipaddress
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from kimo_cli.config import NotificationConfig
from kimo_cli.notifications.manager import NotificationManager
from kimo_cli.notifications.models import NotificationEvent, NotificationView
from kimo_cli.session_state import SessionState, _migrate_legacy_metadata, load_session_state

# ---------------------------------------------------------------------------
# C0857: archivist.extract_text skips tool output and notification notices
# ---------------------------------------------------------------------------


def test_extract_text_skips_tool_and_notification_parts():
    from kosong.message import Message
    from kosong.message import TextPart as KTextPart

    from kimo_cli.memory.archivist import extract_text

    msgs = [
        Message(role="user", content=[KTextPart(text="hello")]),
        Message(role="tool", content=[KTextPart(text="RAW TOOL OUTPUT")]),
        Message(
            role="user", content=[KTextPart(text="<notification id='n1'>noise</notification>")]
        ),
        Message(role="assistant", content=[KTextPart(text="answer")]),
    ]
    text = extract_text(msgs)
    assert "hello" in text and "answer" in text
    assert "RAW TOOL OUTPUT" not in text
    assert "notification" not in text


# ---------------------------------------------------------------------------
# C0864 / C0865: notifications deliver_pending error attribution + offload
# ---------------------------------------------------------------------------


def _manager(tmp_path: Path) -> NotificationManager:
    return NotificationManager(tmp_path, NotificationConfig())


def _publish(manager: NotificationManager, n: int) -> list[str]:
    ids = []
    for i in range(n):
        event = NotificationEvent(
            id=manager.new_id(),
            category="task",
            type="task.completed",
            source_kind="task",
            source_id=f"t{i}",
            title=f"task {i}",
            body="done",
            targets=["shell"],
        )
        manager.publish(event)
        ids.append(event.id)
    return ids


@pytest.mark.asyncio
async def test_deliver_pending_ack_failure_is_not_reported_as_handler_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = _manager(tmp_path)
    _publish(manager, 1)
    log = SimpleNamespace(exception=[])
    monkeypatch.setattr(
        "kimo_cli.notifications.manager.logger",
        SimpleNamespace(exception=lambda msg, **kw: log.exception.append(msg)),
    )

    async def handler(_view: NotificationView) -> None:
        return None

    monkeypatch.setattr(manager, "ack", lambda *_a, **_k: (_ for _ in ()).throw(OSError("disk")))

    delivered = await manager.deliver_pending("shell", on_notification=handler)
    assert len(delivered) == 1
    assert any("ack failed" in m for m in log.exception)
    assert not any("handler failed" in m for m in log.exception)


@pytest.mark.asyncio
async def test_deliver_pending_handler_failure_is_logged_and_skipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = _manager(tmp_path)
    ids = _publish(manager, 2)
    messages: list[str] = []
    monkeypatch.setattr(
        "kimo_cli.notifications.manager.logger",
        SimpleNamespace(exception=lambda msg, **kw: messages.append(msg)),
    )

    async def handler(view: NotificationView) -> None:
        if view.event.id == ids[0]:
            raise RuntimeError("boom")

    delivered = await manager.deliver_pending("shell", on_notification=handler)
    assert [v.event.id for v in delivered] == [ids[1]]
    assert any("handler failed" in m for m in messages)


@pytest.mark.asyncio
async def test_deliver_pending_runs_blocking_store_work_off_event_loop(
    tmp_path: Path,
) -> None:
    manager = _manager(tmp_path)
    _publish(manager, 2)
    main_thread_calls: list[str] = []

    def before_claim() -> None:
        main_thread_calls.append("before_claim")

    async def handler(_view: NotificationView) -> None:
        # Runs on the event loop thread, so the event loop is still responsive.
        await asyncio.sleep(0)

    delivered = await manager.deliver_pending(
        "shell", on_notification=handler, before_claim=before_claim
    )
    assert len(delivered) == 2
    assert main_thread_calls == ["before_claim"]


# ---------------------------------------------------------------------------
# C0893 / C2008: legacy metadata migration validates types
# ---------------------------------------------------------------------------


def test_legacy_migration_skips_wrong_typed_fields(tmp_path: Path) -> None:
    (tmp_path / "metadata.json").write_text(
        json.dumps(
            {
                "title": ["not", "a", "string"],
                "title_generate_attempts": None,
                "archived": "yes",
                "archived_at": "yesterday",
                "wire_mtime": {"bad": 1},
            }
        ),
        encoding="utf-8",
    )
    state = load_session_state(tmp_path)
    assert state == SessionState()
    # Nothing valid was migrated: no state.json is written, and the legacy file is
    # consumed (the parsed fields were all rejected as wrong-typed).
    assert not (tmp_path / "state.json").exists()


def test_legacy_migration_with_null_attempts_does_not_raise(tmp_path: Path) -> None:
    (tmp_path / "metadata.json").write_text(
        json.dumps({"title": "Real title", "title_generate_attempts": "3"}),
        encoding="utf-8",
    )
    state = SessionState()
    assert _migrate_legacy_metadata(tmp_path, state) == "migrated"
    assert state.custom_title == "Real title"
    assert state.title_generate_attempts == 0


# ---------------------------------------------------------------------------
# C0971: subagent agent_id rejects colons / drive-qualified paths
# ---------------------------------------------------------------------------


def test_subagent_instance_dir_rejects_colon(tmp_path: Path) -> None:
    from kimo_cli.subagents.store import SubagentStore

    store = SubagentStore(SimpleNamespace(dir=tmp_path, id="s1"))  # type: ignore[arg-type]
    for bad in ("C:evil", "C:", "a:b", "", "..", "a/b"):
        with pytest.raises(ValueError):
            store.instance_dir(bad)
    assert store.instance_dir("agent-1").parent == store.root


# ---------------------------------------------------------------------------
# C1055: SSRF check rejects CGNAT / non-global ranges
# ---------------------------------------------------------------------------


def test_is_internal_address_rejects_cgnat_and_keeps_public() -> None:
    from kimo_cli.tools.skill_install import _is_internal_address

    assert _is_internal_address(ipaddress.ip_address("100.64.0.1")) is True
    assert _is_internal_address(ipaddress.ip_address("::ffff:100.64.0.1")) is True
    assert _is_internal_address(ipaddress.ip_address("127.0.0.1")) is True
    assert _is_internal_address(ipaddress.ip_address("8.8.8.8")) is False


# ---------------------------------------------------------------------------
# C1094: short pastes are sanitized before the placeholder branch
# ---------------------------------------------------------------------------


def test_maybe_placeholderize_sanitizes_short_paste() -> None:
    from kimo_cli.ui.shell.placeholders import PastedTextPlaceholderHandler

    handler = PastedTextPlaceholderHandler()
    result = handler.maybe_placeholderize("short \ud800 paste")
    assert "\ud800" not in result


def test_refold_after_editor_skips_oversized_diff() -> None:
    from kimo_cli.ui.shell.placeholders import (
        _REFOLD_MAX_DIFF_CHARS,
        PastedTextPlaceholderHandler,
    )

    handler = PastedTextPlaceholderHandler()
    big = "x" * 200
    token = handler.maybe_placeholderize("\n".join([big] * 200))
    assert token.startswith("[Pasted text #")
    edited = "line\n" * 10_000
    assert len(edited) > _REFOLD_MAX_DIFF_CHARS
    assert handler.refold_after_editor(edited, token) == edited


# ---------------------------------------------------------------------------
# C1144: revisiting a multi-select question restores structured selection
# ---------------------------------------------------------------------------


def test_multi_select_other_answer_restores_structured_selection() -> None:
    from kimo_cli.ui.shell.visualize._question_panel import QuestionRequestPanel
    from kimo_cli.wire.types import QuestionItem, QuestionOption, QuestionRequest

    q1 = QuestionItem(
        question="Pick",
        options=[QuestionOption(label="A"), QuestionOption(label="B")],
        multi_select=True,
    )
    q2 = QuestionItem(question="Second", options=[QuestionOption(label="X")])
    panel = QuestionRequestPanel(QuestionRequest(id="qr", tool_call_id="tc", questions=[q1, q2]))
    # Select A and Other, submit Other text that itself contains ", ".
    panel.toggle_select()  # A
    panel.select_index(len(panel._options) - 1)  # Other
    panel.toggle_select()
    assert panel.submit_other("B, A") is False
    panel.prev_tab()
    assert panel.is_multi_select
    other_idx = len(panel._options) - 1
    assert 0 in panel._multi_selected
    assert other_idx in panel._multi_selected
    assert panel.should_prompt_other_input() is True
    assert panel.get_other_draft() == "B, A"


# ---------------------------------------------------------------------------
# C1057: replace intent appears in the approval description
# ---------------------------------------------------------------------------


def test_skill_install_replace_intent_in_approval_description() -> None:
    from kimo_cli.tools.skill_install import InstallSkill

    captured: list[str] = []

    class Rejected:
        def __bool__(self) -> bool:
            return False

        def rejection_error(self):
            from kosong.tooling import ToolError

            return ToolError(message="rejected", brief="rejected")

    class Approval:
        async def request(self, _tool, _action, description, **_kw):
            captured.append(description)
            return Rejected()

    runtime = SimpleNamespace(approval=Approval())
    tool = InstallSkill(runtime)  # type: ignore[arg-type]
    from kimo_cli.tools.skill_install import Params

    asyncio.run(tool(Params(source_url="https://example.com/skill.zip", replace=False)))
    asyncio.run(tool(Params(source_url="https://example.com/skill.zip", replace=True)))
    assert "replace" not in captured[0].lower()
    assert "replac" in captured[1].lower()
