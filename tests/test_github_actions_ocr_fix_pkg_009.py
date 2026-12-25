"""Regression tests for the macos-code-sign composite action (pkg_009)."""

from __future__ import annotations

import base64
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
ACTION = ROOT / ".github/actions/macos-code-sign/action.yml"


@pytest.fixture(scope="module")
def steps() -> dict[str, dict[str, Any]]:
    data = yaml.safe_load(ACTION.read_text(encoding="utf-8"))
    return {step["name"]: step for step in data["runs"]["steps"]}


def _write_stub(tmp_path: Path, name: str, body: str = "") -> Path:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    stub = bin_dir / name
    stub.write_text(f'#!/bin/bash\necho "$@" >> "$STUB_LOG"\n{body}\nexit 0\n', encoding="utf-8")
    stub.chmod(0o755)
    return stub


def _run_step(
    tmp_path: Path, step: dict[str, Any], extra_env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    env = {
        "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}",
        "HOME": str(tmp_path),
        "RUNNER_TEMP": str(tmp_path),
        "GITHUB_ENV": str(tmp_path / "github_env"),
        "STUB_LOG": str(tmp_path / "stub.log"),
    }
    env.update(extra_env or {})
    script = tmp_path / f"step-{abs(hash(step['name']))}.sh"
    script.write_text(step["run"], encoding="utf-8")
    return subprocess.run(["bash", str(script)], env=env, capture_output=True, text=True)


def test_mode_input_is_validated_first(steps: dict[str, dict[str, Any]], tmp_path: Path) -> None:
    """C0004: an unknown mode must fail loudly instead of skipping every step."""
    first = next(iter(steps.values()))
    assert first.get("if") is None
    bad = _run_step(tmp_path, first, {"SIGNING_MODE": "notarise"})
    assert bad.returncode != 0
    assert "Invalid 'mode'" in bad.stdout + bad.stderr
    for valid in ("import", "sign", "notarize", "cleanup"):
        ok = _run_step(tmp_path, first, {"SIGNING_MODE": valid})
        assert ok.returncode == 0, valid


def test_import_without_identity_reports_error_and_cleans_up(
    steps: dict[str, dict[str, Any]], tmp_path: Path
) -> None:
    """C0492: grep 'no match' must not short-circuit the explicit identity check."""
    _write_stub(tmp_path, "security")  # find-identity prints nothing
    result = _run_step(
        tmp_path,
        steps["Import signing certificate"],
        {
            "APPLE_CERTIFICATE_P12": base64.b64encode(b"p12-bytes").decode(),
            "APPLE_CERTIFICATE_PASSWORD": "secret",
            "KEYCHAIN_PASSWORD": "actions",
        },
    )
    assert result.returncode == 1
    assert "No 'Developer ID Application' identity" in result.stdout
    assert not (tmp_path / "certificate.p12").exists()


def test_notarize_parses_pretty_printed_json(
    steps: dict[str, dict[str, Any]], tmp_path: Path
) -> None:
    """C1891: `"status" : "Accepted"` (spaces around ':') must be accepted."""
    _write_stub(
        tmp_path,
        "xcrun",
        'if [ "$1" = "notarytool" ] && [ "$2" = "submit" ]; then\n'
        '  printf \'{\\n  "message" : "Processing complete",\\n  "id" : "abc-123",\\n'
        '  "status" : "%s"\\n}\\n\' "${STUB_NOTARY_STATUS:-Accepted}"\n'
        '  echo "warning: from stderr" >&2\n'
        "  exit ${STUB_NOTARY_RC:-0}\n"
        "fi",
    )
    target = tmp_path / "App.dmg"
    target.write_text("dmg")
    staple = tmp_path / "App.app"
    staple.mkdir()
    result = _run_step(
        tmp_path,
        steps["Notarize artifact"],
        {
            "TARGET": str(target),
            "STAPLE_PATH": str(staple),
            "APPLE_NOTARIZATION_KEY_P8": base64.b64encode(b"p8").decode(),
            "APPLE_NOTARIZATION_KEY_ID": "key",
            "APPLE_NOTARIZATION_ISSUER_ID": "issuer",
        },
    )
    assert result.returncode == 0, result.stdout + result.stderr
    log = (tmp_path / "stub.log").read_text()
    assert f"stapler staple {target}" in log
    assert f"stapler staple {staple}" in log
    assert not (tmp_path / "AuthKey.p8").exists()


def test_notarize_failure_fetches_log_and_cleans_key(
    steps: dict[str, dict[str, Any]], tmp_path: Path
) -> None:
    _write_stub(
        tmp_path,
        "xcrun",
        'if [ "$1" = "notarytool" ] && [ "$2" = "submit" ]; then\n'
        '  printf \'{\\n  "id" : "sub-9",\\n  "status" : "Invalid"\\n}\\n\'\n'
        "  exit 0\n"
        "fi",
    )
    target = tmp_path / "App.dmg"
    target.write_text("dmg")
    result = _run_step(
        tmp_path,
        steps["Notarize artifact"],
        {
            "TARGET": str(target),
            "STAPLE_PATH": "",
            "APPLE_NOTARIZATION_KEY_P8": base64.b64encode(b"p8").decode(),
            "APPLE_NOTARIZATION_KEY_ID": "key",
            "APPLE_NOTARIZATION_ISSUER_ID": "issuer",
        },
    )
    assert result.returncode == 1
    assert "Notarization status: Invalid" in result.stdout + result.stderr
    assert "notarytool log sub-9" in (tmp_path / "stub.log").read_text()
    assert not (tmp_path / "AuthKey.p8").exists()


def test_zip_is_not_stapled_but_staple_path_is(
    steps: dict[str, dict[str, Any]], tmp_path: Path
) -> None:
    """C0494: stapler cannot staple a .zip; only supported formats are stapled."""
    _write_stub(
        tmp_path,
        "xcrun",
        'if [ "$1" = "notarytool" ] && [ "$2" = "submit" ]; then\n'
        '  printf \'{"status" : "Accepted", "id" : "ok"}\\n\'\n'
        "fi",
    )
    archive = tmp_path / "App.zip"
    archive.write_text("zip")
    app = tmp_path / "App.app"
    app.mkdir()
    result = _run_step(
        tmp_path,
        steps["Notarize artifact"],
        {
            "TARGET": str(archive),
            "STAPLE_PATH": str(app),
            "APPLE_NOTARIZATION_KEY_P8": base64.b64encode(b"p8").decode(),
            "APPLE_NOTARIZATION_KEY_ID": "key",
            "APPLE_NOTARIZATION_ISSUER_ID": "issuer",
        },
    )
    assert result.returncode == 0, result.stdout + result.stderr
    log = (tmp_path / "stub.log").read_text()
    assert f"stapler staple {archive}" not in log
    assert f"stapler staple {app}" in log
    assert "Skipping stapling" in result.stdout


def test_cleanup_removes_keychain_and_temp_secrets_without_env_var(
    steps: dict[str, dict[str, Any]], tmp_path: Path
) -> None:
    """C0496: cleanup must not depend on APPLE_KEYCHAIN_PATH being exported."""
    _write_stub(tmp_path, "security")
    keychain = tmp_path / "signing.keychain-db"
    keychain.write_text("db")
    (tmp_path / "certificate.p12").write_text("p12")
    (tmp_path / "AuthKey.p8").write_text("p8")
    result = _run_step(tmp_path, steps["Delete keychain"])
    assert result.returncode == 0
    assert f"delete-keychain {keychain}" in (tmp_path / "stub.log").read_text()
    assert not (tmp_path / "certificate.p12").exists()
    assert not (tmp_path / "AuthKey.p8").exists()
