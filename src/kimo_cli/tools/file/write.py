import os
import stat
from collections.abc import Callable
from pathlib import Path
from typing import Literal, override

from kaos import get_current_kaos
from kaos.local import LocalKaos
from kaos.path import KaosPath
from kosong.tooling import CallableTool2, ToolError, ToolReturnValue
from pydantic import BaseModel, Field

from kimo_cli.soul.agent import Runtime
from kimo_cli.soul.approval import Approval
from kimo_cli.tools.display import DisplayBlock
from kimo_cli.tools.file import FileActions
from kimo_cli.tools.file.managed_wiki import (
    ManagedWikiMutationBlocked,
    reject_managed_wiki_target,
    write_verified_text,
)
from kimo_cli.tools.file.plan_mode import inspect_plan_edit_target
from kimo_cli.tools.utils import load_desc
from kimo_cli.utils.diff import build_diff_blocks
from kimo_cli.utils.logging import logger
from kimo_cli.utils.path import is_within_workspace, kaos_path_from_user_input

_BASE_DESCRIPTION = load_desc(Path(__file__).parent / "write.md")


def _inode_identity(path: KaosPath) -> tuple[int, int] | None:
    if not isinstance(get_current_kaos(), LocalKaos):
        return None
    try:
        st = path.unsafe_to_local_path().lstat()
    except OSError:
        return None
    return st.st_dev, st.st_ino


def _is_plain_single_link(path: KaosPath, *, expected_inode: tuple[int, int] | None = None) -> bool:
    """Whether ``path`` is a regular local file (not a symlink) on the expected inode.

    Used to tell a concurrent *edit* (same inode, new bytes — including through a
    second hard link, so ``st_nlink`` is deliberately not restricted to 1) apart
    from an inode/link swap. A swap goes to ``write_verified_text`` so the caller
    gets the specific boundary error; on remote filesystems the question is moot
    and the caller keeps the generic message.
    """
    if not isinstance(get_current_kaos(), LocalKaos):
        return True
    try:
        st = path.unsafe_to_local_path().lstat()
    except OSError:
        return expected_inode is None
    if not stat.S_ISREG(st.st_mode):
        return False
    return expected_inode is None or (st.st_dev, st.st_ino) == expected_inode


class Params(BaseModel):
    path: str = Field(
        description=(
            "The path to the file to write. Absolute paths are required when writing files "
            "outside the working directory."
        )
    )
    content: str = Field(description="The content to write to the file")
    mode: Literal["overwrite", "append"] = Field(
        description=(
            "The mode to use to write to the file. "
            "Two modes are supported: `overwrite` for overwriting the whole file and "
            "`append` for appending to the end of an existing file."
        ),
        default="overwrite",
    )


