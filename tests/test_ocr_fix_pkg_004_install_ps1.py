"""Regression tests for OCR pkg_004: scripts/install.ps1 hardening.

The script cannot be executed here (no PowerShell), so these assertions pin the
structural properties the fixes rely on:

- C1967: the pinned SHA-256 is checked against the raw downloaded bytes, never
  against a `Set-Content`-re-encoded temp file.
- C1968: the verified payload is executed from memory, not as a .ps1 file.
- C0735: no fixed temp filename / verify-then-execute file race.
- C0734: the body runs in a child scope so `iex` does not leak state.
- C0061: failures no longer hit an unreachable `exit` after `Write-Error`.
- C0736: the uv tool bin directory is added to PATH and `kimo` is checked.
"""

from __future__ import annotations

import re
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "install.ps1"


def _source() -> str:
    return SCRIPT.read_text(encoding="utf-8")


def _code_lines() -> list[str]:
    return [line for line in _source().splitlines() if not line.lstrip().startswith("#")]


def test_raw_bytes_are_hashed_not_a_reserialized_temp_file() -> None:
    text = _source()
    assert "DownloadData" in text
    assert "ComputeHash" in text
    assert "ab1a3b4b52f2dd7637847cfab4e04f8d83b3b9f300e343dca89b69e1d67263ee" in text
    # Re-serializing the payload changes its bytes (BOM/CRLF) and breaks the hash.
    for forbidden in ("Set-Content", "Get-FileHash", "uv-install.ps1", "Join-Path $env:TEMP"):
        assert forbidden not in text, forbidden


def test_verified_payload_runs_in_memory_not_as_a_script_file() -> None:
    text = _source()
    assert "[scriptblock]::Create($installerScript)" in text
    assert "& $installer" not in text


def test_body_runs_in_child_scope() -> None:
    lines = [line.strip() for line in _code_lines()]
    assert lines[0] == "& {" or lines[0].startswith("& {")
    # $ErrorActionPreference must be set inside the child scope, not before it.
    wrapper_idx = _source().index("& {")
    assert _source().index('$ErrorActionPreference = "Stop"') > wrapper_idx


def test_failures_do_not_use_write_error_plus_unreachable_exit() -> None:
    text = _source()
    assert "Write-Error" not in text
    exit_lines = [line.strip() for line in _code_lines() if re.match(r"^\s*exit\b", line)]
    assert exit_lines == ["exit $exitCode"]
    # The exit path is only taken when running as a script file, so `irm | iex`
    # does not terminate the caller's interactive PowerShell process.
    code = _source()
    assert code.index("if ($PSCommandPath)") < code.index("exit $exitCode")
    assert "throw $failureMessage" in code


def test_uv_exit_code_is_preserved() -> None:
    text = _source()
    assert "$exitCode = $LASTEXITCODE" in text
    assert 'throw "uv tool install failed (exit $LASTEXITCODE)."' in text


def test_uv_tool_bin_dir_is_added_to_path_and_kimo_verified() -> None:
    text = _source()
    assert "tool dir --bin" in text
    assert "tool update-shell" in text
    assert 'Join-Path $HOME ".local\\bin"' in text
    assert "Add-UvToolBinToPath" in text
    assert "Get-Command kimo" in text
    # Called after `uv tool install`, independently of whether uv was preinstalled.
    assert text.index("tool install --python 3.13 kimo-cli") < text.index("    Add-UvToolBinToPath")


def test_braces_are_balanced() -> None:
    code = "\n".join(_code_lines())
    assert code.count("{") == code.count("}")
    assert code.count("(") == code.count(")")
