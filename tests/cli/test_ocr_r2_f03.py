"""Regression tests for F03 round-2 fixes (export session id / encoding, mcp add)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from kaos.path import KaosPath
from typer.testing import CliRunner

from kimo_cli.cli import cli
from kimo_cli.cli import mcp as mcp_module
from kimo_cli.cli.export import _session_time_range


@pytest.fixture
def isolated_share(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    share = tmp_path / "share"
    share.mkdir()
    monkeypatch.setattr("kimo_cli.share.get_share_dir", lambda: share)
    monkeypatch.setattr("kimo_cli.metadata.get_share_dir", lambda: share)
    return share


def _work_dir(tmp_path: Path) -> KaosPath:
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    return KaosPath.unsafe_from_local_path(work)


@pytest.mark.parametrize("session_id", ["a.b", "abc def", "x" * 200])
def test_export_invalid_canonical_session_id_fails_cleanly(
    isolated_share: Path, tmp_path: Path, session_id: str
) -> None:
    work_dir = _work_dir(tmp_path)
    result = CliRunner().invoke(
        cli,
        ["--work-dir", str(work_dir), "export", session_id, "-o", str(tmp_path / "out.zip")],
    )
    assert result.exit_code == 1
    assert result.exception is None or isinstance(result.exception, SystemExit)
    assert f"session '{session_id}' not found" in result.output
    assert not (tmp_path / "out.zip").exists()


def test_find_session_by_id_falls_back_to_global_scan_for_dotted_id(
    isolated_share: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Verify that a ValueError from Session.find falls back to the global scan.
    from kimo_cli.cli import export as export_module

    session_dir = isolated_share / "sessions" / "hash" / "a.b"
    session_dir.mkdir(parents=True)
    (session_dir / "context.jsonl").write_text("{}\n", encoding="utf-8")

    async def _fake_find(_wd: KaosPath, _sid: str) -> object:
        raise ValueError("Invalid session id")

    monkeypatch.setattr(export_module, "_find_session_in_work_dir", _fake_find)
    assert export_module._find_session_by_id("a.b", work_dir=_work_dir(tmp_path)) == session_dir


def test_session_time_range_tolerates_non_utf8_bytes(isolated_share: Path) -> None:
    session_dir = isolated_share / "sess"
    session_dir.mkdir()
    wire = session_dir / "wire.jsonl"
    valid1 = json.dumps(
        {
            "type": "metadata",
            "protocol_version": 1,
            "created_at": 1_700_000_000.0,
        }
    ).encode()
    turn = json.dumps(
        {
            "timestamp": 1_700_000_010.0,
            "message": {
                "type": "TurnBegin",
                "payload": {"user_input": [{"type": "text", "text": "hi"}]},
            },
        }
    ).encode()
    wire.write_bytes(valid1 + b"\n" + b"\xff\xfe broken utf8\n" + turn + b"\n")

    start, end = _session_time_range(session_dir)
    assert start is not None and end is not None
    assert start <= end


def test_mcp_add_rejects_blank_stdio_command_and_blank_or_bad_http_url(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    share = tmp_path / "share"
    share.mkdir()
    monkeypatch.setattr("kimo_cli.mcp_store.get_share_dir", lambda: share)

    runner = CliRunner()
    for args in (
        ["mcp", "add", "badstdio", "--transport", "stdio", "--", ""],
        ["mcp", "add", "badstdio", "--transport", "stdio", "--", "   "],
        ["mcp", "add", "badhttp", "--transport", "http", ""],
        ["mcp", "add", "badhttp", "--transport", "http", "   "],
        ["mcp", "add", "badhttp", "--transport", "http", "not-a-url"],
    ):
        result = runner.invoke(cli, args)
        assert result.exit_code == 1, args
        assert result.exception is None or isinstance(result.exception, SystemExit)

    assert not (share / "mcp.json").exists()

    ok_stdio = runner.invoke(
        cli, ["mcp", "add", "okstdio", "--transport", "stdio", "--", "npx", "srv"]
    )
    assert ok_stdio.exit_code == 0, ok_stdio.output
    ok_http = runner.invoke(
        cli, ["mcp", "add", "okhttp", "--transport", "http", "https://example.com/mcp"]
    )
    assert ok_http.exit_code == 0, ok_http.output

    saved = json.loads((share / "mcp.json").read_text(encoding="utf-8"))
    assert saved["mcpServers"]["okstdio"]["command"] == "npx"
    assert saved["mcpServers"]["okhttp"]["url"] == "https://example.com/mcp"
    assert mcp_module._load_mcp_config()["mcpServers"]["okhttp"]["transport"] == "http"
