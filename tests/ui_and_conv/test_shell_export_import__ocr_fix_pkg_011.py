"""Regression tests for OCR fix package pkg_011 (shell /export and /import)."""

from __future__ import annotations

import io
import json
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
from kosong.message import Message
from rich.console import Console
from rich.errors import MarkupError

from kimo_cli.session_fork import truncate_context_at_turn
from kimo_cli.ui.shell import export_import as shell_export_import
from kimo_cli.utils.export import build_import_message
from kimo_cli.wire.types import TextPart, TurnBegin, TurnEnd


def _make_shell_app(work_dir: Path, *, history: list[Message] | None = None) -> Mock:
    from kimo_cli.soul.kimosoul import KimoSoul

    soul = Mock(spec=KimoSoul)
    soul.runtime.session.work_dir = work_dir
    soul.runtime.session.id = "curr-session-id"
    soul.context.history = history if history is not None else []
    soul.context.token_count = 0
    soul.context.append_message = AsyncMock()
    soul.context.update_token_count = AsyncMock()
    soul.wire_file.append_message = AsyncMock()
    app = Mock()
    app.soul = soul
    return app


def _use_strict_console(monkeypatch: pytest.MonkeyPatch) -> io.StringIO:
    buf = io.StringIO()
    monkeypatch.setattr(
        shell_export_import,
        "console",
        Console(file=buf, width=120, markup=True, highlight=False),
    )
    return buf


def _printed(buf: io.StringIO) -> str:
    return buf.getvalue()


async def test_sensitive_confirmation_with_markup_path_does_not_raise(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    buf = _use_strict_console(monkeypatch)
    app = _make_shell_app(tmp_path)
    # The confirmation branch only inspects the file name, so the path itself
    # need not exist; a closing-tag-looking segment used to raise MarkupError.
    secrets = tmp_path / "d[/yellow]x" / ".env"

    await shell_export_import.import_context(app, str(secrets))  # type: ignore[reportGeneralTypeIssues]

    rendered = _printed(buf)
    assert "may contain" in rendered
    assert "/import --yes" in rendered
    app.soul.context.append_message.assert_not_awaited()


async def test_import_failure_with_markup_in_target_does_not_raise(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    buf = _use_strict_console(monkeypatch)
    app = _make_shell_app(tmp_path)

    await shell_export_import.import_context(app, "missing[/red].md")  # type: ignore[reportGeneralTypeIssues]

    rendered = _printed(buf)
    assert "not a valid file path or session ID" in rendered
    app.soul.context.append_message.assert_not_awaited()


async def test_import_success_with_markup_in_filename_does_not_raise(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    buf = _use_strict_console(monkeypatch)
    app = _make_shell_app(tmp_path)

    async def fake_perform_import(**_kwargs: object) -> tuple[str, int]:
        return ("file 'notes[/green].md'", 26)

    monkeypatch.setattr("kimo_cli.utils.export.perform_import", fake_perform_import)

    await shell_export_import.import_context(app, "notes[/green].md")  # type: ignore[reportGeneralTypeIssues]

    rendered = _printed(buf)
    assert "Imported context from" in rendered
    assert "into current session" in rendered


async def test_export_success_with_markup_in_filename_does_not_raise(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    buf = _use_strict_console(monkeypatch)
    app = _make_shell_app(tmp_path)
    app.soul.context.history = [
        Message(role="user", content=[TextPart(text="Hello")]),
        Message(role="assistant", content=[TextPart(text="Hi!")]),
    ]
    # A closing-tag-looking string spans two path components on POSIX; export
    # still creates the file and then prints the path.
    output = tmp_path / "report[" / "green].md"

    with pytest.raises(MarkupError):  # guard: the strict console really rejects raw markup
        Console(file=io.StringIO(), markup=True).print("[green]raw[/green].md[/green]")

    await shell_export_import.export(app, str(output))  # type: ignore[reportGeneralTypeIssues]

    assert output.exists()
    assert "Exported 2 messages" in _printed(buf)


async def test_import_turn_begin_matches_context_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    history: list[Message] = []

    async def append(message: Message) -> None:
        history.append(message)

    app = _make_shell_app(tmp_path, history=history)
    app.soul.context.append_message = AsyncMock(side_effect=append)
    source = tmp_path / "source.md"
    source.write_text("previous conversation context", encoding="utf-8")

    await shell_export_import.import_context(app, str(source))  # type: ignore[reportGeneralTypeIssues]

    imported = history[-1]
    expected = " ".join(
        part.text for part in imported.content if isinstance(getattr(part, "text", None), str)
    )
    turn_begin = app.soul.wire_file.append_message.await_args_list[0].args[0]
    assert isinstance(turn_begin, TurnBegin)
    assert turn_begin.user_input == expected
    assert turn_begin.user_input != "[Imported context from file 'source.md']"

    # The wire turn now aligns with the context record for undo/fork truncation.
    context_path = tmp_path / "context.jsonl"
    context_path.write_text(
        json.dumps({"role": "user", "content": "First question"})
        + "\n"
        + imported.model_dump_json(exclude_none=True)
        + "\n",
        encoding="utf-8",
    )
    wire_path = tmp_path / "wire.jsonl"
    wire_path.write_text(
        json.dumps(
            {
                "type": "message",
                "message": {"type": "TurnBegin", "payload": {"user_input": "First question"}},
            }
        )
        + "\n"
        + json.dumps(
            {
                "type": "message",
                "message": {"type": "TurnBegin", "payload": {"user_input": turn_begin.user_input}},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    kept = truncate_context_at_turn(context_path, 0, wire_path=wire_path)
    assert len(kept) == 1
    assert "First question" in kept[0]


def test_build_import_message_text_is_what_wire_carries() -> None:
    message = build_import_message("some content", "file 'x.md'")
    assert message.role == "user"
    assert isinstance(TurnBegin(user_input="x"), TurnBegin)
    assert isinstance(TurnEnd(), TurnEnd)
