"""Regression tests for OCR round-2 group F06."""

from __future__ import annotations

import asyncio
import io
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, Mock

import pytest
from kosong.message import Message
from kosong.tooling.empty import EmptyToolset
from pydantic import SecretStr
from rich.console import Console

import kimo_cli.utils.aioqueue as aioqueue_mod
from kimo_cli.auth.platforms import ModelInfo, Platform
from kimo_cli.cli import Reload
from kimo_cli.config import get_default_config
from kimo_cli.exception import ConfigError
from kimo_cli.soul.agent import Agent, Runtime
from kimo_cli.soul.context import Context
from kimo_cli.soul.kimosoul import KimoSoul
from kimo_cli.ui import theme as theme_mod
from kimo_cli.ui.print import Print
from kimo_cli.ui.shell import debug as debug_mod
from kimo_cli.ui.shell import image_preview as ip
from kimo_cli.ui.shell import placeholders as ph_mod
from kimo_cli.ui.shell import setup as setup_mod
from kimo_cli.ui.shell import slash as shell_slash
from kimo_cli.wire.types import TextPart, ThinkPart

# ---------------------------------------------------------------------------
# R157 / R158: Print.run stdin offload + CancelledError propagation
# ---------------------------------------------------------------------------


def _make_print(tmp_path: Path, soul: Any = None, input_format: str = "text") -> Print:
    if soul is None:
        soul = SimpleNamespace(runtime=None)
    return Print(
        soul=soul,
        input_format=input_format,  # type: ignore[arg-type]
        output_format="text",
        context_file=tmp_path / "context.json",
    )


async def test_r157_stdin_read_offloaded_to_thread(tmp_path: Path, monkeypatch):
    main_tid = threading.get_ident()
    read_tids: list[int] = []

    class FakeStdin:
        def isatty(self) -> bool:
            return False

        def read(self) -> str:
            read_tids.append(threading.get_ident())
            return "  hello from pipe  "

    monkeypatch.setattr(sys, "stdin", FakeStdin())
    remove_sigint = Mock()
    monkeypatch.setattr("kimo_cli.ui.print.install_sigint_handler", lambda *a, **kw: remove_sigint)
    run_soul = AsyncMock()
    monkeypatch.setattr("kimo_cli.ui.print.run_soul", run_soul)

    p = _make_print(tmp_path)
    code = await p.run(command=None)
    assert code == 0
    assert read_tids and read_tids[0] != main_tid
    assert run_soul.call_args.args[1] == "hello from pipe"
    remove_sigint.assert_called_once()


async def test_r157_stdin_read_error_still_removes_sigint(tmp_path: Path, monkeypatch):
    class FailingStdin:
        def isatty(self) -> bool:
            return False

        def read(self) -> str:
            raise OSError("pipe broken")

    monkeypatch.setattr(sys, "stdin", FailingStdin())
    remove_sigint = Mock()
    monkeypatch.setattr("kimo_cli.ui.print.install_sigint_handler", lambda *a, **kw: remove_sigint)

    p = _make_print(tmp_path)
    with pytest.raises(OSError, match="pipe broken"):
        await p.run(command=None)
    remove_sigint.assert_called_once()


async def test_r158_cancelled_error_no_unknown_error_banner(tmp_path: Path, monkeypatch):
    async def _cancel(*args: Any, **kwargs: Any) -> None:
        raise asyncio.CancelledError

    monkeypatch.setattr("kimo_cli.ui.print.run_soul", _cancel)
    rich_print = Mock()
    monkeypatch.setattr("kimo_cli.ui.print.print", rich_print)
    monkeypatch.setattr("kimo_cli.ui.print.logger.exception", Mock())

    p = _make_print(tmp_path)
    with pytest.raises(asyncio.CancelledError):
        await p.run(command="hello")
    for call in rich_print.call_args_list:
        assert "Unknown error" not in str(call.args[0])


# ---------------------------------------------------------------------------
# R180 / R181: pre-3.13 aioqueue compatibility and sentinel cleanup
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def pre313_aioqueue():
    src_path = Path(aioqueue_mod.__file__).resolve()
    source = src_path.read_text(encoding="utf-8")
    ns: dict[str, Any] = {"__name__": "kimo_cli.utils._aioqueue_pre313_test"}
    orig_vi = sys.version_info
    sys.version_info = (3, 12, 0, "final", 0)  # type: ignore[assignment]
    try:
        exec(compile(source, str(src_path), "exec"), ns)
    finally:
        sys.version_info = orig_vi  # type: ignore[assignment]
    return SimpleNamespace(Queue=ns["Queue"], QueueShutDown=ns["QueueShutDown"])


