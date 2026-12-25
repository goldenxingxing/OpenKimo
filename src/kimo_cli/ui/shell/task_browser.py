import asyncio
import time
from dataclasses import dataclass, field
from typing import Literal

from prompt_toolkit.application import Application
from prompt_toolkit.application.run_in_terminal import run_in_terminal
from prompt_toolkit.filters import Condition
from prompt_toolkit.formatted_text import StyleAndTextTuples
from prompt_toolkit.key_binding import KeyBindings, KeyPressEvent
from prompt_toolkit.layout import HSplit, Layout, VSplit, Window
from prompt_toolkit.layout.controls import FormattedTextControl
from prompt_toolkit.output import Output
from prompt_toolkit.styles import Style
from prompt_toolkit.widgets import Box, Frame, RadioList
from rich.console import Group
from rich.panel import Panel
from rich.text import Text

from kimo_cli.background import TaskView, is_terminal_status
from kimo_cli.soul.kimosoul import KimoSoul
from kimo_cli.ui.shell.console import console
from kimo_cli.utils.datetime import format_duration, format_relative_time
from kimo_cli.utils.logging import logger

TaskBrowserFilter = Literal["all", "active"]

_EMPTY_TASK_ID = "__empty__"
_PREVIEW_MAX_LINES = 6
_PREVIEW_MAX_BYTES = 4_000
_FULL_OUTPUT_MAX_BYTES = 200_000
_FULL_OUTPUT_MAX_LINES = 4_000
_AUTO_REFRESH_SECONDS = 1.0
_FLASH_MESSAGE_SECONDS = 3.0


def format_task_choice(view: TaskView, *, now: float | None = None) -> str:
    description = view.spec.description.strip() or "(no description)"
    return " · ".join(
        [
            f"[{view.runtime.status}]",
            description,
            view.spec.id,
            view.spec.kind,
            _task_timing_label(view, now=now) or "updated just now",
        ]
    )


