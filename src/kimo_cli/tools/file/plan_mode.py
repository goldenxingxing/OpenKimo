from __future__ import annotations

import os
import stat
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from kaos.path import KaosPath
from kosong.tooling import ToolError


def _is_trusted_plan_path(plan_path: Path) -> bool:
    """Whether *plan_path* can be trusted as the real plan artifact.

    ``KaosPath.canonical()`` is lexical only (it does not resolve symlinks),
    so a symlinked plan file — or a symlinked ancestor directory such as
    ``~/.kimo/plans`` — still compares equal while the write lands on another
    file. Only a regular, single-link file reached without any symlink is
    accepted; a path that does not exist yet is fine, since the write creates
    it at that exact location.
    """
    try:
        lexical = Path(os.path.abspath(plan_path))
        resolved = Path(os.path.realpath(plan_path))
    except OSError:
        return False
    if resolved != lexical:
        return False
    try:
        st = os.lstat(plan_path)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return stat.S_ISREG(st.st_mode) and st.st_nlink == 1


@dataclass(frozen=True)
class PlanEditTarget:
    active: bool
    plan_path: Path | None
    is_plan_target: bool


def inspect_plan_edit_target(
    path: KaosPath,
    *,
    plan_mode_checker: Callable[[], bool] | None,
    plan_file_path_getter: Callable[[], Path | None] | None,
) -> PlanEditTarget | ToolError:
    """Resolve whether a file edit is targeting the current plan artifact."""
    if plan_mode_checker is None or not plan_mode_checker():
        return PlanEditTarget(active=False, plan_path=None, is_plan_target=False)

    plan_path = plan_file_path_getter() if plan_file_path_getter is not None else None
    if plan_path is None:
        return ToolError(
            message="Plan mode is active, but the current plan file is unavailable.",
            brief="Plan file unavailable",
        )

    if not _is_trusted_plan_path(plan_path):
        return ToolError(
            message=(
                "Plan mode is active, but the current plan file path is not a regular "
                f"file reachable without symlinks: `{plan_path}`."
            ),
            brief="Plan file unavailable",
        )

    canonical_plan_path = KaosPath(str(plan_path)).canonical()
    # Canonicalize both sides: callers may pass a relative path or one with
    # `..` segments (the edit tools canonicalize after this check).
    canonical_target = (
        path.canonical() if isinstance(path, KaosPath) else KaosPath(str(path)).canonical()
    )
    # Compare the KaosPath objects, not their str(): on Windows the equality is
    # case-insensitive (PureWindowsPath), matching what the OS considers the
    # same file.
    if canonical_target != canonical_plan_path:
        return ToolError(
            message=(
                "Plan mode is active. You may only edit the current plan file: "
                f"`{canonical_plan_path}`."
            ),
            brief="Plan mode restriction",
        )

    return PlanEditTarget(active=True, plan_path=plan_path, is_plan_target=True)
