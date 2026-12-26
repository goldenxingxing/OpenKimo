"""Regression tests for OCR fix package pkg_034 (evolution CLI items).

Covers: C0091, C0092, C0093, C0094, C0832.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from typer.testing import CliRunner

from kimo_cli.evolution import library
from kimo_cli.evolution import verify as verify_mod
from kimo_cli.evolution.cli import cli


@pytest.fixture
def share(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("KIMO_SHARE_DIR", str(tmp_path))
    (tmp_path / "config.toml").write_text("default_self_evolve = true\n", encoding="utf-8")
    return tmp_path


@pytest.fixture
def runner() -> CliRunner:
    return CliRunner()


def test_c0091_verify_reports_permission_error_cleanly(
    share: Path, runner: CliRunner, monkeypatch: pytest.MonkeyPatch
):
    async def boom(*args, **kwargs):
        raise PermissionError("disk said no")

    monkeypatch.setattr(verify_mod, "verify", boom)
    result = runner.invoke(cli, ["verify", "--proposal", "prop1"])
    assert result.exit_code == 1
    assert "Verify failed: disk said no" in result.output


def test_c0092_adopt_reports_permission_error_cleanly(
    share: Path, runner: CliRunner, monkeypatch: pytest.MonkeyPatch
):
    p = share / "evolution" / "proposals" / "prop1"
    p.mkdir(parents=True)
    library.save_meta(p, {"id": "prop1", "status": "proposed"})

    def boom(*args, **kwargs):
        raise PermissionError("read-only fs")

    monkeypatch.setattr(library, "adopt_proposal", boom)
    result = runner.invoke(cli, ["adopt", "--proposal", "prop1", "--force"])
    assert result.exit_code == 1
    assert "Adopt failed: read-only fs" in result.output


def test_c0093_verify_limit_must_be_positive(share: Path, runner: CliRunner):
    result = runner.invoke(cli, ["verify", "--proposal", "prop1", "--limit", "0"])
    assert result.exit_code == 2
    plain = re.sub(r"\x1b\[[0-9;]*m", "", result.output)
    assert "--limit" in plain


def test_c0094_status_top_must_be_positive(share: Path, runner: CliRunner):
    result = runner.invoke(cli, ["status", "--top", "-5"])
    assert result.exit_code == 2
    plain = re.sub(r"\x1b\[[0-9;]*m", "", result.output)
    assert "--top" in plain


@pytest.mark.parametrize("bad_id", [".", "..", "sub/dir", "a\\b", ""])
def test_c0832_adopt_rejects_non_segment_proposal_id(share: Path, runner: CliRunner, bad_id: str):
    proposals = share / "evolution" / "proposals"
    p = proposals / "prop1"
    p.mkdir(parents=True)
    library.save_meta(p, {"id": "prop1", "status": "proposed"})

    result = runner.invoke(cli, ["adopt", "--proposal", bad_id, "--force"])
    assert result.exit_code == 2
    # proposals/ must remain in place (never renamed to adopted/).
    assert proposals.is_dir()
    assert not (share / "evolution" / "adopted").exists()
