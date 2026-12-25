"""Regression tests for the pkg_014 OCR findings in scripts/deploy.sh.

Each test sources the script's function definitions (everything except the final
`main "$@"` call) and drives one helper with a controlled stdin / PATH.
"""

from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
DEPLOY = REPO / "scripts" / "deploy.sh"


def _harness(tmp_path: Path) -> Path:
    lines = DEPLOY.read_text(encoding="utf-8").splitlines()
    assert lines[-1].strip() == 'main "$@"', "deploy.sh must end with main call"
    harness = tmp_path / "deploy_funcs.sh"
    harness.write_text("\n".join(lines[:-1]) + "\n", encoding="utf-8")
    return harness


def run_bash(tmp_path: Path, body: str, stdin: str = "", env: dict | None = None):
    script = tmp_path / "run.sh"
    script.write_text(f'source "{_harness(tmp_path)}"\n{body}\n', encoding="utf-8")
    full_env = {**os.environ, "TMP": str(tmp_path), **(env or {})}
    return subprocess.run(
        ["bash", str(script)],
        input=stdin,
        capture_output=True,
        text=True,
        errors="replace",
        timeout=30,
        env=full_env,
    )


# ── C0725 / C0726: EOF is never silently defaulted ──────────────────────────


def test_prompts_abort_on_eof(tmp_path: Path) -> None:
    body = 'ask_yn _v "q" y\necho SHOULD_NOT_REACH\n'
    proc = run_bash(tmp_path, body, stdin="")
    assert proc.returncode == 1
    assert "输入已结束" in proc.stderr
    assert "SHOULD_NOT_REACH" not in proc.stdout

    for call in (
        'ask_choice _v "q" a b',
        'ask_secret _v "q"',
        'ask_int _v "q" "5494" 1 65535',
        'ask_float _v "q" "0.7" 0 2',
    ):
        proc = run_bash(tmp_path, f"{call}\necho SHOULD_NOT_REACH\n", stdin="")
        assert proc.returncode == 1, call
        assert "SHOULD_NOT_REACH" not in proc.stdout, call


def test_eof_flag_is_cleared_by_a_later_successful_read(tmp_path: Path) -> None:
    body = 'ASK_EOF=1\nask_yn _v "q" y\necho "v=$_v eof=${ASK_EOF:-unset}"\n'
    proc = run_bash(tmp_path, body, stdin="y\n")
    assert proc.returncode == 0
    assert "v=true eof=0" in proc.stdout


# ── C0726: ask_int / ask_float still validate and accept defaults ───────────


def test_ask_int_and_ask_float_accept_valid_inputs(tmp_path: Path) -> None:
    body = (
        'ask_int _port "port" "5494" 1 65535\n'
        'ask_float _temp "temp" "0.7" 0 2\n'
        'echo "port=$_port temp=$_temp"\n'
    )
    proc = run_bash(tmp_path, body, stdin="abc\n60000\n5\n1.5\n")
    assert proc.returncode == 0
    assert "port=60000 temp=1.5" in proc.stdout


# ── C0727: sandbox resource limits are validated ────────────────────────────


def test_sandbox_limits_reject_docker_invalid_values(tmp_path: Path) -> None:
    body = (
        'ask_positive_decimal _cpu "cpu" "2"\n'
        'ask_memory_limit _mem "mem" "4g"\n'
        'echo "cpu=$_cpu mem=$_mem"\n'
    )
    proc = run_bash(tmp_path, body, stdin="abc\n-1\n0\n4g \n2.5\n0\n0g\nabc\n512m\n")
    assert proc.returncode == 0
    assert "cpu=2.5 mem=512m" in proc.stdout


# ── C0728: host mount paths must be absolute without ':' ────────────────────


def test_host_path_requires_absolute_path(tmp_path: Path) -> None:
    body = (
        'ask_host_path _skills "skills" ""\n'
        'ask_host_path _data "data" "/tmp/default"\n'
        'echo "skills=$_skills data=$_data"\n'
    )
    proc = run_bash(
        tmp_path,
        body,
        stdin="skills\n/home/x:y\n/opt/skills-repo\n/srv/data\n",
    )
    assert proc.returncode == 0
    assert "skills=/opt/skills-repo data=/srv/data" in proc.stdout


def test_host_path_allows_empty_optional_mount(tmp_path: Path) -> None:
    body = 'ask_host_path _skills "skills" ""\necho "skills=[$_skills]"\n'
    proc = run_bash(tmp_path, body, stdin="\n")
    assert proc.returncode == 0
    assert "skills=[]" in proc.stdout


# ── C0723 / C0724: token + password placeholders and unsafe characters ─────


