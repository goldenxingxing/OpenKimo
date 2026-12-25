"""Regression tests for scripts/start.sh and scripts/start-gateway.sh (pkg_009)."""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
START_SH = ROOT / "scripts/start.sh"
START_GATEWAY_SH = ROOT / "scripts/start-gateway.sh"

PY_STUB = """#!/bin/bash
if [ "$1" = "-c" ]; then
  if [ -n "${STUB_PROBE_ERR:-}" ]; then echo "$STUB_PROBE_ERR" >&2; fi
  exit "${STUB_PROBE_RC:-0}"
fi
echo "EXEC: $*"
echo "ENV PYTHONSAFEPATH=${PYTHONSAFEPATH:-<unset>}"
echo "ENV PORT=${PORT:-<unset>}"
echo "ENV KIMO_WEB_HOST=${KIMO_WEB_HOST:-<unset>}"
echo "ENV KIMO_WEB_PORT=${KIMO_WEB_PORT:-<unset>}"
echo "ENV PWD=$PWD"
exit 0
"""

UVICORN_STUB = """#!/bin/bash
echo "ENV KIMO_SHARE_DIR=${KIMO_SHARE_DIR:-<unset>}"
echo "ENV KIMO_SESSIONS_DIR=${KIMO_SESSIONS_DIR:-<unset>}"
echo "ENV KIMO_WEB_STATIC_DIR=${KIMO_WEB_STATIC_DIR:-<unset>}"
echo "ENV UVICORN_ARGS=$*"
mkdir -p "$KIMO_SHARE_DIR"
: > "$KIMO_SHARE_DIR/probe-file"
if command -v stat >/dev/null; then
  if stat -c '%a' "$KIMO_SHARE_DIR/probe-file" >/dev/null 2>&1; then
    echo "MODE $(stat -c '%a' "$KIMO_SHARE_DIR/probe-file")"
    echo "DMODE $(stat -c '%a' "$KIMO_SHARE_DIR")"
  else
    echo "MODE $(stat -f '%Lp' "$KIMO_SHARE_DIR/probe-file")"
    echo "DMODE $(stat -f '%Lp' "$KIMO_SHARE_DIR")"
  fi
fi
exit 0
"""


def _project_copy(tmp_path: Path) -> Path:
    project = tmp_path / "proj"
    (project / "scripts").mkdir(parents=True)
    shutil.copy(START_SH, project / "scripts/start.sh")
    return project


def _stub(tmp_path: Path, name: str, body: str) -> Path:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    path = bin_dir / name
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)
    return path


