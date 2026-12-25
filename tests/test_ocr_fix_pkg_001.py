"""Regression tests for OCR fix package pkg_001.

Covers: packaging/app_main/configtoml.py (C0039, C0653, C0654, C1936, C1937,
C1938, C1939), web/scripts/generate-api.sh (C2151, C2152, C2226) and
tests_ai/accuracy_smoke/scripts/prepare_env.sh (C1352, C2225).
"""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "packaging"))

from app_main import configtoml  # noqa: E402


def _write(tmp_path: Path, body: str) -> Path:
    path = tmp_path / "config.toml"
    path.write_text(body, encoding="utf-8")
    return path


def _load(path: Path) -> dict:
    return tomllib.loads(path.read_text(encoding="utf-8"))


# ---------------------------------------------------------------- configtoml


def test_c0039_star_export_includes_skill_dir_helpers() -> None:
    for name in (
        "get_skipped_skill_dirs",
        "set_skipped_skill_dirs",
        "OTHER_AGENT_SKILL_DIRS",
    ):
        assert name in configtoml.__all__
        assert hasattr(configtoml, name)


def test_c0653_cleared_base_url_and_api_key_are_written(tmp_path: Path) -> None:
    path = _write(
        tmp_path,
        '[providers.p]\ntype = "openai"\nbase_url = "https://old"\napi_key = "old-secret"\n',
    )

    configtoml.update_providers(
        path, [{"name": "p", "type": "openai", "base_url": "", "api_key": ""}]
    )

    provider = _load(path)["providers"]["p"]
    assert provider["base_url"] == ""
    assert provider["api_key"] == ""


def test_c0653_absent_keys_are_left_alone(tmp_path: Path) -> None:
    path = _write(tmp_path, '[providers.p]\ntype = "openai"\nbase_url = "https://x"\n')

    configtoml.update_providers(path, [{"name": "p", "type": "openai"}])

    assert _load(path)["providers"]["p"]["base_url"] == "https://x"


def test_c0654_set_default_model_refuses_unknown_model(tmp_path: Path) -> None:
    path = _write(
        tmp_path,
        'default_model = ""\n\n[models.m]\nprovider = "p"\nmodel = "mm"\nmax_context_size = 10\n',
    )
    before = path.read_text(encoding="utf-8")

    with pytest.raises(ValueError):
        configtoml.set_default_model(path, "openai_legacy")

    assert path.read_text(encoding="utf-8") == before


def test_c0654_set_default_model_writes_known_model(tmp_path: Path) -> None:
    path = _write(
        tmp_path,
        '[models.m]\nprovider = "p"\nmodel = "mm"\nmax_context_size = 10\n',
    )

    configtoml.set_default_model(path, "m")

    assert _load(path)["default_model"] == "m"


def test_c1936_prune_keeps_array_of_tables_after_pruned_section(tmp_path: Path) -> None:
    path = _write(
        tmp_path,
        'default_model = "keep"\n\n'
        '[models.gone]\nprovider = "gone"\nmodel = "x"\nmax_context_size = 1\n\n'
        '[[hooks]]\nevent = "PreToolUse"\ncommand = "echo hi"\n\n'
        '[models.keep]\nprovider = "keep"\nmodel = "k"\nmax_context_size = 1\n',
    )

    configtoml.prune(path, {"keep"})

    loaded = _load(path)
    assert loaded["hooks"] == [{"event": "PreToolUse", "command": "echo hi"}]
    assert "gone" not in loaded["models"]


def test_c1937_prune_keeps_provider_referenced_by_surviving_model(tmp_path: Path) -> None:
    path = _write(
        tmp_path,
        'default_model = "MyLocal"\n\n'
        '[models.MyLocal]\nprovider = "myprov"\nmodel = "m"\nmax_context_size = 10\n\n'
        '[providers.myprov]\ntype = "openai_legacy"\nbase_url = "http://localhost:11434/v1"\n'
        'api_key = ""\n\n'
        '[providers.stale]\ntype = "openai"\nbase_url = "u"\napi_key = "k"\n',
    )

    configtoml.prune(path, {"MyLocal"})

    loaded = _load(path)
    assert "myprov" in loaded["providers"]
    assert "stale" not in loaded["providers"]


