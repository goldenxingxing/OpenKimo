"""Regression tests for OCR fixes in pkg_039."""

from __future__ import annotations

import base64
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

import pytest
from kaos.path import KaosPath
from kosong.tooling import ToolError
from pydantic import ValidationError

from kimo_cli.tools.file.plan_mode import PlanEditTarget, inspect_plan_edit_target

ANSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")


def _plain(text: str) -> str:
    return ANSI_RE.sub("", text)


# --------------------------------------------------------------------------
# C1018 — plan target compared as a KaosPath, not as a string
# --------------------------------------------------------------------------


class _WindowsLikePath(KaosPath):
    """A path whose text differs in case from the plan path, equal case-insensitively."""

    def canonical(self) -> KaosPath:  # type: ignore[override]
        return self

    def __eq__(self, other: object) -> bool:
        if isinstance(other, KaosPath):
            return str(self).lower() == str(other).lower()
        return NotImplemented

    __hash__ = KaosPath.__hash__


def test_plan_target_matches_case_insensitively(tmp_path: Path) -> None:
    plan_path = tmp_path / "plan.md"
    plan_path.write_text("plan", encoding="utf-8")

    result = inspect_plan_edit_target(
        _WindowsLikePath(str(plan_path).upper()),
        plan_mode_checker=lambda: True,
        plan_file_path_getter=lambda: plan_path,
    )

    assert isinstance(result, PlanEditTarget)
    assert result.is_plan_target


# --------------------------------------------------------------------------
# C1019 — a symlinked plan file (or symlinked ancestor) is not trusted
# --------------------------------------------------------------------------


def test_symlinked_plan_file_is_rejected(tmp_path: Path) -> None:
    real = tmp_path / "real.md"
    real.write_text("plan", encoding="utf-8")
    plan_path = tmp_path / "plan.md"
    os.symlink(real, plan_path)

    result = inspect_plan_edit_target(
        KaosPath(str(plan_path)).canonical(),
        plan_mode_checker=lambda: True,
        plan_file_path_getter=lambda: plan_path,
    )

    assert isinstance(result, ToolError)


def test_plan_file_under_symlinked_directory_is_rejected(tmp_path: Path) -> None:
    real_dir = tmp_path / "real"
    real_dir.mkdir()
    (real_dir / "plan.md").write_text("plan", encoding="utf-8")
    link_dir = tmp_path / "link"
    os.symlink(real_dir, link_dir)
    plan_path = link_dir / "plan.md"

    result = inspect_plan_edit_target(
        KaosPath(str(plan_path)).canonical(),
        plan_mode_checker=lambda: True,
        plan_file_path_getter=lambda: plan_path,
    )

    assert isinstance(result, ToolError)


def test_hard_linked_plan_file_is_rejected(tmp_path: Path) -> None:
    plan_path = tmp_path / "plan.md"
    plan_path.write_text("plan", encoding="utf-8")
    os.link(plan_path, tmp_path / "other-name.md")

    result = inspect_plan_edit_target(
        KaosPath(str(plan_path)).canonical(),
        plan_mode_checker=lambda: True,
        plan_file_path_getter=lambda: plan_path,
    )

    assert isinstance(result, ToolError)


def test_regular_plan_file_is_still_editable(tmp_path: Path) -> None:
    plan_path = tmp_path / "plan.md"
    plan_path.write_text("plan", encoding="utf-8")

    result = inspect_plan_edit_target(
        KaosPath(str(plan_path)).canonical(),
        plan_mode_checker=lambda: True,
        plan_file_path_getter=lambda: plan_path,
    )

    assert isinstance(result, PlanEditTarget)
    assert result.is_plan_target


# --------------------------------------------------------------------------
# C0162 / C1130 — btw panel: clamped width and a reserved hint row
# --------------------------------------------------------------------------


def _paragraphs(count: int = 24) -> str:
    return "\n\n".join(f"Paragraph number {i:02d} of the answer." for i in range(1, count + 1))


def test_btw_panel_lines_match_the_panel_width_on_narrow_terminals() -> None:
    from kimo_cli.ui.shell.visualize._btw_panel import _BtwModalDelegate, _visible_width

    delegate = _BtwModalDelegate(on_dismiss=lambda: None)
    delegate._question = "q?"
    delegate.set_result(_paragraphs(), None)

    lines = delegate.render_running_prompt_body(10).value.split("\n")

    widths = {_visible_width(line) for line in lines}
    assert widths == {20}


def test_btw_panel_hint_does_not_overwrite_a_content_row() -> None:
    from kimo_cli.ui.shell.visualize._btw_panel import (
        _BTW_MAX_VISIBLE_LINES,
        _BtwModalDelegate,
    )

    delegate = _BtwModalDelegate(on_dismiss=lambda: None)
    delegate._question = "q?"
    delegate.append_text(_paragraphs())

    lines = delegate.render_running_prompt_body(80).value.split("\n")

    assert len(lines) == _BTW_MAX_VISIBLE_LINES
    plain = [_plain(line) for line in lines]
    # The hint has its own row, second to last; the spinner and the newest
    # paragraph are both still on screen above it.
    assert "scroll" in plain[-2]
    assert any("⠋" in line for line in plain[:-1])
    assert any("Paragraph number 24" in line for line in plain[:-1])


