from __future__ import annotations

import asyncio
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, contextmanager
from typing import Any, cast

import pytest

from kimo_cli.tools.display import DisplayBlock
from kimo_cli.ui.shell.visualize import _approval_panel as approval_mod
from kimo_cli.ui.shell.visualize import _live_view as live_view_mod
from kimo_cli.ui.shell.visualize._approval_panel import (
    ApprovalRequestPanel,
    show_approval_in_pager,
)
from kimo_cli.ui.shell.visualize._live_view import _LiveView
from kimo_cli.utils.aioqueue import QueueShutDown
from kimo_cli.utils.changelog import CHANGELOG, parse_changelog
from kimo_cli.utils.sensitive import sensitive_file_warning
from kimo_cli.utils.subprocess_env import get_clean_env
from kimo_cli.wire.types import ApprovalRequest, ShellDisplayBlock, StatusUpdate


class _CustomBlock(DisplayBlock):
    type: str = "custom"
    text: str = "CUSTOM_APPROVAL_DETAIL"


class _FakePagerConsole:
    def __init__(self) -> None:
        self.printed: list[str] = []

    @contextmanager
    def screen(self):
        yield

    @contextmanager
    def pager(self, styles: bool = True):
        yield

    def print(self, *args: Any, **kwargs: Any) -> None:
        for arg in args:
            self.printed.append(getattr(arg, "plain", str(arg)))

    def __call__(self) -> None:
        pass


def test_pager_renders_custom_block_alongside_known_blocks(monkeypatch):
    fake_console = _FakePagerConsole()
    monkeypatch.setattr(approval_mod, "console", fake_console)
    req = ApprovalRequest(
        id="r1",
        tool_call_id="t1",
        sender="Shell",
        action="run",
        description="",
        display=[
            ShellDisplayBlock(language="bash", command="echo hello"),
            _CustomBlock(text="CUSTOM_APPROVAL_DETAIL"),
        ],
    )
    panel = ApprovalRequestPanel(req)
    show_approval_in_pager(panel)
    assert any("CUSTOM_APPROVAL_DETAIL" in text for text in fake_console.printed)


@pytest.mark.asyncio
async def test_visualize_loop_cleans_up_on_dispatch_exception(monkeypatch):
    class _FakeLive:
        def __init__(self, *args, **kwargs) -> None:
            pass

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb) -> bool:
            return False

        def update(self, renderable, refresh: bool = True) -> None:
            pass

        def stop(self) -> None:
            pass

        def start(self) -> None:
            pass

    @asynccontextmanager
    async def _no_keyboard_listener(*args, **kwargs) -> AsyncIterator[None]:
        yield

    class _Wire:
        async def receive(self):
            return StatusUpdate()

    monkeypatch.setattr(live_view_mod, "Live", _FakeLive)
    monkeypatch.setattr(live_view_mod, "_keyboard_listener", _no_keyboard_listener)

    before_tasks = set(asyncio.all_tasks())
    view = _LiveView(StatusUpdate())

    def _boom(msg) -> None:
        raise RuntimeError("dispatch failed")

    monkeypatch.setattr(view, "dispatch_wire_message", _boom)
    with pytest.raises(RuntimeError, match="dispatch failed"):
        await view.visualize_loop(cast(Any, _Wire()))

    await asyncio.sleep(0)
    leaked = [t for t in asyncio.all_tasks() if t not in before_tasks and not t.done()]
    assert not leaked

    with pytest.raises(QueueShutDown):
        view._external_messages.put_nowait(StatusUpdate())


def test_changelog_joins_wrapped_continuation_lines():
    md = """## [v1.0.0] - 2026-01-01

### Fixed

- **First line of bullet** that wraps onto
  a second indented line and keeps going.
  - Sub bullet item that also wraps
    across lines.
- Bullet with code block:

  ```
  echo should_not_be_in_bullet
  ```

  Tail line after code block.
"""
    parsed = parse_changelog(md)
    entries = parsed["v1.0.0"].entries
    assert entries[0] == (
        "**First line of bullet** that wraps onto a second indented line and keeps going."
    )
    assert entries[1] == "Sub bullet item that also wraps across lines."
    assert "echo should_not_be_in_bullet" not in " ".join(entries)
    assert any("Tail line after code block." in e for e in entries)
    assert "worker 重启时才会生效" in " ".join(CHANGELOG["v0.2.0"].entries)


def test_sensitive_warning_counts_unique_paths_not_basenames():
    warning = sensitive_file_warning(["/a/.env", "/b/.env", "/a/.env"])
    assert "Skipped 2 sensitive file(s)" in warning

    many = [f"/dir{i}/.env" for i in range(7)]
    warning_many = sensitive_file_warning(many)
    assert "Skipped 7 sensitive file(s)" in warning_many
    assert "7 files total" in warning_many


def test_clean_env_preserves_user_ld_preload_on_linux_frozen(monkeypatch):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "platform", "linux")
    base = {
        "LD_PRELOAD": "/usr/lib/user-interposer.so",
        "LD_LIBRARY_PATH": "/bundled/lib",
    }
    cleaned = get_clean_env(base)
    assert cleaned["LD_PRELOAD"] == "/usr/lib/user-interposer.so"
    assert "LD_LIBRARY_PATH" not in cleaned

    restored = get_clean_env(
        {
            "LD_PRELOAD": "/usr/lib/user-interposer.so",
            "LD_LIBRARY_PATH": "/bundled/lib",
            "LD_LIBRARY_PATH_ORIG": "/usr/lib",
        }
    )
    assert restored["LD_LIBRARY_PATH"] == "/usr/lib"
    assert restored["LD_PRELOAD"] == "/usr/lib/user-interposer.so"
