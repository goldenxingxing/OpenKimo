"""Regression tests for OCR fix package pkg_037 (file filter + frontmatter)."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from kimo_cli.utils.frontmatter import parse_frontmatter, strip_frontmatter

# ---------------------------------------------------------------------------
# C0168: pathological YAML nesting is reported as invalid frontmatter
# ---------------------------------------------------------------------------


def test_deeply_nested_yaml_raises_value_error() -> None:
    nested = "[" * 5000 + "]" * 5000
    text = f"---\na: {nested}\n---\nbody\n"

    with pytest.raises(ValueError, match="Invalid frontmatter YAML."):
        parse_frontmatter(text)


# ---------------------------------------------------------------------------
# C1171 / C1172: only an unindented `---` closes the frontmatter block
# ---------------------------------------------------------------------------


def test_indented_dashes_inside_a_block_scalar_do_not_close_frontmatter() -> None:
    text = "---\ntitle: demo\nbody: |\n  line\n  ---\n  more\n---\n# Body\n"

    assert parse_frontmatter(text) == {"title": "demo", "body": "line\n---\nmore"}
    assert strip_frontmatter(text) == "# Body\n"


# ---------------------------------------------------------------------------
# C1168 / C1169 / C1170: git listings agree on decoding and traversal
# ---------------------------------------------------------------------------


def _init_git(root: Path) -> None:
    for cmd in (
        ["git", "init"],
        ["git", "config", "user.email", "t@t.com"],
        ["git", "config", "user.name", "T"],
        ["git", "add", "-A"],
        ["git", "commit", "-m", "init"],
    ):
        subprocess.run(cmd, cwd=root, capture_output=True, check=True)


@pytest.fixture
def git_repo(tmp_path: Path) -> Path:
    (tmp_path / "main.py").write_text("print(1)", encoding="utf-8")
    _init_git(tmp_path)
    return tmp_path


def test_all_git_listings_use_the_same_decoding_and_traversal(
    git_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kimo_cli.utils import file_filter

    calls: list[list[str]] = []
    real_run = subprocess.run

    def recording_run(cmd, *args, **kwargs):  # type: ignore[no-untyped-def]
        calls.append(list(cmd))
        if kwargs.get("text"):
            assert kwargs.get("encoding") == "utf-8", cmd
            assert kwargs.get("errors") == "replace", cmd
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(file_filter.subprocess, "run", recording_run)

    paths = file_filter.list_files_git(git_repo)

    assert paths is not None
    assert "main.py" in paths
    assert calls, "expected git ls-files invocations"
    for cmd in calls:
        assert "--recurse-submodules" not in cmd


def test_failed_deleted_query_is_reported_as_failure_not_empty(
    git_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kimo_cli.utils import file_filter

    def failing_deleted_query(cmd, *args, **kwargs):  # type: ignore[no-untyped-def]
        if "--deleted" in cmd:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="boom")
        return real_run(cmd, *args, **kwargs)

    real_run = subprocess.run
    monkeypatch.setattr(file_filter.subprocess, "run", failing_deleted_query)

    # A failed deletion query cannot be treated as "nothing is deleted".
    assert file_filter.list_files_git(git_repo) is None
    assert file_filter._git_deleted_files(git_repo) is None