def test_c1938_new_provider_is_schema_complete(tmp_path: Path) -> None:
    path = _write(tmp_path, 'default_model = ""\n')

    configtoml.update_providers(
        path,
        [
            {"name": "ollama", "type": "openai_legacy", "base_url": "http://x/v1", "api_key": ""},
            {"name": "incomplete", "base_url": "http://y/v1"},
        ],
    )

    providers = _load(path)["providers"]
    assert providers["ollama"] == {
        "type": "openai_legacy",
        "base_url": "http://x/v1",
        "api_key": "",
    }
    assert "incomplete" not in providers


def test_c1939_new_model_requires_model_and_context_size(tmp_path: Path) -> None:
    path = _write(tmp_path, 'default_model = ""\n')

    configtoml.update_models(
        path,
        [
            {"name": "blank", "model": "", "max_context_size": 4096},
            {"name": "badctx", "model": "mm", "max_context_size": "bad"},
            {"name": "good", "model": "mm", "max_context_size": 4096},
        ],
    )

    models = _load(path)["models"]
    assert "blank" not in models
    assert "badctx" not in models
    assert models["good"] == {"provider": "good", "model": "mm", "max_context_size": 4096}


def test_c1939_explicit_empty_model_is_written(tmp_path: Path) -> None:
    path = _write(
        tmp_path,
        '[models.m]\nprovider = "m"\nmodel = "stale"\nmax_context_size = 10\n',
    )

    configtoml.update_models(path, [{"name": "m", "model": ""}])

    assert _load(path)["models"]["m"]["model"] == ""


# ------------------------------------------------------------ generate-api.sh