class WriteFile(CallableTool2[Params]):
    name: str = "WriteFile"
    description: str = _BASE_DESCRIPTION
    params: type[Params] = Params

    def __init__(self, runtime: Runtime, approval: Approval):
        super().__init__()
        self._work_dir = runtime.builtin_args.KIMO_WORK_DIR
        self._runtime = runtime
        self._additional_dirs = runtime.additional_dirs
        self._approval = approval
        self._plan_mode_checker: Callable[[], bool] | None = None
        self._plan_file_path_getter: Callable[[], Path | None] | None = None

    def bind_plan_mode(
        self, checker: Callable[[], bool], path_getter: Callable[[], Path | None]
    ) -> None:
        """Bind plan mode state checker and plan file path getter."""
        self._plan_mode_checker = checker
        self._plan_file_path_getter = path_getter

    async def _validate_path(self, path: KaosPath) -> ToolError | None:
        """Validate that the path is safe to write."""
        resolved_path = path.canonical()

        if (
            not is_within_workspace(resolved_path, self._work_dir, self._additional_dirs)
            and not path.is_absolute()
        ):
            return ToolError(
                message=(
                    f"`{path}` is not an absolute path. "
                    "You must provide an absolute path to write a file "
                    "outside the working directory."
                ),
                brief="Invalid path",
            )
        return None

    @override
    async def __call__(self, params: Params) -> ToolReturnValue:
        # TODO: checks:
        # - check if the path may contain secrets
        if not params.path:
            return ToolError(
                message="File path cannot be empty.",
                brief="Empty file path",
            )

        try:
            p = kaos_path_from_user_input(params.path)

            if err := await self._validate_path(p):
                return err
            p = p.canonical()

            if err := reject_managed_wiki_target(p, self._runtime):
                return err

            plan_target = inspect_plan_edit_target(
                p,
                plan_mode_checker=self._plan_mode_checker,
                plan_file_path_getter=self._plan_file_path_getter,
            )
            if isinstance(plan_target, ToolError):
                return plan_target

            is_plan_file_write = plan_target.is_plan_target
            if is_plan_file_write and plan_target.plan_path is not None:
                plan_target.plan_path.parent.mkdir(parents=True, exist_ok=True)

            if not await p.parent.exists():
                return ToolError(
                    message=f"`{params.path}` parent directory does not exist.",
                    brief="Parent directory not found",
                )

            # Validate mode parameter. ``Params.mode`` is a Literal, so this is
            # defense-in-depth for callers that bypass pydantic validation.
            if params.mode not in ["overwrite", "append"]:
                return ToolError(
                    message=(
                        f"Invalid write mode: `{params.mode}`. "
                        "Mode must be either `overwrite` or `append`."
                    ),
                    brief="Invalid write mode",
                )

            file_existed = await p.exists()
            old_inode = _inode_identity(p) if file_existed else None
            old_text = None
            if file_existed:
                old_text = await p.read_text(errors="replace")

            new_text = (
                params.content if params.mode == "overwrite" else (old_text or "") + params.content
            )
            diff_blocks: list[DisplayBlock] = await build_diff_blocks(
                str(p),
                old_text or "",
                new_text,
            )

            # Plan file writes are auto-approved; other writes need approval
            if not is_plan_file_write:
                action = (
                    FileActions.EDIT
                    if is_within_workspace(p, self._work_dir, self._additional_dirs)
                    else FileActions.EDIT_OUTSIDE
                )

                # Request approval
                result = await self._approval.request(
                    self.name,
                    action,
                    f"Write file `{p}`",
                    display=diff_blocks,
                )
                if not result:
                    return result.rejection_error()

            # Approval can pause for an arbitrary length of time, so revalidate
            # the target's identity against the managed-Wiki boundary before
            # looking at its contents: containment must win over the clobber
            # check, otherwise a swap to a Wiki file reports the generic
            # "file changed" error instead of the actionable one.
            if err := reject_managed_wiki_target(p, self._runtime):
                return err

            # Approval can pause arbitrarily; a parent directory may have been
            # swapped for a symlink meanwhile. Re-resolve local symlinks and
            # re-check workspace containment.
            if (
                not is_plan_file_write
                and isinstance(get_current_kaos(), LocalKaos)
                and is_within_workspace(p, self._work_dir, self._additional_dirs)
            ):
                real_target = KaosPath(str(Path(os.path.realpath(p.unsafe_to_local_path()))))
                real_work = KaosPath(os.path.realpath(str(self._work_dir)))
                real_dirs = [KaosPath(os.path.realpath(str(d))) for d in self._additional_dirs]
                if not is_within_workspace(real_target, real_work, real_dirs):
                    return ToolError(
                        message=(
                            "Target resolves outside the workspace after approval; please retry."
                        ),
                        brief="Path changed",
                    )

            # Re-check the snapshot taken before approval: refuse to clobber
            # edits made while the approval dialog was open.
            current_text = await p.read_text(errors="replace") if await p.exists() else None
            if current_text != old_text and _is_plain_single_link(p, expected_inode=old_inode):
                return ToolError(
                    message="File changed after approval; please retry the write.",
                    brief="File changed",
                )

            # Final mutation revalidates the post-approval target through a
            # no-follow file descriptor; the earlier path check is not enough.
            await write_verified_text(
                p,
                self._runtime,
                params.content,
                append=params.mode == "append",
            )

            # Get file info for success message
            file_size = (await p.stat()).st_size
            action = "overwritten" if params.mode == "overwrite" else "appended to"
            return ToolReturnValue(
                is_error=False,
                output="",
                message=(f"File successfully {action}. Current size: {file_size} bytes."),
                display=diff_blocks,
            )

        except ManagedWikiMutationBlocked:
            return ToolError(
                message="Managed Wiki files can only be changed through the Wiki tool.",
                brief="Use Wiki tool",
            )
        except Exception as e:
            logger.warning("WriteFile failed: {path}: {error}", path=params.path, error=e)
            return ToolError(
                message=f"Failed to write to {params.path}. Error: {e}",
                brief="Failed to write file",
            )