def test_session_token_validation(tmp_path: Path) -> None:
    body = (
        'for t in "change-me" "change-me-to-a-random-token" "short" '
        '"ab\'cd1234567890ab" "中中文中文中文中文中文中文" '
        '"aaaaaaaaaaaaaaaa" "good_token-12345"; do\n'
        '  if validate_session_token "$t" >/dev/null 2>&1; then echo "OK:$t"; '
        'else echo "REJECT:$t"; fi\n'
        "done\n"
    )
    proc = run_bash(tmp_path, body)
    assert proc.returncode == 0
    lines = proc.stdout.splitlines()
    assert "REJECT:change-me" in lines
    assert "REJECT:change-me-to-a-random-token" in lines
    assert "REJECT:short" in lines
    assert "REJECT:ab'cd1234567890ab" in lines
    assert "REJECT:中中文中文中文中文中文中文" in lines
    assert "REJECT:aaaaaaaaaaaaaaaa" in lines
    assert "OK:good_token-12345" in lines


def test_admin_password_validation(tmp_path: Path) -> None:
    body = (
        'for p in "admin123" "short" "ab\'cd12345678" "Longpassw0rd!!"; do\n'
        '  if validate_admin_password "$p" >/dev/null 2>&1; then echo "OK:$p"; '
        'else echo "REJECT:$p"; fi\n'
        "done\n"
    )
    proc = run_bash(tmp_path, body)
    assert proc.returncode == 0
    lines = proc.stdout.splitlines()
    assert "REJECT:admin123" in lines
    assert "REJECT:short" in lines
    assert "REJECT:ab'cd12345678" in lines
    assert "OK:Longpassw0rd!!" in lines


# ── C0731 / C0732 / C0723 / C0058: print_summary reads real values ─────────


def _summary(tmp_path: Path, env_content: str, started: str = "true"):
    (tmp_path / ".env").write_text(env_content, encoding="utf-8")
    body = (
        'PROJECT_ROOT="$TMP"; ENV_FILE="$TMP/.env"; COMPOSE_FILE="$TMP/docker-compose.yml"\n'
        'COMPOSE_CMD="docker compose"\n'
        f"STARTED_SERVICES={started}\n"
        "print_summary\n"
    )
    return run_bash(tmp_path, body)


def test_print_summary_decodes_envq_and_double_quoted_values(tmp_path: Path) -> None:
    # envq() output for the token ab'cd1234567890, plus a hand-written 0644-era
    # .env with a double-quoted port.
    content = (
        'KIMO_WEB_PORT="8080"\n'
        "KIMO_WEB_SESSION_TOKEN='ab'\"'\"'cd1234567890'\n"
        "KIMO_INITIAL_ADMIN_PASSWORD='secret-password'\n"
    )
    proc = _summary(tmp_path, content)
    assert proc.returncode == 0, proc.stderr
    assert "http://localhost:8080" in proc.stdout
    assert 'http://localhost:"8080"' not in proc.stdout
    assert "?token=ab%27cd1234567890" in proc.stdout
    assert "部署完成" in proc.stdout


def test_print_summary_percent_encodes_utf8_bytes(tmp_path: Path) -> None:
    content = (
        "KIMO_WEB_PORT='5494'\n"
        "KIMO_WEB_SESSION_TOKEN='中'\n"
        "KIMO_INITIAL_ADMIN_PASSWORD='secret-password'\n"
    )
    proc = _summary(tmp_path, content)
    assert proc.returncode == 0, proc.stderr
    assert "?token=%E4%B8%AD" in proc.stdout
    assert "%4E2D" not in proc.stdout


def test_print_summary_does_not_print_public_placeholder_token(tmp_path: Path) -> None:
    content = "KIMO_WEB_PORT='5494'\nKIMO_WEB_SESSION_TOKEN='change-me-to-a-random-token'\n"
    proc = _summary(tmp_path, content)
    assert proc.returncode == 0, proc.stderr
    assert "?token=" not in proc.stdout


def test_print_summary_reports_unstarted_service(tmp_path: Path) -> None:
    content = "KIMO_WEB_PORT='5494'\nKIMO_WEB_SESSION_TOKEN='abcdefghijklmnop'\n"
    proc = _summary(tmp_path, content, started="false")
    assert proc.returncode == 0, proc.stderr
    assert "部署完成" not in proc.stdout
    assert "服务尚未启动" in proc.stdout
    assert "up -d" in proc.stdout


# ── C0057: no dead KIMO_MODEL_MAX_CONTEXT_SIZE in the generated .env ───────


