"""Interactive session picker with directory scope toggle and text filtering.

Provides a full-screen prompt_toolkit Application that lets the user browse
sessions for the current working directory or across all known directories,
toggled via ``Ctrl+A``. Typing in the filter box narrows the list by title,
session id, and (in all-directories scope) work directory — the searchable-list
capability aligned with kimo-cli's TUI.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Literal

from kaos.path import KaosPath
from prompt_toolkit.application import Application
from prompt_toolkit.formatted_text import StyleAndTextTuples
from prompt_toolkit.key_binding import KeyBindings, KeyPressEvent
from prompt_toolkit.layout import HSplit, Layout, Window
from prompt_toolkit.layout.controls import FormattedTextControl
from prompt_toolkit.styles import Style
from prompt_toolkit.widgets import Box, Frame, RadioList, TextArea

from kimo_cli.session import Session
from kimo_cli.utils.datetime import format_relative_time
from kimo_cli.utils.logging import logger

SessionScope = Literal["current", "all"]

_EMPTY_SESSION_ID = "__empty__"


def _shorten_work_dir(work_dir: str, max_len: int = 30) -> str:
    """Abbreviate a work directory path for display."""
    home = os.path.normpath(str(Path.home()))
    home_root = home.rstrip(os.sep)
    if work_dir == home:
        work_dir = "~"
    elif work_dir.startswith(home_root + os.sep):
        work_dir = "~" + work_dir[len(home_root) :]
    if len(work_dir) <= max_len:
        return work_dir
    return "..." + work_dir[-(max_len - 3) :]


def filter_sessions(sessions: list[Session], query: str) -> list[Session]:
    """Return sessions matching ``query`` (case-insensitive substring).

    Matches against the title, the session id, and the work directory. An empty
    or whitespace-only query returns the input unchanged. Kept pure so the
    filtering rule is unit-testable without a terminal.
    """
    needle = query.strip().lower()
    if not needle:
        return list(sessions)
    return [
        session
        for session in sessions
        if needle in session.title.lower()
        or needle in session.id.lower()
        or needle in str(session.work_dir).lower()
    ]


class SessionPickerApp:
    """Full-screen session picker with Ctrl+A scope toggle and text filtering."""

    def __init__(
        self,
        *,
        work_dir: KaosPath,
        current_session: Session,
    ) -> None:
        self._work_dir = work_dir
        self._current_session = current_session
        self._scope: SessionScope = "current"
        self._sessions: list[Session] = []
        self._reload_version: int = 0
        self._loading: bool = False
        self._load_error: str | None = None

        self._radio_list = RadioList[str](
            values=[(_EMPTY_SESSION_ID, "Loading...")],
            default=_EMPTY_SESSION_ID,
            show_numbers=False,
            select_on_focus=True,
            open_character="",
            select_character="\u276f",
            close_character="",
            show_cursor=False,
            show_scrollbar=False,
            container_style="class:task-list",
            checked_style="class:task-list.checked",
        )
        self._search_input = TextArea(
            height=1,
            prompt="Filter: ",
            multiline=False,
            wrap_lines=False,
            style="class:footer",
        )
        self._search_input.buffer.on_text_changed += self._on_query_changed
        self._app = self._build_app()

    async def run(self) -> tuple[str, KaosPath] | None:
        """Run the picker and return ``(session_id, work_dir)``, or *None*."""
        await self._load_sessions()
        self._loading = False
        self._load_error = None
        self._sync_radio_list()
        result = await self._app.run_async()
        if result is None:
            return None
        if result == _EMPTY_SESSION_ID:
            return None
        # Look up the work_dir for the selected session.
        for s in self._sessions:
            if s.id == result:
                return (result, s.work_dir)
        return None

    # ------------------------------------------------------------------
    # Data loading
    # ------------------------------------------------------------------

    async def _load_sessions(self, version: int | None = None) -> None:
        """Load the session list for the current scope.

        `version` is the reload this load belongs to. A stale one must not
        publish: the caller's guard runs *after* this returns, so assigning
        unconditionally let an old scope's list land in `self._sessions` and
        stay there — the guard then skipped the redraw, and the picker showed
        the wrong scope's sessions until the next toggle.
        """
        current = self._current_session

        if self._scope == "current":
            sessions = [s for s in await Session.list(self._work_dir) if s.id != current.id]
        else:
            sessions = [s for s in await Session.list_all() if s.id != current.id]

        await current.refresh()
        if not current.is_empty():
            sessions.insert(0, current)
        if version is not None and version != self._reload_version:
            return
        self._sessions = sessions

    def _build_values(self) -> list[tuple[str, str]]:
        if self._loading:
            # Never rebuild selectable rows from `_sessions` while a reload is in
            # flight: it still holds the previous scope's sessions.
            return [(_EMPTY_SESSION_ID, "Loading...")]
        if self._load_error is not None:
            return [(_EMPTY_SESSION_ID, self._load_error)]
        sessions = filter_sessions(self._sessions, self._query)
        if not sessions:
            label = "No matching sessions." if self._query else "No sessions found."
            return [(_EMPTY_SESSION_ID, label)]

        current_id = self._current_session.id
        values: list[tuple[str, str]] = []
        for session in sessions:
            time_str = format_relative_time(session.updated_at)
            short_id = session.id[:8]
            marker = " (current)" if session.id == current_id else ""

            title_line = f"{session.title}{marker}"
            meta_parts = [time_str, short_id]
            if self._scope == "all":
                meta_parts.append(_shorten_work_dir(str(session.work_dir)))
            meta_line = "  " + " \u00b7 ".join(meta_parts)
            label = f"{title_line}\n{meta_line}"

            values.append((session.id, label))
        return values

    @property
    def _query(self) -> str:
        return self._search_input.text

    def _sync_radio_list(self) -> None:
        values = self._build_values()
        self._radio_list.values = values
        default = values[0][0]
        self._radio_list.current_value = default
        self._radio_list.current_values = [default]
        for idx, (val, _) in enumerate(values):
            if val == default:
                self._radio_list._selected_index = idx  # pyright: ignore[reportPrivateUsage]
                break

    def _move_selection(self, delta: int) -> None:
        values = self._radio_list.values
        if not values:
            return
        current = self._radio_list._selected_index  # pyright: ignore[reportPrivateUsage]
        new_index = max(0, min(len(values) - 1, current + delta))
        value = values[new_index][0]
        self._radio_list._selected_index = new_index  # pyright: ignore[reportPrivateUsage]
        self._radio_list.current_value = value
        self._radio_list.current_values = [value]
        self._app.invalidate()

    def _on_query_changed(self, _buffer: object) -> None:
        self._sync_radio_list()
        self._app.invalidate()

    # ------------------------------------------------------------------
    # UI construction
    # ------------------------------------------------------------------

    def _header_fragments(self) -> StyleAndTextTuples:
        scope_label = "current directory" if self._scope == "current" else "all directories"
        total = len(self._sessions)
        shown = len(filter_sessions(self._sessions, self._query))
        current_value = self._radio_list.current_value
        if current_value is None or current_value == _EMPTY_SESSION_ID:
            selected = 0
        else:
            selected = self._radio_list._selected_index + 1  # pyright: ignore[reportPrivateUsage]
        if self._loading:
            count = "loading"
        elif self._load_error is not None:
            count = "unavailable"
        else:
            count = f"{shown} of {total}" if shown != total else f"{total}"
        return [
            ("class:header.title", f" SESSIONS ({selected} selected · {count}) "),
            ("class:header.meta", f" [{scope_label}] "),
        ]

    def _footer_fragments(self) -> StyleAndTextTuples:
        scope_action = "show all projects" if self._scope == "current" else "show current project"
        return [
            ("class:footer.text", " Type to filter"),
            ("class:footer.text", " \u00b7 "),
            ("class:footer.text", " \u2191/\u2193 to move"),
            ("class:footer.text", " \u00b7 "),
            ("class:footer.text", f" Ctrl+A to {scope_action}"),
            ("class:footer.text", " \u00b7 "),
            ("class:footer.text", "Enter to select"),
            ("class:footer.text", " \u00b7 "),
            ("class:footer.text", "Esc to cancel "),
        ]

    def _build_app(self) -> Application[str | None]:
        kb = KeyBindings()

        @kb.add("escape")
        @kb.add("c-c")
        def _cancel(event: KeyPressEvent) -> None:
            event.app.exit(result=None)

        @kb.add("enter", eager=True)
        def _select(event: KeyPressEvent) -> None:
            value = self._radio_list.current_value
            if value is None or value == _EMPTY_SESSION_ID:
                # Placeholder rows (loading / empty / error) are not selectable.
                return
            event.app.exit(result=value)

        @kb.add("c-a", eager=True)
        def _toggle_scope(event: KeyPressEvent) -> None:
            self._scope = "all" if self._scope == "current" else "current"
            self._reload_version += 1
            event.app.create_background_task(self._reload_and_refresh(event.app))

        @kb.add("up", eager=True)
        def _up(event: KeyPressEvent) -> None:
            self._move_selection(-1)

        @kb.add("down", eager=True)
        def _down(event: KeyPressEvent) -> None:
            self._move_selection(1)

        header = Window(
            FormattedTextControl(self._header_fragments),
            height=1,
            style="class:header",
        )
        search = self._search_input
        body = Frame(
            Box(self._radio_list, padding=1),
            title=lambda: " Sessions ",
        )
        footer = Window(
            FormattedTextControl(self._footer_fragments),
            height=1,
            style="class:footer",
        )

        return Application(
            layout=Layout(
                HSplit([header, search, body, footer]),
                focused_element=self._search_input,
            ),
            key_bindings=kb,
            full_screen=True,
            erase_when_done=True,
            style=_session_picker_style(),
        )

    async def _reload_and_refresh(self, app: Application[str | None]) -> None:
        version = self._reload_version

        # Show loading state; filter edits are ignored until this reload settles.
        self._loading = True
        self._load_error = None
        self._radio_list.values = [(_EMPTY_SESSION_ID, "Loading...")]
        self._radio_list.current_value = _EMPTY_SESSION_ID
        self._radio_list._selected_index = 0  # pyright: ignore[reportPrivateUsage]
        app.invalidate()

        try:
            await self._load_sessions(version)
        except Exception:
            logger.exception("Failed to reload sessions")
            if version != self._reload_version:
                return
            # Drop the previous scope's sessions so they are not offered under
            # the new scope; show a non-selectable error row instead.
            self._sessions = []
            self._loading = False
            self._load_error = "Failed to load sessions."
            self._sync_radio_list()
            app.invalidate()
            return

        if version != self._reload_version:
            return  # stale reload; a newer toggle already started

        self._loading = False
        self._load_error = None
        self._sync_radio_list()
        app.invalidate()


def _session_picker_style() -> Style:
    from kimo_cli.ui.theme import get_task_browser_style

    return get_task_browser_style()
