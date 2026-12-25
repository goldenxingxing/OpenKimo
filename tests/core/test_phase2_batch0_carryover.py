"""Phase-2 batch 0: the carryover requirement must fail closed.

`carryover` on PyPI is an unrelated project that publishes 0.1.1 and 0.2.0, so
the old `>=0.1.0,<0.2` range could still resolve to the wrong package and crash
at `from carryover import fold_text`.  Pin the workspace version exactly and
keep the dependency-version checker aware of it.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _load_dep_script():
    spec = importlib.util.spec_from_file_location(
        "phase2_batch0_dep_versions", ROOT / "scripts/check_kimo_dependency_versions.py"
    )
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _run_main(script, argv: list[str]) -> int:
    old = sys.argv
    sys.argv = ["check_kimo_dependency_versions.py", *argv]
    try:
        return script.main()
    finally:
        sys.argv = old


def _write_pyproject(path: Path, version: str, deps: list[str] | None = None) -> None:
    lines = ["[project]", 'name = "x"', f'version = "{version}"']
    if deps is not None:
        quoted = ", ".join(f'"{dep}"' for dep in deps)
        lines.append(f"dependencies = [{quoted}]")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_root_pyproject_exactly_pins_carryover() -> None:
    root = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert '"carryover==0.1.0"' in root
    # A range that includes PyPI's unrelated 0.1.1 must not come back.
    assert "carryover>=0.1.0" not in root


def test_dep_check_rejects_mismatched_carryover(tmp_path: Path, capsys) -> None:
    script = _load_dep_script()
    root = tmp_path / "root.toml"
    _write_pyproject(root, "1.0.0", ["kosong==0.55.0", "pykaos==0.1.0", "carryover==0.1.0"])
    kosong = tmp_path / "kosong.toml"
    _write_pyproject(kosong, "0.55.0")
    kaos = tmp_path / "kaos.toml"
    _write_pyproject(kaos, "0.1.0")
    carryover = tmp_path / "carryover.toml"
    _write_pyproject(carryover, "0.2.0")

    code = _run_main(
        script,
        [
            "--root-pyproject",
            str(root),
            "--kosong-pyproject",
            str(kosong),
            "--pykaos-pyproject",
            str(kaos),
            "--carryover-pyproject",
            str(carryover),
        ],
    )
    assert code == 1
    assert "carryover version mismatch" in capsys.readouterr().err


def test_dep_check_accepts_matching_carryover(tmp_path: Path, capsys) -> None:
    script = _load_dep_script()
    root = tmp_path / "root.toml"
    _write_pyproject(root, "1.0.0", ["kosong==0.55.0", "pykaos==0.1.0", "carryover==0.1.0"])
    other = tmp_path / "other.toml"
    _write_pyproject(other, "0.55.0")
    kaos = tmp_path / "kaos.toml"
    _write_pyproject(kaos, "0.1.0")
    carryover = tmp_path / "carryover.toml"
    _write_pyproject(carryover, "0.1.0")

    code = _run_main(
        script,
        [
            "--root-pyproject",
            str(root),
            "--kosong-pyproject",
            str(other),
            "--pykaos-pyproject",
            str(kaos),
            "--carryover-pyproject",
            str(carryover),
        ],
    )
    assert code == 0
    assert "dependencies match" in capsys.readouterr().out


@pytest.mark.parametrize(
    "workflow",
    [".github/workflows/ci-kimo-cli.yml", ".github/workflows/release-kimo-cli.yml"],
)
def test_workflows_pass_carryover_to_dep_check(workflow: str) -> None:
    text = (ROOT / workflow).read_text(encoding="utf-8")
    assert "scripts/check_kimo_dependency_versions.py" in text
    assert "--carryover-pyproject packages/carryover/pyproject.toml" in text