@dataclass(slots=True)
class TaskBrowserModel:
    soul: KimoSoul
    filter_mode: TaskBrowserFilter = "all"
    message: str = ""
    message_expires_at: float | None = None
    pending_stop_task_id: str | None = None
    all_views: list[TaskView] = field(default_factory=lambda: [])
    visible_views: list[TaskView] = field(default_factory=lambda: [])

    @property
    def manager(self):
        return self.soul.runtime.background_tasks

    @property
    def config(self):
        return self.soul.runtime.config.background

    def refresh(self, selected_task_id: str | None = None) -> tuple[list[tuple[str, str]], str]:
        self.manager.reconcile()
        self.all_views = self.manager.list_tasks(limit=None)
        self.all_views.sort(key=_task_sort_key)
        return self.refilter(selected_task_id)

    def refilter(self, selected_task_id: str | None = None) -> tuple[list[tuple[str, str]], str]:
        """Recompute the visible list from ``all_views`` without touching disk."""
        if self.filter_mode == "active":
            self.visible_views = [
                view for view in self.all_views if not is_terminal_status(view.runtime.status)
            ]
        else:
            self.visible_views = list(self.all_views)

        if not self.visible_views:
            label = (
                "No active background tasks."
                if self.filter_mode == "active"
                else "No background tasks in this session."
            )
            self.pending_stop_task_id = None
            return [(_EMPTY_TASK_ID, label)], _EMPTY_TASK_ID

        values = [(view.spec.id, format_task_choice(view)) for view in self.visible_views]
        valid_ids = {task_id for task_id, _label in values}
        selected = selected_task_id if selected_task_id in valid_ids else values[0][0]

        if self.pending_stop_task_id not in valid_ids:
            self.pending_stop_task_id = None
        return values, selected

    def view_for(self, task_id: str | None) -> TaskView | None:
        if not task_id or task_id == _EMPTY_TASK_ID:
            return None
        for view in self.visible_views:
            if view.spec.id == task_id:
                return view
        return self.manager.get_task(task_id)

    def set_message(self, text: str, *, duration_s: float = _FLASH_MESSAGE_SECONDS) -> None:
        self.message = text
        self.message_expires_at = time.time() + duration_s

    def current_message(self) -> str | None:
        if not self.message:
            return None
        if self.message_expires_at is None:
            return self.message
        if time.time() > self.message_expires_at:
            self.message = ""
            self.message_expires_at = None
            return None
        return self.message

    def summary_fragments(self) -> StyleAndTextTuples:
        counts = {
            "running": 0,
            "starting": 0,
            "failed": 0,
            "completed": 0,
            "killed": 0,
            "lost": 0,
        }
        for view in self.all_views:
            counts[view.runtime.status] = counts.get(view.runtime.status, 0) + 1

        scope = "ALL" if self.filter_mode == "all" else "ACTIVE"
        return [
            ("class:header.title", " TASK BROWSER "),
            ("class:header.meta", f" filter={scope} "),
            ("class:status.running", f" {counts['running']} running "),
            ("class:status.info", f" {counts['starting']} starting "),
            (
                "class:status.info",
                f" {counts.get('created', 0) + counts.get('awaiting_approval', 0)} pending ",
            ),
            ("class:status.error", f" {counts['failed']} failed "),
            ("class:status.success", f" {counts['completed']} completed "),
            ("class:status.warning", f" {counts['killed'] + counts['lost']} interrupted "),
            ("class:header.meta", f" {len(self.all_views)} total "),
        ]

    def detail_text(self, task_id: str | None) -> str:
        view = self.view_for(task_id)
        if view is None:
            return "Select a task from the list."

        terminal_reason = "timed_out" if view.runtime.timed_out else view.runtime.status
        lines = [
            f"Task ID: {view.spec.id}",
            f"Status: {view.runtime.status}",
            f"Description: {view.spec.description}",
            f"Kind: {view.spec.kind}",
        ]
        timing = _task_timing_label(view)
        if timing:
            lines.append(f"Time: {timing}")
        if view.spec.cwd:
            lines.append(f"Cwd: {view.spec.cwd}")
        if view.spec.command:
            lines.append(f"Command: {view.spec.command}")
        if view.runtime.exit_code is not None:
            lines.append(f"Exit code: {view.runtime.exit_code}")
        if is_terminal_status(view.runtime.status):
            # A running task has no terminal reason yet; reporting its current
            # status as one reads as if the task had already ended.
            lines.append(f"Terminal reason: {terminal_reason}")
        if view.runtime.failure_reason:
            lines.append(f"Reason: {view.runtime.failure_reason}")
        return "\n".join(lines)

    def preview_text(self, task_id: str | None) -> str:
        view = self.view_for(task_id)
        if view is None:
            return "No output to preview."

        try:
            preview = self.manager.tail_output(
                view.spec.id,
                max_bytes=_PREVIEW_MAX_BYTES,
                max_lines=_PREVIEW_MAX_LINES,
            )
        except (OSError, ValueError):
            # Output disappeared between the task lookup and the read, or the
            # task record failed validation: show a placeholder instead of
            # aborting the whole render pass.
            return "[output unavailable]"
        if not preview:
            return "[no output available]"
        return preview

    def full_output(self, task_id: str | None) -> str:
        view = self.view_for(task_id)
        if view is None:
            return "[no output available]"

        path = self.manager.resolve_output_path(view.spec.id)
        try:
            total_size = path.stat().st_size
        except OSError:
            # The output file can be removed between the lookup and the stat.
            total_size = 0
        max_bytes = max(self.config.read_max_bytes * 10, _FULL_OUTPUT_MAX_BYTES)
        try:
            # Ask for one extra line so a line-cap cut is distinguishable from
            # an exact fit: tail_output() returns a string, not a line count.
            output = self.manager.tail_output(
                view.spec.id,
                max_bytes=max_bytes,
                max_lines=_FULL_OUTPUT_MAX_LINES + 1,
            )
        except (OSError, ValueError):
            return "[output unavailable]"
        lines = output.splitlines()
        lines_truncated = len(lines) > _FULL_OUTPUT_MAX_LINES
        if lines_truncated:
            output = "\n".join(lines[-_FULL_OUTPUT_MAX_LINES:])
        body = output or "[no output available]"
        if total_size > max_bytes:
            notice = f"[showing last {max_bytes} bytes of {total_size} bytes"
            if lines_truncated:
                notice += f"; limited to the last {_FULL_OUTPUT_MAX_LINES} lines"
            return f"{notice}]\n\n{body}"
        if lines_truncated:
            return f"[showing last {_FULL_OUTPUT_MAX_LINES} lines]\n\n{body}"
        return body

    def footer_fragments(self, task_id: str | None) -> StyleAndTextTuples:
        if self.pending_stop_task_id is not None:
            label = self.pending_stop_task_id
            return [
                ("class:footer.warning", f" Confirm stop {label}? "),
                ("class:footer.key", "Y"),
                ("class:footer.text", " confirm  "),
                ("class:footer.key", "N"),
                ("class:footer.text", " cancel "),
            ]

        fragments: StyleAndTextTuples = [
            ("class:footer.key", " Enter "),
            ("class:footer.text", "output  "),
            ("class:footer.key", "S"),
            ("class:footer.text", " stop  "),
            ("class:footer.key", "R"),
            ("class:footer.text", " refresh  "),
            ("class:footer.key", "Tab"),
            ("class:footer.text", " filter  "),
            ("class:footer.key", "Q"),
            ("class:footer.text", " exit "),
            ("class:footer.meta", f" auto-refresh {_AUTO_REFRESH_SECONDS:.0f}s "),
        ]
        if message := self.current_message():
            fragments.extend(
                [
                    ("class:footer.meta", " | "),
                    ("class:footer.flash", f" {message} "),
                ]
            )
        return fragments


