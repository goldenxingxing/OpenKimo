"""Regression tests for OCR fix package pkg_023 (.github/workflows/ci-kimo-cli.yml)."""

from __future__ import annotations

import ast
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "ci-kimo-cli.yml"

# Paths directly consumed by jobs in this workflow. Leaving any of them out of
# the `paths` filters lets a PR that breaks the corresponding job skip CI.
REQUIRED_PATHS = {
    ".github/scripts/**",
    ".githooks/**",
    ".github/workflows/**",
    "Makefile",
    "README.md",
    "app/**",
    "benchmarks/**",
    "flake.lock",
    "flake.nix",
    "kimo.spec",
    "packaging/**",
    "packages/**",
    "scripts/**",
    "src/**",
    "tests/**",
    "tests_e2e/**",
    "tests_ai/**",
    "vis/**",
    "web/**",
    "pyproject.toml",
    "uv.lock",
}


def _workflow() -> dict[str, Any]:
    data = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    # YAML 1.1 parses a bare `on:` key as boolean True.
    if "on" not in data and True in data:
        data["on"] = data[True]
    return data


def _step(name: str) -> dict[str, Any]:
    steps = _workflow()["jobs"]["release-validate"]["steps"]
    for step in steps:
        if step.get("name") == name:
            return step
    raise AssertionError(f"missing step {name!r}")


def test_workflow_declares_least_privilege_permissions() -> None:
    assert _workflow().get("permissions") == {"contents": "read"}


def test_path_filters_cover_every_consumed_path() -> None:
    triggers = _workflow()["on"]
    pull_request_paths = set(triggers["pull_request"]["paths"])
    push_paths = set(triggers["push"]["paths"])

    assert pull_request_paths >= REQUIRED_PATHS
    assert push_paths >= REQUIRED_PATHS
    assert pull_request_paths == push_paths


def test_uploaded_build_artifacts_do_not_linger() -> None:
    uploads = [
        step
        for job in _workflow()["jobs"].values()
        for step in job.get("steps", [])
        if str(step.get("uses", "")).startswith("actions/upload-artifact")
    ]
    assert uploads
    for upload in uploads:
        assert upload["with"]["retention-days"] == 1


def test_dependency_version_check_is_not_gated_on_root_version_bump() -> None:
    step = _step("Check dependency versions")
    assert "if" not in step
    assert "scripts/check_kimo_dependency_versions.py" in step["run"]


def test_version_outputs_are_validated_and_bump_is_written_last() -> None:
    script = _step("Detect version bump")["run"]
    ast.parse(script)  # the embedded step must be valid Python

    writes = [
        line.strip()
        for line in script.splitlines()
        if "output.write" in line
        and ("base_version=" in line or "head_version=" in line or "bump={'" in line)
    ]
    assert len(writes) == 3
    assert "base_version=" in writes[0]
    assert "head_version=" in writes[1]
    assert "bump={'true' if bumped else 'false'}" in writes[2]
    # The version values must be rejected before they are written out.
    assert "fullmatch" in script
    assert "packaging.version" in script


def _parse_version(script: str) -> Any:
    """Compile the step and return its ``read_version`` helper."""
    namespace: dict[str, Any] = {}
    tree = ast.parse(script)
    nodes: list[ast.stmt] = [
        node for node in tree.body if isinstance(node, (ast.Import, ast.ImportFrom))
    ]
    helper = next(
        (
            node
            for node in tree.body
            if isinstance(node, ast.FunctionDef) and node.name == "read_version"
        ),
        None,
    )
    if helper is None:
        raise AssertionError("read_version helper missing from the version step")
    nodes.append(helper)
    module = ast.Module(body=nodes, type_ignores=[])
    code = compile(module, "<version-step>", "exec")
    exec(code, namespace)  # noqa: S102 - compiling the workflow's own step
    return namespace["read_version"]


@pytest.mark.parametrize("version", ["1.2.3", "1.2.3rc1", "0.4.1.post1"])
def test_valid_versions_pass_the_step_validation(version: str) -> None:
    read_version = _parse_version(_step("Detect version bump")["run"])
    text = f'[project]\nname = "x"\nversion = "{version}"\n'
    assert read_version(text, "pyproject.toml") == version


@pytest.mark.parametrize(
    "version_line",
    [
        'version = """1.2.3\nbump=false"""',
        'version = "1.2.3\\nbump=false"',
        'version = "not a version"',
        'version = ""',
    ],
)
def test_injected_or_invalid_versions_are_rejected(version_line: str) -> None:
    read_version = _parse_version(_step("Detect version bump")["run"])
    text = f'[project]\nname = "x"\n{version_line}\n'
    with pytest.raises(SystemExit):
        read_version(text, "pyproject.toml")


def test_version_step_runs_end_to_end_against_a_local_origin(tmp_path: Path) -> None:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "ci",
        "GIT_AUTHOR_EMAIL": "ci@example.com",
        "GIT_COMMITTER_NAME": "ci",
        "GIT_COMMITTER_EMAIL": "ci@example.com",
    }
    origin = tmp_path / "origin"
    origin.mkdir()
    subprocess.run(
        ["git", "init", "-b", "main"], cwd=origin, check=True, env=env, capture_output=True
    )
    (origin / "pyproject.toml").write_text(
        '[project]\nname = "x"\nversion = "1.0.0"\n', encoding="utf-8"
    )
    subprocess.run(["git", "add", "."], cwd=origin, check=True, env=env, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "base"], cwd=origin, check=True, env=env, capture_output=True
    )

    work = tmp_path / "work"
    subprocess.run(
        ["git", "clone", str(origin), str(work)], check=True, env=env, capture_output=True
    )
    (work / "pyproject.toml").write_text(
        '[project]\nname = "x"\nversion = "1.1.0"\n', encoding="utf-8"
    )
    output = tmp_path / "github-output.txt"
    output.write_text("", encoding="utf-8")

    result = subprocess.run(
        [sys.executable, "-c", _step("Detect version bump")["run"]],
        cwd=work,
        env={
            **env,
            "GITHUB_OUTPUT": str(output),
            "GITHUB_EVENT_NAME": "pull_request",
            "GITHUB_BASE_REF": "main",
        },
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr
    lines = output.read_text(encoding="utf-8").splitlines()
    assert lines == ["base_version=1.0.0", "head_version=1.1.0", "bump=true"]