async def test_r180_pre313_queue_accepts_maxsize(pre313_aioqueue):
    Q = pre313_aioqueue.Queue
    ShutDown = pre313_aioqueue.QueueShutDown

    q = Q(maxsize=2)
    assert q.maxsize == 2
    q.put_nowait("x")
    q.put_nowait("y")
    q.shutdown()  # QueueFull inside _enqueue_shutdown is handled
    assert await q.get() == "x"
    assert await q.get() == "y"
    with pytest.raises(ShutDown):
        await q.get()


async def test_r180_pre313_bounded_sentinel_requeue_wakes_all_getters(pre313_aioqueue):
    Q = pre313_aioqueue.Queue
    ShutDown = pre313_aioqueue.QueueShutDown

    q = Q(maxsize=1)

    async def _get_or_shutdown():
        try:
            return await q.get()
        except ShutDown:
            return "shutdown"

    tasks = [asyncio.create_task(_get_or_shutdown()) for _ in range(4)]
    await asyncio.sleep(0)
    q.shutdown()
    results = await asyncio.wait_for(asyncio.gather(*tasks), timeout=2)
    assert results == ["shutdown"] * 4
    assert q.empty() and q.qsize() == 0


async def test_r181_pre313_no_stranded_sentinels_after_woken_getters(pre313_aioqueue):
    Q = pre313_aioqueue.Queue
    ShutDown = pre313_aioqueue.QueueShutDown

    q = Q()
    t1 = asyncio.create_task(q.get())
    t2 = asyncio.create_task(q.get())
    await asyncio.sleep(0)
    # put_nowait wakes both getters and empties _getters before shutdown().
    q.put_nowait("a")
    q.put_nowait("b")
    q.shutdown()

    assert await asyncio.wait_for(t1, timeout=1) == "a"
    assert await asyncio.wait_for(t2, timeout=1) == "b"
    assert q.qsize() == 0
    assert q.empty()
    with pytest.raises(ShutDown):
        q.get_nowait()
    with pytest.raises(ShutDown):
        await q.get()


# ---------------------------------------------------------------------------
# R160: debug.py Rich markup escaping
# ---------------------------------------------------------------------------


def _render_text(renderable: Any) -> str:
    buf = io.StringIO()
    console = Console(file=buf, width=200, force_terminal=False)
    console.print(renderable)
    return buf.getvalue()


def test_r160_debug_panels_handle_bracket_markup_literally():
    think_panel = debug_mod._format_content_part(ThinkPart(think="thinking about [/] and [red]"))
    think_out = _render_text(think_panel)
    assert "[/]" in think_out
    assert "[red]" in think_out

    sys_panel = debug_mod._format_content_part(TextPart(text="<system>hi [/] there</system>"))
    sys_out = _render_text(sys_panel)
    assert "[/]" in sys_out


def test_r160_debug_message_title_escapes_name_and_tool_call_id():
    msg = Message(
        role="tool",
        name="tool[/]name",
        tool_call_id="call[/]id",
        content=[TextPart(text="ok")],
    )
    panel = debug_mod._format_message(msg, 0)
    out = _render_text(panel)
    assert "tool[/]name" in out
    assert "call[/]id" in out


# ---------------------------------------------------------------------------
# R161: image_preview mintty detection
# ---------------------------------------------------------------------------


def test_r161_mintty_detects_iterm2_protocol():
    assert ip.detect_protocol({"TERM_PROGRAM": "mintty"}) == "iterm2"
    assert ip.supports_images({"TERM_PROGRAM": "mintty", "TERM": "xterm-256color"}) is True
    # Plain Cygwin without TERM_PROGRAM should still not be misdetected.
    assert ip.detect_protocol({"TERM": "cygwin"}) is None


# ---------------------------------------------------------------------------
# R165: pasted text placeholder bounded LRU cache
# ---------------------------------------------------------------------------