# --------------------------------------------------------------------------
# C1194 / C1195 — slash command registry aliases
# --------------------------------------------------------------------------


def test_overwriting_a_command_drops_its_old_aliases() -> None:
    from kimo_cli.utils.slashcmd import SlashCommandRegistry

    registry: SlashCommandRegistry[Any] = SlashCommandRegistry()

    @registry.command(name="foo", aliases=["f"])
    def _foo(app: object, args: str) -> None:
        """First."""

    @registry.command(name="foo")
    def _foo2(app: object, args: str) -> None:
        """Second."""

    assert registry.find_command("f") is None
    cmd = registry.find_command("foo")
    assert cmd is not None and cmd.description == "Second."


def test_alias_does_not_shadow_another_commands_name() -> None:
    from kimo_cli.utils.slashcmd import SlashCommandRegistry

    registry: SlashCommandRegistry[Any] = SlashCommandRegistry()

    @registry.command(name="bar")
    def _bar(app: object, args: str) -> None:
        """Bar."""

    @registry.command(name="foo", aliases=["bar", "f"])
    def _foo(app: object, args: str) -> None:
        """Foo."""

    bar = registry.find_command("bar")
    assert bar is not None and bar.name == "bar"
    assert registry.find_command("f") is not None
    triggers = [trigger for trigger, _ in registry.iter_command_entries()]
    assert sorted(triggers) == ["bar", "f", "foo"]


# --------------------------------------------------------------------------
# C1198 — unknown cursor column breaks the line
# --------------------------------------------------------------------------


def test_ensure_new_line_breaks_when_column_is_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    from kimo_cli.utils import term

    written: list[str] = []
    monkeypatch.setattr(term.sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr(term.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(term, "_cursor_column_unix", lambda: None)
    monkeypatch.setattr(term, "_write_newline", lambda: written.append("\n"))

    term.ensure_new_line()
    assert written == ["\n"]

    monkeypatch.setattr(term, "_cursor_column_unix", lambda: 1)
    term.ensure_new_line()
    assert written == ["\n"]


# --------------------------------------------------------------------------
# C0175 / C1219 — Data URL size check
# --------------------------------------------------------------------------


def test_empty_base64_payload_is_rejected() -> None:
    from kimo_cli.web.api.branding import UpdateBrandingRequest

    with pytest.raises(ValidationError):
        UpdateBrandingRequest(logo="data:image/png;base64,\n")


def test_padding_is_not_counted_as_free_bytes() -> None:
    from kimo_cli.web.api.branding import UpdateBrandingRequest

    # Four data chars plus a huge run of '=' used to subtract past zero.
    with pytest.raises(ValidationError):
        UpdateBrandingRequest(logo="data:image/png;base64,AAAA" + "=" * 5000)

    # A size that only fits once the surplus padding is subtracted.
    payload = "A" * (600 * 1024) + "=" * (600 * 1024)
    with pytest.raises(ValidationError):
        UpdateBrandingRequest(favicon="data:image/png;base64," + payload)

    # Still accepts a normal, padded payload.
    tiny = base64.b64encode(b"\x89PNG\r\n\x1a\n").decode()
    assert UpdateBrandingRequest(logo=f"data:image/png;base64,{tiny}").logo is not None


# --------------------------------------------------------------------------
# C0176 — OAuth-configured server without a URL
# --------------------------------------------------------------------------


class _FakeRunner:
    async def restart_running_workers(self, *, reason: str, force: bool) -> Any:
        return None


def _mcp_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from kimo_cli.web.api import mcp
    from kimo_cli.web.user_auth import require_admin

    monkeypatch.setenv("KIMO_SHARE_DIR", str(tmp_path / "share"))
    monkeypatch.delenv("OPENKIMO_APP_DATA_DIR", raising=False)
    monkeypatch.delenv(mcp.ENV_ALLOW_STDIO_MCP, raising=False)
    path = tmp_path / "share" / "mcp.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"mcpServers": {"local": {"command": "npx", "auth": "oauth"}}}),
        encoding="utf-8",
    )

    app = FastAPI()
    app.include_router(mcp.router)
    app.dependency_overrides[require_admin] = lambda: {"id": "admin", "role": "admin"}
    app.state.runner = _FakeRunner()
    app.state.restrict_sensitive_apis = False
    return TestClient(app)


def test_oauth_stdio_server_without_url_does_not_point_at_mcp_auth(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kimo_cli.web.api import mcp

    client = _mcp_client(tmp_path, monkeypatch)

    async def fail_probe(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("probing a stdio server with auth=oauth must not run")

    monkeypatch.setattr(mcp, "probe_mcp_server", fail_probe)

    body = client.post("/api/admin/mcp/servers/local/test").json()

    assert body["ok"] is False
    assert "OAuth is only supported for remote servers" in body["error"]
    assert "kimo mcp auth" not in body["error"]
    assert "kimo_cli.mcp_oauth" in sys.modules
