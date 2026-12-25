from __future__ import annotations

import argparse
import re
import sys
import tomllib
from pathlib import Path


def load_project_table(pyproject_path: Path) -> dict:
    with pyproject_path.open("rb") as handle:
        data = tomllib.load(handle)

    project = data.get("project")
    if not isinstance(project, dict):
        raise ValueError(f"Missing [project] table in {pyproject_path}")

    return project


def load_project_version(pyproject_path: Path) -> str:
    project = load_project_table(pyproject_path)
    version = project.get("version")
    if not isinstance(version, str) or not version:
        raise ValueError(f"Missing project.version in {pyproject_path}")
    return version


def find_pinned_dependency(deps: list[str], name: str) -> str | None:
    # The trailing lookahead keeps a longer distribution name that merely starts
    # with `name` (e.g. `kosong-extra==1.0`) from matching.
    pattern = re.compile(rf"^{re.escape(name)}(?:\[[^\]]+\])?(?![A-Za-z0-9_.-])(.+)$")
    for dep in deps:
        if not isinstance(dep, str):
            continue
        match = pattern.match(dep)
        if not match:
            continue
        # Drop any PEP 508 environment marker (`; python_version >= "3.12"`)
        # before reading the pinned version.
        spec = match.group(1).split(";", 1)[0].strip()
        pinned = re.match(r"^==\s*(.+)$", spec)
        if pinned:
            return pinned.group(1)
        return None
    return None


def main() -> int:
    parser = argparse.ArgumentParser(description="Validate kimo-cli dependency versions.")
    parser.add_argument("--root-pyproject", type=Path, required=True)
    parser.add_argument("--kosong-pyproject", type=Path, required=True)
    parser.add_argument("--pykaos-pyproject", type=Path, required=True)
    parser.add_argument("--carryover-pyproject", type=Path, default=None)
    args = parser.parse_args()

    try:
        root_project = load_project_table(args.root_pyproject)
    except (OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    deps = root_project.get("dependencies", [])
    if not isinstance(deps, list):
        print(
            f"error: project.dependencies must be a list in {args.root_pyproject}",
            file=sys.stderr,
        )
        return 1
    if any(not isinstance(dep, str) for dep in deps):
        print(
            f"error: project.dependencies must contain only strings in {args.root_pyproject}",
            file=sys.stderr,
        )
        return 1

    errors: list[str] = []
    checked = [
        ("kosong", args.kosong_pyproject),
        ("pykaos", args.pykaos_pyproject),
    ]
    if args.carryover_pyproject is not None:
        # `carryover` collides with an unrelated project on PyPI; keeping the
        # exact pin in sync with the workspace version is what makes that pin
        # fail closed instead of installing the wrong package.
        checked.append(("carryover", args.carryover_pyproject))
    for name, pyproject_path in checked:
        try:
            package_version = load_project_version(pyproject_path)
        except (OSError, ValueError) as exc:
            errors.append(str(exc))
            continue

        pinned_version = find_pinned_dependency(deps, name)
        if pinned_version is None:
            errors.append(f"Missing pinned dependency for {name} in {args.root_pyproject}.")
            continue

        if pinned_version != package_version:
            errors.append(
                f"{name} version mismatch: root depends on {pinned_version}, "
                f"but {pyproject_path} has {package_version}."
            )

    if errors:
        for error in errors:
            print(f"error: {error}", file=sys.stderr)
        return 1

    print("ok: kimo-cli dependencies match workspace package versions")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