class TaskBrowserApp:
    def __init__(self, soul: KimoSoul, *, output: Output | None = None):
        self._model = TaskBrowserModel(soul)
        self._reload_lock = asyncio.Lock()
        task_values, selected = self._model.refresh()
        self._task_list = RadioList(
            values=task_values,
            default=selected,
            show_numbers=False,
            select_on_focus=True,
            open_character="",
            select_character=">",
            close_character="",
            show_cursor=False,
            show_scrollbar=False,
            container_style="class:task-list",
            checked_style="class:task-list.checked",
        )
        self._app = self._build_app(output)

    async def run(self) -> None:
        refresher = asyncio.create_task(self._auto_refresh_loop())
        try:
            await self._app.run_async()
        finally:
            refresher.cancel()
            await asyncio.gather(refresher, return_exceptions=True)

    async def _auto_refresh_loop(self) -> None:
        """Reconcile background tasks on a timer, off the render path."""
        while True:
            await asyncio.sleep(_AUTO_REFRESH_SECONDS)
            try:
                await self._reload_views()
            except Exception as exc:
                logger.warning("Failed to refresh background task list: {error}", error=exc)

    @property
    def _selected_task_id(self) -> str | None:
        current = self._task_list.current_value
        if current == _EMPTY_TASK_ID:
            return None
        return current

    def _open_output(self, app: Application[object], task_id: str) -> None:
        app.create_background_task(self._show_output_in_terminal(task_id))

    async def _show_output_in_terminal(self, task_id: str) -> None:
        # Read the model and the output on the event loop: `render` runs in a
        # worker thread (in_executor=True), where touching the model is not safe.
        view = self._model.view_for(task_id)
        output = ""
        load_error: str | None = None
        if view is not None:
            try:
                output = self._model.full_output(task_id)
            except Exception as exc:
                load_error = str(exc) or type(exc).__name__

        def render() -> None:
            if view is None:
                console.print(f"[yellow]Task not found: {task_id}[/yellow]")
                return
            if load_error is not None:
                console.print(
                    f"[yellow]Could not read output for task {task_id}: {load_error}[/yellow]"
                )
                return
            with console.pager(styles=True):
                console.print(_build_full_output_renderable(view, output))

        try:
            await run_in_terminal(render, in_executor=True)
        except Exception as exc:
            # Surface the failure in the browser footer instead of losing the
            # background task's exception silently.
            self._model.set_message(f"Could not show output for task {task_id}: {exc}")
            self._app.invalidate()

    def _toggle_filter(self) -> None:
        self._model.filter_mode = "active" if self._model.filter_mode == "all" else "all"
        self._model.set_message(
            "Showing active tasks only."
            if self._model.filter_mode == "active"
            else "Showing all tasks."
        )
        # Filtering only changes which already-loaded tasks are visible.
        self._apply_views(*self._model.refilter(self._selected_task_id))

    def _refresh_views(self) -> None:
        self._model.set_message("Refreshed.")
        self._schedule_reload()

    def _request_stop_for_selected_task(self) -> None:
        view = self._model.view_for(self._selected_task_id)
        if view is None:
            self._model.set_message("No task selected.")
        elif is_terminal_status(view.runtime.status):
            self._model.set_message(f"Task {view.spec.id} is already {view.runtime.status}.")
        else:
            self._model.pending_stop_task_id = view.spec.id
            self._model.message = ""
            self._model.message_expires_at = None

    def _confirm_stop_request(self) -> None:
        task_id = self._model.pending_stop_task_id
        self._model.pending_stop_task_id = None
        if task_id is None:
            return
        view = self._model.view_for(task_id)
        if view is None:
            self._model.set_message(f"Task not found: {task_id}")
        elif is_terminal_status(view.runtime.status):
            self._model.set_message(f"Task {task_id} is already {view.runtime.status}.")
        else:
            self._model.manager.kill(task_id)
            self._model.set_message(f"Stop requested for task {task_id}.")
        self._schedule_reload()

    def _cancel_stop_request(self) -> None:
        self._model.pending_stop_task_id = None
        self._model.set_message("Stop cancelled.")

    def _build_app(self, output: Output | None = None) -> Application[None]:
        kb = KeyBindings()

        @Condition
        def stop_pending() -> bool:
            return self._model.pending_stop_task_id is not None

        @kb.add("q", filter=~stop_pending)
        @kb.add("escape", filter=~stop_pending)
        @kb.add("c-c")
        def _exit(event: KeyPressEvent) -> None:
            event.app.exit()

        @kb.add("tab", filter=~stop_pending)
        def _toggle_filter(event: KeyPressEvent) -> None:
            self._toggle_filter()
            event.app.invalidate()

        @kb.add("r", filter=~stop_pending)
        def _refresh(event: KeyPressEvent) -> None:
            self._refresh_views()
            event.app.invalidate()

        @kb.add("s", filter=~stop_pending)
        def _stop(event: KeyPressEvent) -> None:
            self._request_stop_for_selected_task()
            event.app.invalidate()

        @kb.add("y", filter=stop_pending)
        def _confirm_stop(event: KeyPressEvent) -> None:
            self._confirm_stop_request()
            event.app.invalidate()

        @kb.add("n", filter=stop_pending)
        @kb.add("escape", filter=stop_pending)
        def _cancel_stop(event: KeyPressEvent) -> None:
            self._cancel_stop_request()
            event.app.invalidate()

        @kb.add("enter", filter=~stop_pending, eager=True)
        @kb.add("o", filter=~stop_pending)
        def _show_output(event: KeyPressEvent) -> None:
            task_id = self._selected_task_id
            if task_id is None:
                self._model.set_message("No task selected.")
                event.app.invalidate()
                return
            self._open_output(event.app, task_id)

        # Handlers are registered via @kb.add decorators above; mark as accessed.
        _ = (_exit, _toggle_filter, _refresh, _stop, _confirm_stop, _cancel_stop, _show_output)

        body = VSplit(
            [
                Frame(
                    Box(self._task_list, padding=1),
                    title=lambda: f" Tasks [{self._model.filter_mode}] ",
                ),
                HSplit(
                    [
                        Frame(
                            Window(
                                FormattedTextControl(self._detail_fragments),
                                wrap_lines=True,
                            ),
                            title=" Detail ",
                        ),
                        Frame(
                            Window(
                                FormattedTextControl(self._preview_fragments),
                                wrap_lines=True,
                            ),
                            title=" Preview Output ",
                        ),
                    ]
                ),
            ]
        )
        footer = Window(
            FormattedTextControl(self._footer_fragments),
            height=1,
            style="class:footer",
        )
        header = Window(
            FormattedTextControl(self._header_fragments),
            height=1,
            style="class:header",
        )

        return Application(
            layout=Layout(
                HSplit(
                    [
                        header,
                        body,
                        footer,
                    ]
                ),
                focused_element=self._task_list,
            ),
            key_bindings=kb,
            full_screen=True,
            erase_when_done=True,
            style=_task_browser_style(),
            refresh_interval=_AUTO_REFRESH_SECONDS,
            output=output,
        )

    async def _reload_views(self) -> None:
        """Reconcile tasks off the event loop, then update the list in place."""
        async with self._reload_lock:
            values, selected = await asyncio.to_thread(self._model.refresh, self._selected_task_id)
            self._apply_views(values, selected)
            self._app.invalidate()

    def _schedule_reload(self) -> None:
        """Refresh after a key handler without blocking the event loop."""
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            # No running loop (e.g. a synchronous caller): the list can still
            # be re-filtered from the views already in memory.
            self._apply_views(*self._model.refilter(self._selected_task_id))
            return
        self._app.create_background_task(self._reload_views())

    def _apply_views(self, values: list[tuple[str, str]], selected: str) -> None:
        self._task_list.values = values
        self._task_list.current_value = selected
        self._task_list.current_values = [selected]
        for index, (value, _label) in enumerate(values):
            if value == selected:
                self._task_list._selected_index = index  # pyright: ignore[reportPrivateUsage]
                break

    def _header_fragments(self) -> StyleAndTextTuples:
        return self._model.summary_fragments()

    def _detail_fragments(self) -> StyleAndTextTuples:
        return [("", self._model.detail_text(self._selected_task_id))]

    def _preview_fragments(self) -> StyleAndTextTuples:
        return [("", self._model.preview_text(self._selected_task_id))]

    def _footer_fragments(self) -> StyleAndTextTuples:
        return self._model.footer_fragments(self._selected_task_id)


def _build_full_output_renderable(view: TaskView, output: str) -> Panel:
    return Panel(
        Group(
            Text(f"Task ID: {view.spec.id}", style="bold"),
            Text(f"Status: {view.runtime.status}"),
            Text(f"Description: {view.spec.description}"),
            Text(""),
            Text(output),
        ),
        title="Background Task Output",
        border_style="cyan",
    )


def _task_sort_key(view: TaskView) -> tuple[int, float]:
    if not is_terminal_status(view.runtime.status):
        return (0, view.spec.created_at)
    finished_at = view.runtime.finished_at or view.runtime.updated_at or view.spec.created_at
    return (1, -finished_at)


def _task_timing_label(view: TaskView, *, now: float | None = None) -> str | None:
    current = now if now is not None else time.time()
    if view.runtime.finished_at is not None:
        return f"finished {format_relative_time(view.runtime.finished_at)}"
    if view.runtime.started_at is not None:
        seconds = max(0, int(current - view.runtime.started_at))
        return f"running {format_duration(seconds)}"
    return f"updated {format_relative_time(view.runtime.updated_at)}"


def _task_browser_style() -> Style:
    from kimo_cli.ui.theme import get_task_browser_style

    return get_task_browser_style()
