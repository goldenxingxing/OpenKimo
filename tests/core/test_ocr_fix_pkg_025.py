"""Regression tests for OCR fix package pkg_025.

Covers: config bounds/round-trip/secret redaction, telemetry spool robustness,
export symlink/collision handling, plan-file read errors, shell sentinel bytes,
shell cwd capture and detached-child pipe handling.
"""

from __future__ import annotations

import asyncio
import json
import os
import shlex
import sys
import time
import zipfile
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from kaos.path import KaosPath
from kosong.message import Message
from typer.testing import CliRunner

from kimo_cli.tools.shell import Params, Shell

# ---------------------------------------------------------------------------
# config: C0088 / C0089 / C0820 / C0821
# ---------------------------------------------------------------------------


def test_background_config_rejects_kill_below_warn() -> None:
    from kimo_cli.config import BackgroundConfig

    with pytest.raises(ValueError, match="worker_stall_kill_s"):
        BackgroundConfig(worker_stall_warn_s=60.0, worker_stall_kill_s=30.0)
    with pytest.raises(ValueError, match="agent_stall_kill_s"):
        BackgroundConfig(agent_stall_warn_s=300.0, agent_stall_kill_s=100.0)
    # The defaults stay valid.
    assert BackgroundConfig().worker_stall_kill_s > BackgroundConfig().worker_stall_warn_s


def test_mcp_tool_call_timeout_must_be_positive() -> None:
    from kimo_cli.config import MCPClientConfig

    with pytest.raises(ValueError):
        MCPClientConfig(tool_call_timeout_ms=0)
    with pytest.raises(ValueError):
        MCPClientConfig(tool_call_timeout_ms=-5)
    assert MCPClientConfig().tool_call_timeout_ms == 60000


def test_step_timeout_zero_means_disabled_and_survives_json_save(tmp_path: Path) -> None:
    from kimo_cli.config import LoopControl, load_config, save_config

    assert LoopControl(step_timeout_s=0).step_timeout_s is None
    assert LoopControl(step_timeout_s=None).step_timeout_s is None
    with pytest.raises(ValueError):
        LoopControl(step_timeout_s=-1)

    config_file = tmp_path / "config.json"
    config_file.write_text('{"loop_control": {"step_timeout_s": null}}', encoding="utf-8")
    config = load_config(config_file)
    assert config.loop_control.step_timeout_s is None
    save_config(config, config_file)
    assert load_config(config_file).loop_control.step_timeout_s is None


