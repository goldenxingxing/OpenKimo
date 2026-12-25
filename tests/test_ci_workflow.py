from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CI_WORKFLOW = ROOT / ".github" / "workflows" / "ci.yml"


def _workflow_text() -> str:
    return CI_WORKFLOW.read_text(encoding="utf-8")


def test_backend_ruff_checks_the_whole_repository() -> None:
    """Widened from src/kimo_cli/wiki + tests/wiki.

    The narrow scope was right while only the wiki feature was clean. It is
    also why six lint errors and thirteen unformatted files accumulated
    everywhere else — including in memory/ and vis/, where this fork does most
    of its work. The repository is clean now, so the check covers it.

    The cost is real and belongs in writing: a sync from upstream can bring
    code that has never been through this configuration, and the fix is a
    format pass on the merge rather than narrowing this again.
    """
    workflow = _workflow_text()

    assert "run: uv run ruff check src tests benchmarks" in workflow
    assert "run: uv run ruff format --check src tests benchmarks" in workflow
    assert "exit-zero" not in workflow


def test_backend_runs_the_single_test_suite_on_the_shipped_interpreter() -> None:
    """The duplicate kimo-cli-tests job ran the exact same `pytest tests` as
    backend under the same UV_PYTHON=3.12 and PYTEST_ADDOPTS; it was removed so
    a five-minute copy no longer delays or duplicates feedback. Keep the
    interpreter assertion and the real suite inside backend."""
    workflow = _workflow_text()

    assert "kimo-cli-tests:" not in workflow
    assert "needs: [frontend, backend]" in workflow
    assert (
        "run: .venv/bin/python -m pytest tests -v --tb=short --inline-snapshot=disable" in workflow
    )
    assert 'UV_PYTHON: "3.12"' in workflow
    assert "assert sys.version_info[:2] == (3, 12)" in workflow


def test_outer_tests_run_from_the_outer_repository_root() -> None:
    workflow = _workflow_text()

    assert (
        "run: .venv/bin/python -m pytest tests -v --tb=short --inline-snapshot=disable" in workflow
    )
    assert "working-directory: ." in workflow
    assert "uv run pytest ../tests/" not in workflow
