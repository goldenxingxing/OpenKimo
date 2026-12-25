"""Filesystem checkpoints: git snapshots of the workspace at each checkpoint.

Closes the TODO in ``denwarenji.py`` — a D-Mail revert now restores the
workspace to the state it had at the target checkpoint, not just the
conversation. Adapted from QwenPaw's ``checkpoints`` module (workspace git
snapshots + transactional restore), scaled down to OpenKimo's shape.

Conservative by design:

- the checkpointer only manages a repo it auto-created in the workspace. A
  pre-existing ``.git`` is left completely alone (no checkpoint commits in
  the user's history) and filesystem checkpointing disables itself;
- every failure is fail-open and logged: filesystem checkpointing must never
  break the agent loop. A failed snapshot degrades to today's behavior
  (conversation-only revert).

Snapshots are keyed by conversation checkpoint id, which the context numbers
in increasing order and continues after a revert (the rebuilt file replays
the checkpoint markers), so after a revert to checkpoint N only entries > N
are pruned.

The workspace is ``KIMO_WORK_DIR`` when set (the sandbox contract) and the
process cwd otherwise (terminal CLI on the host).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import signal
import tempfile
from collections.abc import Callable
from pathlib import Path

from kimo_cli.utils.logging import logger

try:  # POSIX advisory lock for cross-process snapshot-map updates
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]

_GIT_IDENTITY = [
    "-c",
    "user.name=OpenKimo Checkpointer",
    "-c",
    "user.email=checkpointer@openkimo.local",
    "-c",
    "commit.gpgsign=false",
]

_SNAPSHOT_TAG = "kimo-checkpoint"

# Written inside .git only when this class itself initialised the repository, so
# a restarted/forked instance can tell its own repo from a user's.
_OWNERSHIP_MARKER = "kimo-checkpoints.owner"


class FsCheckpointer:
    """Async git snapshot/restore of the workspace keyed by checkpoint id."""

    def __init__(self, workspace: Path):
        self._workspace = workspace
        # Inside .git so `git add -A` never tracks it, and so the map lives
        # with the commits it points at. Restarting the process (or forking a
        # session) must not lose the checkpoint -> HEAD association: without
        # it a D-Mail revert only rolls back the conversation.
        self._snapshot_file = workspace / ".git" / "kimo-checkpoints.json"
        self._snapshots: dict[int, str] = {}
        self._load_snapshots()
        self._usable: bool | None = None
        """Lazy tri-state: None = not probed yet; False = disabled."""
        self._managed_repo = False
        # Serialises the one-time probe so a concurrent caller awaits the real
        # outcome instead of observing a transient value.
        self._probe_lock = asyncio.Lock()

    @property
    def _ownership_marker(self) -> Path:
        return self._workspace / ".git" / _OWNERSHIP_MARKER

    def _read_snapshot_file(self) -> dict[int, str]:
        """Read the persisted map, skipping malformed entries one by one."""
        try:
            raw = json.loads(self._snapshot_file.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError, TypeError) as e:
            # A file we cannot read is the same fail-open behaviour as a missing
            # snapshot, but it must not be silent: the mappings are lost.
            logger.warning(
                "Ignoring unreadable filesystem snapshot map {path}: {error}",
                path=self._snapshot_file,
                error=e,
            )
            return {}
        if not isinstance(raw, dict):
            logger.warning(
                "Ignoring malformed filesystem snapshot map {path}",
                path=self._snapshot_file,
            )
            return {}
        snapshots: dict[int, str] = {}
        for key, value in raw.items():
            if not isinstance(value, str):
                continue
            try:
                snapshot_id = int(key)
            except (TypeError, ValueError):
                logger.warning("Ignoring malformed filesystem snapshot key {key!r}", key=key)
                continue
            snapshots[snapshot_id] = value
        return snapshots

    def _load_snapshots(self) -> None:
        self._snapshots = self._read_snapshot_file()

    def _save_snapshots(self, snapshots: dict[int, str] | None = None) -> None:
        snapshots = self._snapshots if snapshots is None else snapshots
        try:
            self._snapshot_file.parent.mkdir(parents=True, exist_ok=True)
            payload = json.dumps({str(k): v for k, v in snapshots.items()})
            # Write to a sibling temp file and atomically replace: truncating the
            # real file in place leaves torn JSON on a crash, and the next load
            # silently drops every mapping.
            fd, tmp_name = tempfile.mkstemp(
                dir=str(self._snapshot_file.parent),
                prefix=".kimo-checkpoints.",
                suffix=".tmp",
            )
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    f.write(payload)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp_name, self._snapshot_file)
            except BaseException:
                with contextlib.suppress(OSError):
                    os.unlink(tmp_name)
                raise
        except OSError as e:
            logger.warning("Could not persist filesystem snapshots: {error}", error=e)

    def _update_snapshots(self, mutate: Callable[[dict[int, str]], dict[int, str]]) -> None:
        """Read-modify-write the persisted map under a best-effort file lock.

        Overlapping instances on the same workspace would otherwise overwrite
        each other's updates with their stale in-memory copy.
        """
        try:
            if fcntl is None:
                self._apply_snapshot_update(mutate)
                return
            self._snapshot_file.parent.mkdir(parents=True, exist_ok=True)
            lock_path = self._snapshot_file.with_name("kimo-checkpoints.lock")
            with open(lock_path, "a+") as lock_file:
                with contextlib.suppress(OSError):
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
                self._apply_snapshot_update(mutate)
        except OSError as e:
            logger.warning("Could not update filesystem snapshots: {error}", error=e)

    def _apply_snapshot_update(self, mutate: Callable[[dict[int, str]], dict[int, str]]) -> None:
        fresh = self._read_snapshot_file()
        updated = mutate(fresh)
        self._snapshots = updated
        self._save_snapshots(updated)

    # ── public API ───────────────────────────────────────────────────────────

    async def snapshot(self, checkpoint_id: int) -> None:
        """Commit the workspace and map `checkpoint_id` to the resulting HEAD.

        No-op (logged) when disabled, when nothing changed and no HEAD exists
        yet, or on any git failure.
        """
        if not await self._ensure_usable():
            return
        try:
            await self._git("add", "-A")
            # --allow-empty: every checkpoint gets its own commit, so an
            # unchanged (or brand-new empty) workspace still maps to a valid
            # restore point instead of silently taking the previous HEAD.
            await self._git("commit", "--allow-empty", "-m", f"{_SNAPSHOT_TAG} {checkpoint_id}")
            head = await self._git("rev-parse", "HEAD")
        except Exception as e:
            # A snapshot that cannot be taken must not break the loop.
            logger.warning(
                "Filesystem snapshot for checkpoint {id} failed: {error}",
                id=checkpoint_id,
                error=e,
            )
            return
        self._update_snapshots(lambda snapshots: {**snapshots, checkpoint_id: head})
        logger.debug(
            "Filesystem snapshot for checkpoint {id}: {head}",
            id=checkpoint_id,
            head=head[:12],
        )

    async def restore(self, checkpoint_id: int) -> bool:
        """Reset the workspace to its snapshot for `checkpoint_id`.

        Returns True when a restore was performed. Untracked files are only
        removed in a checkpointer-managed repo; in no other repo do we ever
        operate.
        """
        if not await self._ensure_usable():
            return False
        head = self._snapshots.get(checkpoint_id)
        if head is None:
            logger.warning(
                "No filesystem snapshot for checkpoint {id}; files not restored",
                id=checkpoint_id,
            )
            return False
        try:
            await self._git("reset", "--hard", head)
        except Exception as e:
            logger.warning(
                "Filesystem restore to checkpoint {id} failed: {error}",
                id=checkpoint_id,
                error=e,
            )
            return False
        if self._managed_repo:
            try:
                await self._git("clean", "-fd")
            except Exception as e:
                # `reset --hard` already moved HEAD and the tracked files back to
                # the snapshot: the restore happened. Only untracked files may
                # remain. Reporting False here would contradict the contract
                # below and skip pruning the now-unreachable snapshots.
                logger.warning(
                    "Filesystem restore to checkpoint {id} restored tracked files, but "
                    "'git clean -fd' failed: {error}; untracked files may remain",
                    id=checkpoint_id,
                    error=e,
                )
        # Checkpoint ids continue after a revert; anything past the target is
        # gone from the conversation and its snapshots are unreachable. Re-read
        # the map first so entries persisted by another instance are respected.
        self._update_snapshots(
            lambda snapshots: {cid: v for cid, v in snapshots.items() if cid <= checkpoint_id}
        )
        logger.info(
            "Workspace restored to snapshot of checkpoint {id} ({head})",
            id=checkpoint_id,
            head=head[:12],
        )
        return True

    # ── internals ────────────────────────────────────────────────────────────

    async def _ensure_usable(self) -> bool:
        """One-time probe: git present, and the workspace is ours to manage.

        ``_usable`` stays ``None`` until the probe reaches a terminal result, and
        the probe is serialised by a lock: a concurrent caller (or a caller
        entering after a cancelled probe) awaits the real outcome instead of
        observing a transient "disabled" value.
        """
        if self._usable is not None:
            return self._usable
        async with self._probe_lock:
            if self._usable is not None:
                return self._usable
            try:
                result = await self._probe_usable()
            except asyncio.CancelledError:
                # Leave _usable as None so the next caller probes again.
                raise
            self._usable = result
            return result

    async def _probe_usable(self) -> bool:
        """Probe git availability and workspace ownership; True if usable."""
        try:
            rc, _, _ = await self._run_git("version")
            if rc != 0:
                logger.warning("git not available; filesystem checkpoints disabled")
                return False
            # Directly check for .git existence — `rev-parse
            # --is-inside-work-tree` returns non-zero on a corrupted .git
            # (empty dir, truncated index, wrong ownership, broken symlink)
            # and would fall through to `git init`, which succeeds even on
            # an existing .git and marks the workspace as managed. That
            # combination lets `restore()` later run `git clean -fd` on
            # the user's repo, deleting untracked files. Existence-based
            # detection is the promise in the module docstring.
            git_marker = self._workspace / ".git"
            if git_marker.exists():
                # A repo we auto-created carries our ownership marker; keep
                # managing it across restarts/forks so the persisted snapshot
                # map stays usable. Any other .git is the user's and is left
                # alone.
                if self._ownership_marker.is_file():
                    self._managed_repo = True
                    logger.info(
                        "Filesystem checkpointing enabled in managed repo {path}",
                        path=self._workspace,
                    )
                    return True
                logger.info(
                    "Workspace {path} already has a .git; filesystem "
                    "checkpoints disabled (never touching user history)",
                    path=self._workspace,
                )
                return False
            rc, out, _ = await self._run_git("rev-parse", "--is-inside-work-tree")
            if rc == 0 and out.strip() == b"true":
                # Nested inside a parent repo — treat as user-managed.
                logger.info(
                    "Workspace {path} is inside a git repo; filesystem "
                    "checkpoints disabled (never touching user history)",
                    path=self._workspace,
                )
                return False
            await self._git("init")
            # Record ownership before anything can be snapshotted, so a later
            # probe recognises this repo as ours.
            self._ownership_marker.write_text("openkimo-fs-checkpointer\n", encoding="utf-8")
            self._managed_repo = True
        except Exception as e:
            logger.warning(
                "Filesystem checkpointing unavailable in {path}: {error}",
                path=self._workspace,
                error=e,
            )
            return False
        logger.info(
            "Filesystem checkpointing enabled in managed repo {path}",
            path=self._workspace,
        )
        return True

    async def _git(self, *args: str) -> str:
        rc, out, err = await self._run_git(*_GIT_IDENTITY, *args)
        if rc != 0:
            raise RuntimeError(
                f"git {' '.join(args[:2])} failed ({rc}): {err.decode(errors='replace')[:300]}"
            )
        return out.decode(errors="replace").strip()

    # Filesystem checkpointing must never break the agent loop (module
    # contract: "every failure is fail-open"). A git process that hangs
    # (e.g. antivirus scanning, a huge/corrupted .git, a stuck index lock)
    # must be abandoned and reported as a failure, not awaited forever.
    _GIT_TIMEOUT = 8.0

    async def _run_git(self, *args: str) -> tuple[int, bytes, bytes]:
        extra: dict[str, bool] = {"start_new_session": True} if os.name == "posix" else {}
        try:
            proc = await asyncio.create_subprocess_exec(
                "git",
                *args,
                cwd=self._workspace,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                **extra,
            )
        except FileNotFoundError:
            return 127, b"", b"git not found"
        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout=self._GIT_TIMEOUT)
        except TimeoutError:
            # ``git.exe`` on Windows is a shim whose child keeps the stdout/stderr
            # pipes open; killing only the shim leaves the real git orphaned and
            # ``communicate()`` then waits for EOF forever, re-hanging the loop.
            # Kill the whole process tree/group and bound the reap, then fail open.
            await self._terminate(proc)
            # args usually carries the _GIT_IDENTITY prefix (see _git()); strip
            # it so the message names the real subcommand, not the -c flags.
            cmd = (
                args[len(_GIT_IDENTITY) :]
                if args[: len(_GIT_IDENTITY)] == tuple(_GIT_IDENTITY)
                else args
            )
            raise RuntimeError(
                f"git {' '.join(cmd[:2])} timed out after {self._GIT_TIMEOUT}s in {self._workspace}"
            ) from None
        except asyncio.CancelledError:
            # A cancelled turn must not leave `git reset --hard`/`git clean`/
            # `git add` running in the workspace (or holding .git/index.lock)
            # while the next turn starts.
            await self._terminate(proc)
            raise
        return proc.returncode if proc.returncode is not None else -1, out, err

    async def _terminate(self, proc: asyncio.subprocess.Process) -> None:
        """Kill the git process group/tree and reap it with a bounded wait."""
        if os.name == "nt":
            with contextlib.suppress(Exception):
                tk = await asyncio.create_subprocess_exec(
                    "taskkill",
                    "/F",
                    "/T",
                    "/PID",
                    str(proc.pid),
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                with contextlib.suppress(asyncio.TimeoutError, Exception):
                    await asyncio.wait_for(tk.communicate(), timeout=3.0)
        else:
            with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        with contextlib.suppress(asyncio.TimeoutError, Exception):
            await asyncio.wait_for(proc.communicate(), timeout=2.0)


def workspace_from_env(fallback: Path | None = None) -> Path:
    """The workspace the checkpointer should snapshot.

    Prefers ``KIMO_WORK_DIR`` (the sandbox contract) when set; otherwise the
    caller-supplied fallback (the session's work dir) when given; otherwise
    the process cwd. Using the session work dir instead of the bare cwd
    matters for web-API workers, whose cwd is OpenKimo's own data directory
    (e.g. ``...AppData\\Roaming\\OpenKimo``) rather than the user's
    workspace, and where snapshotting would run git against OpenKimo's own
    (often large, git-blobbing) data directory.
    """
    if os.environ.get("KIMO_WORK_DIR"):
        return Path(os.environ["KIMO_WORK_DIR"])
    if fallback is not None:
        return Path(fallback)
    return Path.cwd()
