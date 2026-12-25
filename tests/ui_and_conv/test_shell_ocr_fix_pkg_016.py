"""Regression tests for the shell slash-command OCR fixes (pkg_016)."""

from __future__ import annotations

import asyncio
import contextlib
import io
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest
from rich.console import Console

from kimo_cli.soul.kimosoul import KimoSoul
from kimo_cli.ui.shell import slash as shell_slash
from kimo_cli.ui.shell.prompt import PromptMode, UserInput
from kimo_cli.utils.slashcmd import SlashCommand


def _user_input(command: str) -> UserInput:
    return UserInput(
        mode=PromptMode.AGENT,
        command=command,
        resolved_command=command,
        content=[],
    )


def _soul_shell(tmp_path: Path) -> Mock:
    soul = Mock(spec=KimoSoul)
    soul.runtime.session.work_dir = tmp_path
    soul.runtime.session.id = "current-session-id"
    soul.runtime.session.dir = tmp_path / "session"
    soul.runtime.session.title = "t"
    soul.runtime.session.is_empty.return_value = False
    soul.runtime.config.source_file = None
    shell = Mock()
    shell.soul = soul
    return shell


@pytest.fixture
def captured_console(monkeypatch: pytest.MonkeyPatch) -> io.StringIO:
    buf = io.StringIO()
    console = Console(file=buf, width=1000, force_terminal=False, color_system=None)
    monkeypatch.setattr(shell_slash, "console", console)
    return buf


# /exit — C1111 -------------------------------------------------------------


def test_exit_interception_matches_command_name_with_arguments() -> None:
    from kimo_cli.ui.shell import Shell

    assert Shell._should_exit_input(_user_input("/exit now"))
    assert Shell._should_exit_input(_user_input("quit please"))
    assert Shell._should_exit_input(_user_input("/quit"))
    assert not Shell._should_exit_input(_user_input("exits"))
    assert not Shell._should_exit_input(_user_input(""))


# /new — C1112 --------------------------------------------------------------


def test_new_session_keeps_current_session_when_create_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shell = _soul_shell(tmp_path)
    session = shell.soul.runtime.session
    session.is_empty.return_value = True
    session.delete = Mock()

    async def _fail_create(_work_dir: Any) -> Any:
        raise OSError("disk full")

    monkeypatch.setattr(shell_slash.Session, "create", staticmethod(_fail_create))

    with pytest.raises(OSError):
        asyncio.run(shell_slash._do_new_session(shell, ""))

    session.delete.assert_not_called()


# /theme — C1113 ------------------------------------------------------------


def test_theme_switch_without_config_file_keeps_custom_theme(
    tmp_path: Path, captured_console: io.StringIO
) -> None:
    from kimo_cli.ui.theme import (
        CustomTheme,
        clear_custom_theme,
        get_custom_theme,
        set_custom_theme,
    )

    shell = _soul_shell(tmp_path)
    set_custom_theme(CustomTheme(name="mine", base="dark"))
    try:
        shell_slash.theme(shell, "light")
        assert get_custom_theme() is not None
    finally:
        clear_custom_theme()


# /image — C1114 ------------------------------------------------------------


def test_image_command_escapes_paths_with_brackets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, captured_console: io.StringIO
) -> None:
    from kimo_cli import flags

    shell = _soul_shell(tmp_path)
    monkeypatch.setattr(flags, "enabled", lambda _name: True)
    monkeypatch.setattr("kimo_cli.ui.shell.image_preview.display_image", lambda _path: False)

    missing = tmp_path / "dir[/api]" / "missing.png"
    shell_slash.image(shell, str(missing))

    shown = tmp_path / "shot[bold].png"
    shown.write_bytes(b"")
    shell_slash.image(shell, str(shown))

    output = captured_console.getvalue()
    assert "dir[/api]" in output
    assert "shot[bold].png" in output


# /hooks — C1115 ------------------------------------------------------------


