import asyncio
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


def _parent_identity(path: KaosPath) -> tuple[int, int] | None:
    """`(dev, ino)` of ``path``'s parent directory, when it can be stat'ed."""
    if not isinstance(get_current_kaos(), LocalKaos):
        return None
    try:
        st = path.unsafe_to_local_path().parent.stat()
    except OSError:
        return None
    return st.st_dev, st.st_ino


def _realpath(path: KaosPath) -> str | None:
    if not isinstance(get_current_kaos(), LocalKaos):
        return None
    return os.path.realpath(path.unsafe_to_local_path())


class _TargetChangedError(RuntimeError):
    """The target was replaced/deleted between approval and the final write."""


def _write_local_verified(
    path: KaosPath,
    content: str,
    *,
    append: bool,
    expected_inode: tuple[int, int] | None,
    expect_new: bool,
) -> None:
    """Write a local file through a no-follow fd on the approved inode.

    Used when no managed Wiki is configured, where ``write_verified_text``
    falls back to a plain ``write_text`` that would follow a symlink swapped in
    during approval. The opened descriptor must still be the file that was
    approved (same inode, or newly created when the snapshot saw no file).
    """
    local = path.unsafe_to_local_path()
    flags = os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0) | (os.O_APPEND if append else 0)
    try:
        if expect_new:
            fd = os.open(local, flags | os.O_CREAT | os.O_EXCL, 0o666)
        else:
            before = os.lstat(local)
            if not stat.S_ISREG(before.st_mode) or stat.S_ISLNK(before.st_mode):
                raise _TargetChangedError(f"{local} is no longer a regular file")
            if expected_inode is not None and (before.st_dev, before.st_ino) != expected_inode:
                raise _TargetChangedError(f"{local} was replaced after approval")
            fd = os.open(local, flags)
    except FileExistsError as e:
        raise _TargetChangedError(f"{local} appeared after approval") from e
    except OSError as e:
        raise _TargetChangedError(f"cannot safely open {local}: {e}") from e
    try:
        after = os.fstat(fd)
        if not stat.S_ISREG(after.st_mode):
            raise _TargetChangedError(f"{local} is no longer a regular file")
        if (
            not expect_new
            and expected_inode is not None
            and (after.st_dev, after.st_ino) != expected_inode
        ):
            raise _TargetChangedError(f"{local} was replaced after approval")
        data = content.encode("utf-8")
        if not append:
            os.ftruncate(fd, 0)
            os.lseek(fd, 0, os.SEEK_SET)
        view = memoryview(data)
        while view:
            written = os.write(fd, view)
            view = view[written:]
        os.fsync(fd)
    finally:
        os.close(fd)