def test_config_error_does_not_echo_secret_input(tmp_path: Path) -> None:
    from kimo_cli.config import load_config
    from kimo_cli.exception import ConfigError

    secret = "sk-verysecret0123456789"
    config_file = tmp_path / "config.json"
    config_file.write_text(
        json.dumps(
            {
                "providers": {
                    "p": {
                        "type": "openai",
                        "base_url": "u",
                        "api_key": 12345678901234567890,
                        "custom_headers": secret,
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ConfigError) as excinfo:
        load_config(config_file)
    assert secret not in str(excinfo.value)
    assert "12345678901234567890" not in str(excinfo.value)
    assert excinfo.value.__cause__ is None


# ---------------------------------------------------------------------------
# telemetry: C0127 / C0981 / C0982 / C2035
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_retry_skips_bad_lines_and_sends_valid_ones(tmp_path: Path) -> None:
    from kimo_cli.telemetry.transport import AsyncTransport

    spool = tmp_path / "failed_mixed.jsonl"
    spool.write_text('{"event":"ok","timestamp":1.0}\nnull\n{"event":"trunc', encoding="utf-8")
    transport = AsyncTransport(endpoint="https://mock.test/events")

    with (
        patch("kimo_cli.telemetry.transport._telemetry_dir", return_value=tmp_path),
        patch.object(transport, "_send_http", new_callable=AsyncMock) as mock_send,
    ):
        await transport.retry_disk_events()
    mock_send.assert_called_once()
    assert [e["event"] for e in mock_send.call_args[0][0]["events"]] == ["kfc_ok"]
    assert not spool.exists()


@pytest.mark.asyncio
async def test_retry_deletes_file_with_bad_encoding(tmp_path: Path) -> None:
    from kimo_cli.telemetry.transport import AsyncTransport

    spool = tmp_path / "failed_badenc.jsonl"
    spool.write_bytes(b"\xff\xfe{\n")
    transport = AsyncTransport(endpoint="https://mock.test/events")

    with (
        patch("kimo_cli.telemetry.transport._telemetry_dir", return_value=tmp_path),
        patch.object(transport, "_send_http", new_callable=AsyncMock) as mock_send,
    ):
        await transport.retry_disk_events()
    mock_send.assert_not_called()
    assert not spool.exists()


@pytest.mark.asyncio
async def test_unlink_failure_does_not_abort_retry_loop(tmp_path: Path) -> None:
    from kimo_cli.telemetry.transport import AsyncTransport

    first = tmp_path / "failed_a.jsonl"
    second = tmp_path / "failed_b.jsonl"
    first.write_text('{"event":"a","timestamp":1.0}\n', encoding="utf-8")
    second.write_text('{"event":"b","timestamp":1.0}\n', encoding="utf-8")
    transport = AsyncTransport(endpoint="https://mock.test/events")

    real_unlink = Path.unlink

    def flaky_unlink(self: Path, *args: object, **kwargs: object) -> None:
        if self == first:
            raise OSError("locked")
        real_unlink(self, *args, **kwargs)

    with (
        patch("kimo_cli.telemetry.transport._telemetry_dir", return_value=tmp_path),
        patch.object(transport, "_send_http", new_callable=AsyncMock) as mock_send,
        patch.object(Path, "unlink", flaky_unlink),
    ):
        await transport.retry_disk_events()
    assert mock_send.call_count == 2
    assert not second.exists()


def test_save_to_disk_is_atomic(tmp_path: Path) -> None:
    from kimo_cli.telemetry.transport import AsyncTransport

    transport = AsyncTransport(endpoint="https://mock.test/events")
    with patch("kimo_cli.telemetry.transport._telemetry_dir", return_value=tmp_path):
        transport.save_to_disk([{"event": "x", "timestamp": 1.0}])
    names = sorted(p.name for p in tmp_path.iterdir())
    assert len(names) == 1
    assert names[0].startswith("failed_") and names[0].endswith(".jsonl")
    assert not list(tmp_path.glob("*.part"))
    if os.name != "nt":
        assert (tmp_path / names[0]).stat().st_mode & 0o777 == 0o600


# ---------------------------------------------------------------------------
# export: C0806 / C0807 / C0809
# ---------------------------------------------------------------------------


@pytest.fixture
def _share_dir(monkeypatch, tmp_path: Path) -> Path:
    share_dir = tmp_path / "share"
    share_dir.mkdir()

    def _get() -> Path:
        share_dir.mkdir(parents=True, exist_ok=True)
        return share_dir

    monkeypatch.setattr("kimo_cli.share.get_share_dir", _get)
    monkeypatch.setattr("kimo_cli.metadata.get_share_dir", _get)
    return share_dir


def test_export_skips_symlinks_and_dedupes_manifest(_share_dir: Path, tmp_path: Path) -> None:
    from kimo_cli.cli import cli
    from kimo_cli.session import Session

    work = tmp_path / "work"
    work.mkdir()
    outside = tmp_path / "secret.txt"
    outside.write_text("do not ship me", encoding="utf-8")
    session = asyncio.run(Session.create(KaosPath.unsafe_from_local_path(work)))
    (session.dir / "context.jsonl").write_text(
        Message(role="user", content=[]).model_dump_json() + "\n", encoding="utf-8"
    )
    # A session file named manifest.json (as left behind by a re-import) and a
    # symlink pointing outside the session directory.
    (session.dir / "manifest.json").write_text('{"stale": true}', encoding="utf-8")
    link = session.dir / "leak.txt"
    try:
        link.symlink_to(outside)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable")
    output = tmp_path / "out.zip"

    result = CliRunner().invoke(
        cli, ["--work-dir", str(work), "export", session.id, "--output", str(output)]
    )
    assert result.exit_code == 0, result.output
    assert "skipped symlink entry: leak.txt" in result.output
    with zipfile.ZipFile(output) as zf:
        names = zf.namelist()
        assert len(names) == len(set(names))
        assert "leak.txt" not in names
        assert "manifest.json" in names
        assert "manifest-1.json" in names
        assert json.loads(zf.read("manifest.json")) != {"stale": True}
        assert b"do not ship me" not in b"".join(zf.read(n) for n in names)


# ---------------------------------------------------------------------------
# plan: C1045 / C2050
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_exit_plan_mode_reports_unreadable_plan_file(tmp_path: Path) -> None:
    from kimo_cli.tools.plan import ExitPlanMode

    tool = ExitPlanMode()

    async def toggle() -> bool:
        return False

    # A directory where the plan file should be -> OSError (IsADirectoryError).
    tool.bind(toggle, lambda: tmp_path, lambda: True, lambda: False)
    result = await tool(tool.params())
    assert result.is_error
    assert "No plan file found" not in result.message


@pytest.mark.asyncio
async def test_deactivate_plan_mode_is_idempotent_set_not_toggle(tmp_path: Path) -> None:
    from kimo_cli.tools.plan import ExitPlanMode

    tool = ExitPlanMode()
    plan_file = tmp_path / "plan.md"
    plan_file.write_text("plan body", encoding="utf-8")

    class _Soul:
        def __init__(self) -> None:
            self.plan_mode = True
            self.set_calls: list[bool] = []

        async def toggle_plan_mode(self) -> bool:
            self.plan_mode = not self.plan_mode
            return self.plan_mode

        def set_plan_mode_from_manual(self, enabled: bool) -> bool:
            self.set_calls.append(enabled)
            self.plan_mode = enabled
            return enabled

    soul = _Soul()
    tool.bind(soul.toggle_plan_mode, lambda: plan_file, lambda: True, lambda: True)
    # bind() derived the explicit setter from the bound toggle method.
    assert tool._set_plan_mode_callback is not None
    soul.plan_mode = False  # turned off externally while the dialog was open
    await tool._deactivate_plan_mode()
    assert soul.set_calls == [False]
    assert soul.plan_mode is False


# ---------------------------------------------------------------------------
# shell: C1050 / C1053 / C1054
# ---------------------------------------------------------------------------


def test_extract_cwd_sentinel_keeps_raw_bytes(shell_tool) -> None:
    sentinel = shell_tool._new_cwd_sentinel()
    body = "中文".encode()
    raw = body + b"\n" + sentinel.encode() + b"/tmp/x\n"
    clean, cwd = Shell._extract_cwd_sentinel(raw, sentinel)
    assert clean == body
    assert cwd == "/tmp/x"


def test_windows_sh_shell_does_not_use_cygpath(shell_tool) -> None:
    shell_tool._on_windows = True
    shell_tool._shell_name = "sh"
    sentinel = shell_tool._new_cwd_sentinel()
    wrapped = shell_tool._wrap_with_cwd_capture("pwd", sentinel)
    assert "cygpath" not in wrapped
    assert '"$PWD"' in wrapped


@pytest.mark.asyncio
async def test_shell_multibyte_char_across_tail_boundary(shell_tool) -> None:
    sentinel = shell_tool._new_cwd_sentinel()
    tail_bytes = len(f"\n{sentinel}/tmp/x\n".encode())
    for delta in (-2, -1, 0, 1, 2):
        pad = 16 * 1024 - tail_bytes - 2 + delta
        code = (
            f"import sys; n = {pad}; sys.stdout.write("
            "('x' * 79 + chr(10)) * (n // 80) + 'x' * (n % 80) + '中')"
        )
        cmd = f"{shlex.quote(sys.executable)} -c {shlex.quote(code)}"
        result = await shell_tool(Params(command=cmd, timeout=20))
        assert not result.is_error, result.message
        assert "\ufffd" not in result.output
        assert "中" in result.output


@pytest.mark.asyncio
async def test_shell_does_not_timeout_on_detached_background_child(shell_tool) -> None:
    started = time.monotonic()
    result = await shell_tool(Params(command="sleep 5 & echo done", timeout=3))
    elapsed = time.monotonic() - started
    assert not result.is_error, result.message
    assert "done" in result.output
    assert elapsed < 3.0
