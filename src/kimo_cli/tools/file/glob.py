"""Glob tool implementation."""

from pathlib import Path
from typing import override

from kaos.path import KaosPath
from kosong.tooling import CallableTool2, ToolError, ToolOk, ToolReturnValue
from pydantic import BaseModel, Field

from kimo_cli.soul.agent import Runtime
from kimo_cli.tools.utils import load_desc
from kimo_cli.utils.logging import logger
from kimo_cli.utils.path import (
    is_within_directory,
    is_within_workspace,
    kaos_path_from_user_input,
    list_directory,
)

MAX_MATCHES = 1000
GLOB_DESC_PATH = Path(__file__).parent / "glob.md"
WINDOWS_PATH_HINT = (
    "On Windows, the `directory` parameter accepts both Windows native paths "
    "(`C:\\Users\\foo`) and POSIX-style paths (`/c/Users/foo`, "
    "`/cygdrive/c/Users/foo`). Returned paths are in Windows native form with "
    "backslashes (NOT POSIX) — convert to forward slashes before using them "
    "in Shell commands."
)


def _description_for_os(os_kind: str) -> str:
    return load_desc(
        GLOB_DESC_PATH,
        {
            "MAX_MATCHES": str(MAX_MATCHES),
            "WINDOWS_PATH_HINT": WINDOWS_PATH_HINT if os_kind == "Windows" else "",
        },
    )


def _is_recursive_root_pattern(pattern: str) -> bool:
    """True when the first meaningful pattern segment is a recursive ``**``.

    Leading ``.`` (and empty) segments are skipped: pathlib normalizes them away, so
    ``./**/*.py`` runs the same whole-tree search as ``**/*.py``.
    """
    for segment in pattern.replace("\\", "/").split("/"):
        if segment in {"", "."}:
            continue
        return segment.startswith("**")
    return False


class Params(BaseModel):
    pattern: str = Field(description=("Glob pattern to match files/directories."))
    directory: str | None = Field(
        description=(
            "Absolute path to the directory to search in (defaults to working directory)."
        ),
        default=None,
    )
    include_dirs: bool = Field(
        description="Whether to include directories in results.",
        default=True,
    )


class Glob(CallableTool2[Params]):
    name: str = "Glob"
    description: str = _description_for_os("")
    params: type[Params] = Params

    def __init__(self, runtime: Runtime) -> None:
        super().__init__(description=_description_for_os(runtime.environment.os_kind))
        self._work_dir = runtime.builtin_args.KIMO_WORK_DIR
        self._additional_dirs = runtime.additional_dirs
        self._skills_dirs = runtime.skills_dirs

    async def _validate_pattern(self, pattern: str) -> ToolError | None:
        """Validate that the pattern is safe to use."""
        if _is_recursive_root_pattern(pattern):
            ls_result = await list_directory(self._work_dir)
            return ToolError(
                output=ls_result,
                message=(
                    f"Pattern `{pattern}` starts with '**' which is not allowed. "
                    "This would recursively search all directories and may include large "
                    "directories like `node_modules`. Use more specific patterns instead. "
                    "For your convenience, a list of all files and directories in the "
                    "top level of the working directory is provided below."
                ),
                brief="Unsafe pattern",
            )
        return None

    async def _validate_directory(self, directory: KaosPath) -> ToolError | None:
        """Validate that the directory is safe to search."""
        resolved_dir = directory.canonical()

        # Allow directories within the workspace (work_dir or additional dirs)
        if is_within_workspace(resolved_dir, self._work_dir, self._additional_dirs):
            return None

        # Allow directories within any discovered skills root
        if any(is_within_directory(resolved_dir, d) for d in self._skills_dirs):
            return None

        return ToolError(
            message=(
                f"`{directory}` is outside the workspace. "
                "You can only search within the working directory, "
                "additional directories, and skills directories."
            ),
            brief="Directory outside workspace",
        )

    @override
    async def __call__(self, params: Params) -> ToolReturnValue:
        # Split into two guarded stages: "the arguments are wrong" and "the search
        # blew up" produce different messages now, instead of one blanket
        # "Glob failed" that said nothing about which stage raised.
        try:
            # Validate pattern safety
            pattern_error = await self._validate_pattern(params.pattern)
            if pattern_error:
                return pattern_error

            dir_path = (
                kaos_path_from_user_input(params.directory) if params.directory else self._work_dir
            )

            if not dir_path.is_absolute():
                return ToolError(
                    message=(
                        f"`{params.directory}` is not an absolute path. "
                        "You must provide an absolute path to search."
                    ),
                    brief="Invalid directory",
                )

            # Validate directory safety
            dir_error = await self._validate_directory(dir_path)
            if dir_error:
                return dir_error

            if not await dir_path.exists():
                return ToolError(
                    message=f"`{dir_path}` does not exist.",
                    brief="Directory not found",
                )
            if not await dir_path.is_dir():
                return ToolError(
                    message=f"`{dir_path}` is not a directory.",
                    brief="Invalid directory",
                )
        except Exception as e:
            logger.warning(
                "Glob argument validation failed: pattern={pattern}: {error}",
                pattern=params.pattern,
                error=e,
            )
            return ToolError(
                message=f"Failed to search for pattern {params.pattern}. Error: {e}",
                brief="Glob failed",
            )

        try:
            # Perform the glob search - users can use ** directly in pattern
            matches: list[KaosPath] = []
            root = dir_path.canonical()
            async for match in dir_path.glob(params.pattern):
                # A pattern containing '..' can produce a path outside the
                # validated directory; relative_to() at output time does not
                # reject it. Only advertise matches inside the root.
                if not is_within_directory(match.canonical(), root):
                    continue
                matches.append(match)

            # Filter out directories if not requested
            if not params.include_dirs:
                matches = [p for p in matches if await p.is_file()]

            # Sort for consistent output
            matches.sort()

            # Limit matches
            message = (
                f"Found {len(matches)} matches for pattern `{params.pattern}`."
                if len(matches) > 0
                else f"No matches found for pattern `{params.pattern}`."
            )
            if len(matches) > MAX_MATCHES:
                matches = matches[:MAX_MATCHES]
                message += (
                    f" Only the first {MAX_MATCHES} matches are returned. "
                    "You may want to use a more specific pattern."
                )

            outputs: list[str] = []
            for match_path in matches:
                try:
                    relative = match_path.relative_to(dir_path)
                except ValueError:
                    # A backend may return normalized paths that are not lexically
                    # under `dir_path`; fall back to the canonical root instead of
                    # letting one path abort the whole listing.
                    try:
                        relative = match_path.canonical().relative_to(root)
                    except ValueError:
                        continue
                outputs.append(str(relative))
            return ToolOk(
                output="\n".join(outputs),
                message=message,
            )

        except Exception as e:
            logger.warning(
                "Glob search failed: pattern={pattern}: {error}", pattern=params.pattern, error=e
            )
            return ToolError(
                message=f"Failed to search for pattern {params.pattern}. Error: {e}",
                brief="Glob failed",
            )