def _is_plain_single_link(path: KaosPath, *, expected_inode: tuple[int, int] | None = None) -> bool:
    """Whether ``path`` is a regular local file (not a symlink) on the expected inode.

    Note: the post-approval clobber guard no longer short-circuits on this —
    existence, inode and content changes are all refused. Kept for callers that
    need the plain-file predicate.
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


def _is_managed_wiki_target(path: KaosPath, runtime: Runtime) -> bool:
    """Whether ``path`` is (or aliases) a file of the configured managed Wiki.

    A symlink alias resolves inside the root; a hard link to a Wiki file keeps
    the inode while living outside, so it is recognised by inode as well.
    """
    manager = getattr(runtime, "wiki", None)
    if manager is None:
        return False
    try:
        root = Path(manager.layout.root).resolve(strict=False)
        target = Path(str(path)).expanduser().resolve(strict=False)
    except (OSError, AttributeError):
        return False
    if target.is_relative_to(root):
        return True
    if not isinstance(get_current_kaos(), LocalKaos):
        return False
    try:
        target_stat = Path(target).lstat()
        if not stat.S_ISREG(target_stat.st_mode):
            return False
        ident = (target_stat.st_dev, target_stat.st_ino)
        for candidate in root.rglob("*"):
            try:
                candidate_stat = candidate.lstat()
            except OSError:
                continue
            if (
                stat.S_ISREG(candidate_stat.st_mode)
                and (
                    candidate_stat.st_dev,
                    candidate_stat.st_ino,
                )
                == ident
            ):
                return True
    except OSError:
        return False
    return False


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

        p: KaosPath | None = None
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
            if file_existed and not await p.is_file():
                # exists() is also true for directories, FIFOs and devices; read
                # below would block forever on a FIFO or exhaust memory on
                # /dev/zero, before the approval dialog is even shown.
                return ToolError(
                    message=f"`{params.path}` exists but is not a regular file.",
                    brief="Not a regular file",
                )
            old_inode = _inode_identity(p) if file_existed else None
            old_bytes: bytes | None = None
            old_text = None
            if file_existed:
                try:
                    old_bytes = await p.read_bytes()
                except OSError as e:
                    return ToolError(
                        message=f"Failed to read `{params.path}`. Error: {e}",
                        brief="Failed to read file",
                    )
                # Lossy decode is for display/diff only; change detection below
                # compares the raw bytes.
                old_text = await p.read_text(errors="replace")
            approved_real = _realpath(p)
            approved_parent = _parent_identity(p)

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

            # Approval can pause arbitrarily; the target or its parent may have
            # been swapped for a symlink or a different directory meanwhile.
            # Re-resolve local symlinks and re-check the approved location for
            # every local target — an absolute EDIT_OUTSIDE path approved by the
            # user is just as exposed as an in-workspace one.
            if not is_plan_file_write and isinstance(get_current_kaos(), LocalKaos):
                if approved_real is not None and _realpath(p) != approved_real:
                    return ToolError(
                        message=(
                            "Target resolves to a different location after approval; please retry."
                        ),
                        brief="Path changed",
                    )
                if approved_parent is not None and _parent_identity(p) != approved_parent:
                    return ToolError(
                        message="Target's directory changed after approval; please retry.",
                        brief="Path changed",
                    )
                if is_within_workspace(p, self._work_dir, self._additional_dirs):
                    real_target = KaosPath(str(Path(os.path.realpath(p.unsafe_to_local_path()))))
                    real_work = KaosPath(os.path.realpath(str(self._work_dir)))
                    real_dirs = [KaosPath(os.path.realpath(str(d))) for d in self._additional_dirs]
                    if not is_within_workspace(real_target, real_work, real_dirs):
                        return ToolError(
                            message=(
                                "Target resolves outside the workspace after approval; "
                                "please retry."
                            ),
                            brief="Path changed",
                        )

            # Re-check the snapshot taken before approval: refuse to clobber any
            # change made while the approval dialog was open. Compare raw bytes
            # and inode (not the lossy decoded text, where CRLF-only edits and
            # invalid-byte swaps compared equal) and treat existence/inode
            # changes as changes too, so an atomic replace by an editor during
            # approval cannot slip past the guard.
            now_exists = await p.exists()
            changed = now_exists != file_existed
            if not changed and now_exists:
                try:
                    current_bytes: bytes | None = await p.read_bytes()
                except OSError:
                    current_bytes = None
                changed = current_bytes != old_bytes
                if not changed and old_inode is not None:
                    changed = _inode_identity(p) != old_inode
            if changed:
                if _is_managed_wiki_target(p, self._runtime):
                    # Containment wins over the clobber check: a swap to a Wiki
                    # file gets the actionable Wiki error, not the generic one.
                    return ToolError(
                        message="Managed Wiki files can only be changed through the Wiki tool.",
                        brief="Use Wiki tool",
                    )
                return ToolError(
                    message="File changed after approval; please retry the write.",
                    brief="File changed",
                )

            # Final mutation revalidates the post-approval target through a
            # no-follow file descriptor; the earlier path check is not enough.
            if is_plan_file_write or getattr(self._runtime, "wiki", None) is not None:
                await write_verified_text(
                    p,
                    self._runtime,
                    params.content,
                    append=params.mode == "append",
                )
            else:
                try:
                    await asyncio.to_thread(
                        _write_local_verified,
                        p,
                        params.content,
                        append=params.mode == "append",
                        expected_inode=old_inode,
                        expect_new=not file_existed,
                    )
                except _TargetChangedError as e:
                    logger.warning("WriteFile target changed after approval: {error}", error=e)
                    return ToolError(
                        message="File changed after approval; please retry the write.",
                        brief="File changed",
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

        except ManagedWikiMutationBlocked as e:
            # Not every blocked write is a Wiki-containment refusal: the
            # verified-write helper also raises this for symlinks, multiply-linked
            # inodes, non-regular targets and plain open failures. Only report
            # the Wiki policy when the target really is inside the managed Wiki.
            if p is not None and _is_managed_wiki_target(p, self._runtime):
                return ToolError(
                    message="Managed Wiki files can only be changed through the Wiki tool.",
                    brief="Use Wiki tool",
                )
            return ToolError(
                message=f"Failed to write to {params.path}. Error: {e}",
                brief="Failed to write file",
            )
        except Exception as e:
            logger.warning("WriteFile failed: {path}: {error}", path=params.path, error=e)
            return ToolError(
                message=f"Failed to write to {params.path}. Error: {e}",
                brief="Failed to write file",
            )
