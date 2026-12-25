from __future__ import annotations

import os
import stat
from collections.abc import Callable
from pathlib import Path
from typing import override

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

_BASE_DESCRIPTION = load_desc(Path(__file__).parent / "replace.md")


class Edit(BaseModel):
    old: str = Field(
        min_length=1,
        description="The old string to replace. Can be multi-line. Must not be empty.",
    )
    new: str = Field(description="The new string to replace with. Can be multi-line.")
    replace_all: bool = Field(description="Whether to replace all occurrences.", default=False)


class Params(BaseModel):
    path: str = Field(
        description=(
            "The path to the file to edit. Absolute paths are required when editing files "
            "outside the working directory."
        )
    )
    edit: Edit | list[Edit] = Field(
        description=(
            "The edit(s) to apply to the file. "
            "You can provide a single edit or a list of edits here."
        )
    )


class StrReplaceFile(CallableTool2[Params]):
    name: str = "StrReplaceFile"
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
        """Validate that the path is safe to edit."""
        resolved_path = path.canonical()

        if (
            not is_within_workspace(resolved_path, self._work_dir, self._additional_dirs)
            and not path.is_absolute()
        ):
            return ToolError(
                message=(
                    f"`{path}` is not an absolute path. "
                    "You must provide an absolute path to edit a file "
                    "outside the working directory."
                ),
                brief="Invalid path",
            )
        return None

    def _apply_edit(self, content: str, edit: Edit) -> str:
        """Apply a single edit to the content."""
        if edit.replace_all:
            return content.replace(edit.old, edit.new)
        else:
            return content.replace(edit.old, edit.new, 1)

    @override
    async def __call__(self, params: Params) -> ToolReturnValue:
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

            is_plan_file_edit = plan_target.is_plan_target

            if not await p.exists():
                if is_plan_file_edit:
                    return ToolError(
                        message=(
                            "The current plan file does not exist yet. "
                            "Use WriteFile to create it before calling StrReplaceFile."
                        ),
                        brief="Plan file not created",
                    )
                return ToolError(
                    message=f"`{params.path}` does not exist.",
                    brief="File not found",
                )
            if not await p.is_file():
                return ToolError(
                    message=f"`{params.path}` is not a file.",
                    brief="Invalid path",
                )

            # Read strictly as UTF-8: `errors="replace"` would silently mangle
            # invalid bytes far from the edit once the full content is written back.
            try:
                content = await p.read_text()
            except UnicodeDecodeError:
                return ToolError(
                    message=f"`{p}` is not valid UTF-8; refusing to edit to avoid corrupting it.",
                    brief="Non-UTF-8 file",
                )

            original_content = content
            edits = [params.edit] if isinstance(params.edit, Edit) else params.edit

            # Apply all edits, counting the replacements actually performed. An edit
            # whose old text is not found is not silently skipped: the whole call
            # fails before writing so the caller is never told it succeeded.
            total_replacements = 0
            unmatched: list[str] = []
            for index, edit in enumerate(edits, start=1):
                matched = content.count(edit.old)
                if matched == 0:
                    unmatched.append(f"edit {index}: {edit.old!r}")
                    continue
                total_replacements += matched if edit.replace_all else 1
                content = self._apply_edit(content, edit)
            if unmatched:
                if total_replacements == 0:
                    return ToolError(
                        message=(
                            "No replacements were made. The old string was not found in the file."
                        ),
                        brief="No replacements made",
                    )
                return ToolError(
                    message=(
                        "No changes were written: the old text of "
                        + "; ".join(unmatched)
                        + " was not found in the file (after earlier edits in this call)."
                    ),
                    brief="Edit did not match",
                )

            # Check if any changes were made
            if content == original_content:
                if total_replacements == 0:
                    return ToolError(
                        message=(
                            "No replacements were made. The old string was not found in the file."
                        ),
                        brief="No replacements made",
                    )
                return ToolError(
                    message="Edits matched but resulted in no net change to the file.",
                    brief="No net change",
                )

            diff_blocks: list[DisplayBlock] = await build_diff_blocks(
                str(p), original_content, content
            )

            action = (
                FileActions.EDIT
                if is_within_workspace(p, self._work_dir, self._additional_dirs)
                else FileActions.EDIT_OUTSIDE
            )

            # Plan file edits are auto-approved; all other edits need approval.
            if not is_plan_file_edit:
                result = await self._approval.request(
                    self.name,
                    action,
                    f"Edit file `{p}`",
                    display=diff_blocks,
                )
                if not result:
                    return result.rejection_error()

            # The content was snapshotted before the approval prompt, which can wait a
            # long time. Refuse to overwrite if the file changed meanwhile, so edits
            # made in an editor or by another process are not clobbered silently.
            # A target that is now a link is left to write_verified_text, which rejects
            # it with a more specific error.
            check_stale = True
            try:
                info = os.lstat(p.unsafe_to_local_path())
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    check_stale = False
            except Exception:
                check_stale = True
            if check_stale:
                try:
                    current_content = await p.read_text()
                except UnicodeDecodeError:
                    return ToolError(
                        message=f"`{p}` is no longer valid UTF-8; refusing to overwrite it.",
                        brief="Non-UTF-8 file",
                    )
                if current_content != original_content:
                    return ToolError(
                        message=(
                            f"`{p}` changed on disk while this edit was pending; refusing to "
                            "overwrite it with the stale snapshot. Re-read the file and retry."
                        ),
                        brief="File changed",
                    )

            # Final mutation revalidates the post-approval target through a
            # no-follow file descriptor; the earlier path check is not enough.
            await write_verified_text(p, self._runtime, content)

            return ToolReturnValue(
                is_error=False,
                output="",
                message=(
                    f"File successfully edited. "
                    f"Applied {len(edits)} edit(s) with {total_replacements} total replacement(s)."
                ),
                display=diff_blocks,
            )

        except ManagedWikiMutationBlocked:
            return ToolError(
                message="Managed Wiki files can only be changed through the Wiki tool.",
                brief="Use Wiki tool",
            )
        except Exception as e:
            logger.warning("StrReplaceFile failed: {path}: {error}", path=params.path, error=e)
            return ToolError(
                message=f"Failed to edit. Error: {e}",
                brief="Failed to edit file",
            )