def test_no_unused_model_context_size_variable() -> None:
    text = DEPLOY.read_text(encoding="utf-8")
    assert "KIMO_MODEL_MAX_CONTEXT_SIZE" not in text


# ── C0730 / C0058: build_and_up provisions the sandbox image ───────────────


FAKE_DOCKER = """#!/usr/bin/env bash
printf '%s\\n' "$*" >> "$DOCKER_LOG"
exit 0
"""


def _fake_docker(tmp_path: Path) -> Path:
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    docker = bindir / "docker"
    docker.write_text(FAKE_DOCKER, encoding="utf-8")
    docker.chmod(0o755)
    return bindir


def _run_build_and_up(tmp_path: Path, stdin: str):
    bindir = _fake_docker(tmp_path)
    (tmp_path / ".env").write_text(
        "SANDBOX_IMAGE=ghcr.io/goldenxingxing/kimo-agent-sandbox:latest\nKIMO_WEB_PORT='5494'\n",
        encoding="utf-8",
    )
    body = (
        'PROJECT_ROOT="$TMP"; ENV_FILE="$TMP/.env"; COMPOSE_FILE="$TMP/docker-compose.yml"\n'
        'COMPOSE_CMD="docker compose"\n'
        "STARTED_SERVICES=false\n"
        "build_and_up\n"
        'echo "STARTED=$STARTED_SERVICES"\n'
        'echo "SANDBOX_LINE=$(grep \'^SANDBOX_IMAGE=\' "$ENV_FILE")"\n'
    )
    proc = run_bash(
        tmp_path,
        body,
        stdin=stdin,
        env={"PATH": f"{bindir}:{os.environ['PATH']}", "DOCKER_LOG": str(tmp_path / "docker.log")},
    )
    log = (tmp_path / "docker.log").read_text(encoding="utf-8")
    return proc, log


def test_prebuilt_branch_pulls_sandbox_image_and_reports_not_started(tmp_path: Path) -> None:
    proc, log = _run_build_and_up(tmp_path, "y\nn\n")
    assert proc.returncode == 0, proc.stderr
    assert "pull ghcr.io/goldenxingxing/kimo-agent-sandbox:latest" in log
    assert "compose --env-file" in log and " pull" in log
    assert "up -d" not in log
    assert "STARTED=false" in proc.stdout
    assert "up -d" in proc.stdout


def test_local_build_branch_builds_sandbox_and_points_env_at_it(tmp_path: Path) -> None:
    proc, log = _run_build_and_up(tmp_path, "n\ny\n")
    assert proc.returncode == 0, proc.stderr
    assert "build -f" in log and "Dockerfile.sandbox" in log
    assert "-t kimo-agent-sandbox:local" in log
    assert "compose --env-file" in log and " up -d" in log
    assert "STARTED=true" in proc.stdout
    assert "SANDBOX_LINE=SANDBOX_IMAGE=kimo-agent-sandbox:local" in proc.stdout


# ── C0721 / C0722: onboard_env backup permissions + atomic write ────────────


ONBOARD_INPUTS = (
    "\n".join(
        [
            "y",  # overwrite existing .env
            "1",  # provider: openai
            "sk-test-key",  # OpenAI API key
            "",  # Anthropic key (optional)
            "",  # base URL default
            "",  # temperature default
            "n",  # thinking
            "",  # port default
            "y",  # generate token
            "y",  # generate admin password
            "n",  # lan only
            "n",  # restrict sensitive apis
            "2",  # cpu
            "4g",  # memory
            "",  # pid default
            "",  # custom skills
            "",  # hf cache
            "",  # session data dir default
        ]
    )
    + "\n"
)


def test_onboard_env_writes_atomically_with_restrictive_backup(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("OLD=1\n", encoding="utf-8")
    env_file.chmod(0o644)

    body = 'PROJECT_ROOT="$TMP"; ENV_FILE="$TMP/.env"\nonboard_env\n'
    proc = run_bash(tmp_path, body, stdin=ONBOARD_INPUTS)
    assert proc.returncode == 0, proc.stdout + proc.stderr

    # Live file is 0600 and complete.
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o600
    env_text = env_file.read_text(encoding="utf-8")
    assert "KIMO_WEB_PORT='5494'" in env_text
    assert "KIMO_SESSION_DATA_DIR=" in env_text

    # Backup exists and is owner-only even though the source was 0644.
    backups = list(tmp_path.glob(".env.bak.*"))
    assert len(backups) == 1
    assert stat.S_IMODE(backups[0].stat().st_mode) == 0o600
    assert backups[0].read_text(encoding="utf-8") == "OLD=1\n"

    # No temporary file is left behind.
    assert list(tmp_path.glob(".env.tmp.*")) == []