def test_r165_pasted_text_entries_bounded_lru():
    handler = ph_mod.PastedTextPlaceholderHandler()
    tokens = [handler.create_placeholder(f"pasted {i}\n" * 20) for i in range(150)]
    assert len(handler._entries) == 128
    assert 1 not in handler._entries
    assert 22 not in handler._entries
    assert 23 in handler._entries and 150 in handler._entries

    # Accessing an old surviving entry refreshes it in LRU order.
    assert handler.entry_for_id(24) is not None
    handler.create_placeholder("another\n" * 20)
    assert 24 in handler._entries
    assert 23 not in handler._entries

    # Recent tokens still resolve fully.
    match = handler.find_next(tokens[-1])
    assert match is not None
    expanded = handler.expand_text(match)
    assert expanded is not None and expanded.startswith("pasted 149\n")


# ---------------------------------------------------------------------------
# R167: setup_platform handles config load/save errors gracefully
# ---------------------------------------------------------------------------


def _setup_result() -> setup_mod._SetupResult:
    platform = Platform(id="testplat", name="TestPlat", base_url="https://api.example.com")
    model = ModelInfo(
        id="m1",
        context_length=8192,
        supports_reasoning=False,
        supports_image_in=False,
        supports_video_in=False,
    )
    return setup_mod._SetupResult(
        platform=platform,
        api_key=SecretStr("sk-test-key"),
        selected_model=model,
        models=[model],
        thinking=False,
    )


@pytest.mark.parametrize("exc", [ConfigError("corrupt config"), OSError("disk full")])
async def test_r167_setup_platform_returns_false_on_config_error(exc, monkeypatch):
    monkeypatch.setattr(setup_mod, "_setup_platform", AsyncMock(return_value=_setup_result()))
    monkeypatch.setattr(setup_mod, "load_config", Mock(side_effect=exc))
    print_mock = Mock()
    monkeypatch.setattr(setup_mod.console, "print", print_mock)

    ok = await setup_mod.setup_platform(_setup_result().platform)
    assert ok is False
    assert any("Failed to save config" in str(c.args[0]) for c in print_mock.call_args_list)
    assert not any("Setup complete" in str(c.args[0]) for c in print_mock.call_args_list)


# ---------------------------------------------------------------------------
# R168: /theme reverts custom theme and reloads even when base matches arg
# ---------------------------------------------------------------------------


@pytest.fixture
def _reset_theme_state():
    theme_mod.clear_custom_theme()
    theme_mod.set_active_theme("dark")
    yield
    theme_mod.clear_custom_theme()
    theme_mod.set_active_theme("dark")


def _make_theme_shell_app(runtime: Runtime, tmp_path: Path, monkeypatch) -> SimpleNamespace:
    runtime.config.source_file = (tmp_path / "config.toml").resolve()
    agent = Agent(
        name="Test Agent",
        system_prompt="Test system prompt.",
        toolset=EmptyToolset(),
        runtime=runtime,
    )
    soul = KimoSoul(agent, context=Context(file_backend=tmp_path / "history.jsonl"))
    monkeypatch.setattr(shell_slash, "load_config", Mock(return_value=get_default_config()))
    monkeypatch.setattr(shell_slash, "save_config", Mock())
    return SimpleNamespace(soul=soul)


@pytest.mark.usefixtures("_reset_theme_state")
def test_r168_theme_dark_with_active_custom_reloads(runtime: Runtime, tmp_path: Path, monkeypatch):
    app = _make_theme_shell_app(runtime, tmp_path, monkeypatch)
    theme_mod.set_custom_theme(
        theme_mod.CustomTheme(
            name="custom-dark", base="dark", prompt={"bottom-toolbar": "fg:#123456"}
        )
    )

    with pytest.raises(Reload) as exc_info:
        shell_slash.theme(cast(Any, app), "dark")

    assert theme_mod.get_custom_theme() is None
    assert exc_info.value.session_id == app.soul.runtime.session.id


@pytest.mark.usefixtures("_reset_theme_state")
def test_r168_theme_same_without_custom_still_short_circuits(
    runtime: Runtime, tmp_path: Path, monkeypatch
):
    app = _make_theme_shell_app(runtime, tmp_path, monkeypatch)
    print_mock = Mock()
    monkeypatch.setattr(shell_slash.console, "print", print_mock)

    shell_slash.theme(cast(Any, app), "dark")
    assert "Already using" in str(print_mock.call_args.args[0])
    assert theme_mod.get_custom_theme() is None