def _stub_bin(tmp_path: Path, name: str, body: str) -> Path:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    script = bin_dir / name
    script.write_text("#!/bin/bash\n" + body, encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return script


def _run_generate_api(tmp_path: Path) -> subprocess.CompletedProcess[str]:
    project = tmp_path / "web"
    (project / "scripts").mkdir(parents=True)
    shutil.copy(ROOT / "web" / "scripts" / "generate-api.sh", project / "scripts")
    (project / "src" / "lib").mkdir(parents=True)
    (project / "openapi.json").write_text('{"preexisting": true}', encoding="utf-8")

    log = tmp_path / "docker.log"
    _stub_bin(
        tmp_path,
        "curl",
        f'echo "curl $@" >> "{log}"\n'
        'while [ $# -gt 0 ]; do if [ "$1" = "-o" ]; then shift; printf "{}" > "$1"; fi; shift; done\n',
    )
    _stub_bin(
        tmp_path,
        "docker",
        f'echo "docker $@" >> "{log}"\n'
        'if [ "$1" = "info" ]; then exit 0; fi\n'
        'out=""\nprev=""\nfor a in "$@"; do if [ "$prev" = "-o" ]; then out="$a"; fi; prev="$a"; done\n'
        'mkdir -p ".${out#/local}" && echo "generated" > ".${out#/local}/ok.txt"\n',
    )
    _stub_bin(tmp_path, "bunx", "exit 0\n")

    env = dict(os.environ)
    env["PATH"] = f"{tmp_path / 'bin'}:{env['PATH']}"
    result = subprocess.run(
        ["bash", str(project / "scripts" / "generate-api.sh")],
        capture_output=True,
        text=True,
        env=env,
        cwd=str(tmp_path),
    )
    return result


def test_c2226_c2151_c2152_generator_runs_once_into_staging(tmp_path: Path) -> None:
    result = _run_generate_api(tmp_path)

    assert result.returncode == 0, result.stderr + result.stdout
    # C2226/C2151: docker is invoked for `info` and exactly one generator run.
    log = (tmp_path / "docker.log").read_text(encoding="utf-8").splitlines()
    generate_runs = [ln for ln in log if " generate " in ln]
    assert len(generate_runs) == 1
    assert "/local/src/lib/api.staging" in generate_runs[0]
    # C2152: the tracked web/openapi.json is neither overwritten nor deleted.
    project = tmp_path / "web"
    assert (project / "openapi.json").read_text(encoding="utf-8") == '{"preexisting": true}'
    # Generated client was swapped into place.
    assert (project / "src" / "lib" / "api" / "ok.txt").is_file()
    assert not list(project.glob("openapi.json.tmp.*"))


# ----------------------------------------------------------- prepare_env.sh


def test_c1352_harbor_resolved_after_uv_tool_install(tmp_path: Path) -> None:
    tool_bin = tmp_path / "toolbin"
    tool_bin.mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _stub_bin(
        tmp_path,
        "uv",
        f'if [ "$1" = "tool" ] && [ "$2" = "dir" ]; then echo "{tool_bin}"; exit 0; fi\n'
        f'if [ "$1" = "tool" ] && [ "$2" = "install" ]; then\n'
        f'  printf "#!/bin/bash\\necho harbor-ok\\n" > "{tool_bin}/harbor"\n'
        f'  chmod +x "{tool_bin}/harbor"\n  exit 0\nfi\n',
    )
    cache = tmp_path / "tbcache"
    cache.mkdir()
    _stub_bin(tmp_path, "git", "exit 0\n")

    script = ROOT / "tests_ai" / "accuracy_smoke" / "scripts" / "prepare_env.sh"
    env = dict(os.environ)
    env["PATH"] = f"{bin_dir}:{env['PATH']}"
    env["TERMINAL_BENCH_2_DIR"] = str(cache)
    result = subprocess.run(
        ["bash", str(script)], capture_output=True, text=True, env=env, cwd=str(tmp_path)
    )

    # harbor --version must resolve from uv's tool bin dir (added to PATH).
    assert "harbor-ok" in result.stdout, result.stderr + result.stdout


def test_c2225_refuses_to_touch_unrelated_repository(tmp_path: Path) -> None:
    outer = tmp_path / "outer"
    (outer / "sub").mkdir(parents=True)
    (outer / "sub" / "keep.txt").write_text("keep\n", encoding="utf-8")
    (outer / "file.txt").write_text("precious\n", encoding="utf-8")
    git = ["git", "-C", str(outer)]
    subprocess.run([*git, "init", "-q"], check=True)
    subprocess.run([*git, "config", "user.email", "t@example.com"], check=True)
    subprocess.run([*git, "config", "user.name", "t"], check=True)
    subprocess.run([*git, "add", "."], check=True)
    subprocess.run([*git, "commit", "-qm", "init"], check=True)
    before = subprocess.run(
        [*git, "rev-parse", "HEAD"], capture_output=True, text=True, check=True
    ).stdout

    script = tmp_path / "prepare_env.sh"
    script.write_text(
        (ROOT / "tests_ai" / "accuracy_smoke" / "scripts" / "prepare_env.sh").read_text(
            encoding="utf-8"
        ),
        encoding="utf-8",
    )
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _stub_bin(
        tmp_path,
        "uv",
        'if [ "$1" = "tool" ] && [ "$2" = "dir" ]; then echo "' + str(bin_dir) + '"; fi\n'
        f'if [ "$1" = "tool" ] && [ "$2" = "install" ]; then printf "#!/bin/bash\\n" > "{bin_dir}/harbor"; chmod +x "{bin_dir}/harbor"; fi\n',
    )
    env = dict(os.environ)
    env["PATH"] = f"{bin_dir}:{env['PATH']}"
    env["TERMINAL_BENCH_2_DIR"] = str(outer / "sub")

    result = subprocess.run(
        ["bash", str(script)], capture_output=True, text=True, env=env, cwd=str(tmp_path)
    )

    assert result.returncode != 0
    after = subprocess.run(
        [*git, "rev-parse", "HEAD"], capture_output=True, text=True, check=True
    ).stdout
    assert after == before
    assert (outer / "file.txt").read_text(encoding="utf-8") == "precious\n"