def _run_start_sh(
    project: Path, tmp_path: Path, args: list[str], extra_env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    py_stub = _stub(tmp_path, "py-stub", PY_STUB)
    env = {
        "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}",
        "HOME": str(tmp_path),
        "PYTHON": str(py_stub),
    }
    env.update(extra_env or {})
    return subprocess.run(
        ["bash", str(project / "scripts/start.sh"), *args],
        env=env,
        capture_output=True,
        text=True,
        cwd=str(tmp_path),
    )


def _run_gateway(
    tmp_path: Path, extra_env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    _stub(tmp_path, "uvicorn", UVICORN_STUB)
    env = {
        "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}",
        "HOME": str(tmp_path),
        "KIMO_SHARE_DIR": str(tmp_path / "share"),
        "KIMO_WEB_SESSION_TOKEN": "a" * 40,
        "OPENAI_API_KEY": "sk-test",
    }
    env.update(extra_env or {})
    env = {k: v for k, v in env.items() if v is not None}
    return subprocess.run(["bash", str(START_GATEWAY_SH)], env=env, capture_output=True, text=True)


# ── scripts/start.sh ────────────────────────────────────────────────────────


def test_local_defaults_to_loopback(tmp_path: Path) -> None:
    """C1973: local mode must not bind 0.0.0.0 by default."""
    project = _project_copy(tmp_path)
    result = _run_start_sh(project, tmp_path, ["--mode=local"])
    assert result.returncode == 0, result.stdout + result.stderr
    assert "--host 127.0.0.1" in result.stdout
    assert "ENV PYTHONSAFEPATH=1" in result.stdout
    assert f"ENV PWD={project}" in result.stdout


def test_nonloopback_requires_strong_token(tmp_path: Path) -> None:
    """C1973: refusing a non-loopback bind without a real token."""
    project = _project_copy(tmp_path)
    refused = _run_start_sh(project, tmp_path, ["--mode=local", "--host=0.0.0.0"])
    assert refused.returncode == 1
    assert "KIMO_WEB_SESSION_TOKEN" in refused.stdout + refused.stderr

    placeholder = _run_start_sh(
        project,
        tmp_path,
        ["--mode=local", "--host=0.0.0.0"],
        {"KIMO_WEB_SESSION_TOKEN": "change-me-to-a-random-token"},
    )
    assert placeholder.returncode == 1

    allowed = _run_start_sh(
        project,
        tmp_path,
        ["--mode=local", "--host=0.0.0.0"],
        {"KIMO_WEB_SESSION_TOKEN": "0123456789abcdef0123456789abcdef"},
    )
    assert allowed.returncode == 0
    assert "--host 0.0.0.0" in allowed.stdout


def test_empty_mode_is_rejected(tmp_path: Path) -> None:
    """C0747: `--mode=` must fail instead of silently auto-detecting."""
    project = _project_copy(tmp_path)
    result = _run_start_sh(project, tmp_path, ["--mode="])
    assert result.returncode == 1
    assert "--mode must be" in result.stdout + result.stderr


def test_dotenv_generic_port_and_host_do_not_win(tmp_path: Path) -> None:
    """C0746: .env PORT/HOST must not override KIMO_WEB_PORT/KIMO_WEB_HOST."""
    project = _project_copy(tmp_path)
    (project / ".env").write_text(
        "PORT=3000\nHOST=db.internal\nKIMO_WEB_PORT=5599\n", encoding="utf-8"
    )
    result = _run_start_sh(project, tmp_path, ["--mode=local"], {"PORT": "1234"})
    assert result.returncode == 0, result.stdout + result.stderr
    assert "--host 127.0.0.1" in result.stdout
    assert "--port 5599" in result.stdout


def test_probe_failure_surfaces_real_error(tmp_path: Path) -> None:
    """C0748: the probe checks real deps and prints the actual import error."""
    project = _project_copy(tmp_path)
    result = _run_start_sh(
        project,
        tmp_path,
        ["--mode=local"],
        {"STUB_PROBE_RC": "1", "STUB_PROBE_ERR": "ModuleNotFoundError: No module named 'uvicorn'"},
    )
    assert result.returncode == 1
    assert "ModuleNotFoundError: No module named 'uvicorn'" in result.stdout + result.stderr
    assert "Configuration:" not in result.stdout


# ── scripts/start-gateway.sh ─────────────────────────────────────────────────


def test_gateway_rejects_placeholder_token_and_warns_on_weak(tmp_path: Path) -> None:
    """C0742: public placeholder token is refused; weak token warns."""
    placeholder = _run_gateway(tmp_path, {"KIMO_WEB_SESSION_TOKEN": "change-me-to-a-random-token"})
    assert placeholder.returncode == 1
    assert "placeholder" in placeholder.stderr

    weak = _run_gateway(tmp_path, {"KIMO_WEB_SESSION_TOKEN": "short"})
    assert weak.returncode == 0
    assert "weak" in weak.stderr


def test_gateway_respects_static_dir_override_and_exports_share_dir(tmp_path: Path) -> None:
    """C0066 / C1970 / C0743: overrides kept, KIMO_SHARE_DIR exported, 0700/0600."""
    share = tmp_path / "share"
    result = _run_gateway(
        tmp_path,
        {
            "KIMO_SHARE_DIR": str(share),
            "KIMO_WEB_STATIC_DIR": "/custom/static",
        },
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "ENV KIMO_WEB_STATIC_DIR=/custom/static" in result.stdout
    assert f"ENV KIMO_SHARE_DIR={share}" in result.stdout
    assert f"ENV KIMO_SESSIONS_DIR={share}" in result.stdout
    assert "MODE 600" in result.stdout
    assert "DMODE 700" in result.stdout
    assert stat.S_IMODE(share.stat().st_mode) == 0o700


def test_gateway_llm_providers_counts_as_configured(tmp_path: Path) -> None:
    """C0065: LLM_PROVIDERS is a valid provider source."""
    result = _run_gateway(
        tmp_path,
        {"OPENAI_API_KEY": None, "LLM_PROVIDERS": "my: {api_key: x}"},
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "No LLM provider configured" not in result.stderr