def test_hooks_command_escapes_matcher_and_command(
    tmp_path: Path, captured_console: io.StringIO
) -> None:
    shell = _soul_shell(tmp_path)
    engine = Mock()
    engine.summary = ["PreToolUse"]
    engine.details.return_value = {
        "PreToolUse": [{"matcher": ".*[/].*", "command": "sed s|[/]||g", "source": "config"}]
    }
    shell.soul.hook_engine = engine

    shell_slash.hooks(shell, "")

    output = captured_console.getvalue()
    assert ".*[/].*" in output
    assert "sed s|[/]||g" in output


# /undo — C1116 -------------------------------------------------------------


def test_undo_turn_zero_inherits_owner_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, captured_console: io.StringIO
) -> None:
    import kimo_cli.session_fork as session_fork
    from kimo_cli.cli import Reload
    from kimo_cli.session import Session
    from kimo_cli.session_state import SessionState, load_session_state

    shell = _soul_shell(tmp_path)
    shell.soul.runtime.session.state.owner_id = "alice"
    shell.soul.runtime.session.dir = tmp_path / "old-session"
    shell.soul.runtime.session.title = "First turn"

    monkeypatch.setattr(
        session_fork,
        "enumerate_turns",
        lambda _path: [session_fork.TurnInfo(index=0, user_text="hello")],
    )

    class _Choice:
        def __init__(self, **_kwargs: object) -> None:
            pass

        async def prompt_async(self) -> str:
            return "0"

    monkeypatch.setattr(shell_slash, "ChoiceInput", _Choice)

    new_dir = tmp_path / "new-session"
    new_dir.mkdir()

    class _NewSession:
        id = "new-session-id"
        dir = new_dir

    async def _create(_work_dir: Any) -> _NewSession:
        return _NewSession()

    monkeypatch.setattr(Session, "create", staticmethod(_create))
    monkeypatch.setattr("kimo_cli.session_state.load_session_state", lambda _d: SessionState())

    with pytest.raises(Reload):
        asyncio.run(shell_slash.undo(shell, ""))

    state = load_session_state(new_dir)
    assert state.owner_id == "alice"
    assert state.custom_title == "Undo: First turn"


# /mermaid — C2066 ----------------------------------------------------------


def test_mermaid_fallback_prints_source_literally(
    monkeypatch: pytest.MonkeyPatch, captured_console: io.StringIO
) -> None:
    from kimo_cli import flags

    monkeypatch.setattr(flags, "enabled", lambda _name: True)
    monkeypatch.setattr("kimo_cli.ui.shell.mermaid_render.mmdc_available", lambda: False)

    shell_slash.mermaid(Mock(), "graph TD; A[/start/] --> B[Done]")

    assert "A[/start/] --> B[Done]" in captured_console.getvalue()


# /title — C2065 ------------------------------------------------------------


def test_title_command_escapes_markup_titles(tmp_path: Path, captured_console: io.StringIO) -> None:
    shell = _soul_shell(tmp_path)
    shell.soul.runtime.session.title = "fix [/api] route"

    asyncio.run(shell_slash.title(shell, ""))

    assert "fix [/api] route" in captured_console.getvalue()


def test_title_set_escapes_new_title(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, captured_console: io.StringIO
) -> None:
    import kimo_cli.session_state as session_state

    shell = _soul_shell(tmp_path)
    monkeypatch.setattr(
        session_state, "load_session_state", lambda _d: session_state.SessionState()
    )
    monkeypatch.setattr(session_state, "save_session_state", lambda _s, _d: None)

    asyncio.run(shell_slash.title(shell, "new [/api] title"))

    assert "new [/api] title" in captured_console.getvalue()


# /help — C2064 -------------------------------------------------------------


def test_help_renders_bracket_descriptions_literally(
    monkeypatch: pytest.MonkeyPatch, captured_console: io.StringIO
) -> None:
    cmd = SlashCommand(
        name="bracket-demo",
        description="Use [/api] route and [docs](https://example.com)",
        func=lambda _app, _args: None,
        aliases=[],
    )
    shell = Mock()
    shell.available_slash_commands = {cmd.name: cmd}
    monkeypatch.setattr(
        shell_slash.console, "pager", lambda *_a, **_k: contextlib.nullcontext(), raising=False
    )

    shell_slash.help(shell, "")

    output = captured_console.getvalue()
    assert "[/api]" in output
    assert "[docs](https://example.com)" in output
