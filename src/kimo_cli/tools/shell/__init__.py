import asyncio
import codecs
import contextlib
import os
import shlex
import signal
import subprocess
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any, Self, override

import kaos
from kaos import AsyncReadable
from kaos.local import LocalKaos
from kaos.path import KaosPath
from kosong.tooling import CallableTool2, ToolReturnValue
from pydantic import BaseModel, Field, model_validator

from kimo_cli.background import TaskView, format_task
from kimo_cli.soul.agent import Runtime
from kimo_cli.soul.approval import Approval
from kimo_cli.soul.toolset import get_current_tool_call_or_none
from kimo_cli.tools.display import BackgroundTaskDisplayBlock, ShellDisplayBlock
from kimo_cli.tools.utils import ToolResultBuilder, load_desc
from kimo_cli.utils.environment import Environment
from kimo_cli.utils.logging import logger
from kimo_cli.utils.shell_quoting import rewrite_windows_null_redirect
from kimo_cli.utils.subprocess_env import get_noninteractive_env

MAX_FOREGROUND_TIMEOUT = 5 * 60
MAX_BACKGROUND_TIMEOUT = 24 * 60 * 60
_STREAM_CHUNK_SIZE = 64 * 1024
# Enough to hold the trailing ``\n<sentinel><path>\n`` line while the rest of
# stdout streams straight into ToolResultBuilder's bounded buffer/offloader.
_MAX_CWD_SENTINEL_TAIL = 16 * 1024
_CLEANUP_GRACE_S = 0.2
_PROCESS_WAIT_TIMEOUT_S = 5.0
# Grace period for draining pipes after the shell itself has exited.
_DETACHED_OUTPUT_GRACE_S = 1.0


async def _wait_for_shell_exit(process: Any, timeout: float) -> int:
    """Wait for the shell process itself to exit, within ``timeout`` seconds.

    ``Process.wait()`` also waits for the pipes to close on Python 3.14+, which
    never happens while a background child inherited stdout/stderr. The
    returncode is set as soon as the process terminates, so poll it alongside
    the wait (which still resolves immediately for in-memory fake processes).
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    wait_task = asyncio.create_task(process.wait())
    try:
        while True:
            if process.returncode is not None:
                return int(process.returncode)
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise TimeoutError
            done, _ = await asyncio.wait({wait_task}, timeout=min(0.05, remaining))
            if done:
                return int(wait_task.result())
    finally:
        if not wait_task.done():
            wait_task.cancel()
            await asyncio.gather(wait_task, return_exceptions=True)


class Params(BaseModel):
    command: str = Field(description="The command to execute.")
    timeout: int | None = Field(
        description=(
            "The timeout in seconds for foreground execution (default 60s, "
            "rejected above 300s). For background tasks this is display-only "
            "reference metadata: background tasks default to unlimited runtime "
            "and are only terminated by the no-progress watchdog (60s without "
            "progress warns, 120s without progress terminates), never by a "
            "fixed runtime cap."
        ),
        default=None,
        ge=1,
        le=MAX_BACKGROUND_TIMEOUT,
    )
    expected_duration: int | None = Field(
        description=(
            "Estimated duration in seconds for UI progress display only. "
            "Never kills the command or affects the no-progress watchdog."
        ),
        default=None,
        ge=1,
    )
    run_in_background: bool = Field(
        default=False,
        description="Whether to run the command as a background task.",
    )
    description: str = Field(
        default="",
        description=(
            "A short description for the background task. Required when run_in_background=true."
        ),
    )

    @model_validator(mode="after")
    def _validate_background_fields(self) -> Self:
        if self.run_in_background and not self.description.strip():
            raise ValueError("description is required when run_in_background is true")
        effective_fg_timeout = self.timeout if self.timeout is not None else 60
        if not self.run_in_background and effective_fg_timeout > MAX_FOREGROUND_TIMEOUT:
            raise ValueError(
                f"timeout must be <= {MAX_FOREGROUND_TIMEOUT}s for foreground commands; "
                f"use run_in_background=true for longer commands "
                f"(up to {MAX_BACKGROUND_TIMEOUT}s for display metadata)"
            )
        return self


class Shell(CallableTool2[Params]):
    name: str = "Shell"
    params: type[Params] = Params

    def __init__(self, approval: Approval, environment: Environment, runtime: Runtime):
        super().__init__(
            description=load_desc(
                Path(__file__).parent / "bash.md",
                {"SHELL": environment.shell_description},
            )
        )
        self._approval = approval
        self._shell_name = environment.shell_name or "sh"
        self._shell_path = environment.shell_path
        self._shell_error = environment.shell_error
        self._on_windows = environment.os_kind == "Windows"
        self._runtime = runtime

    def _unavailable(self) -> ToolReturnValue:
        """Refuse the call when the host has no shell to run it with.

        Reported per call rather than at startup: the rest of the session is
        perfectly usable without a shell, and the message has to reach the user
        at the moment it actually matters.
        """
        return ToolResultBuilder().error(
            self._shell_error or "No shell is available on this machine.",
            brief="No shell available",
        )

    def preprocess_command(self, command: str) -> str:
        """Apply platform-specific defensive rewrites before execution.

        Public so the ACP terminal path can apply the same rewrites as local
        execution; skipping them there made the same command behave differently
        depending on the client.
        """
        return rewrite_windows_null_redirect(command, on_windows=self._on_windows)

    def _effective_cwd(self) -> str:
        """This agent's tracked shell cwd, falling back to the session work dir."""
        tracked = self._runtime.shell_cwd
        if tracked and Path(tracked).is_dir():
            return tracked
        return str(self._runtime.session.work_dir)

    @staticmethod
    def _new_cwd_sentinel() -> str:
        return f"__KIMO_CWD_{uuid.uuid4().hex}__"

    def _wrap_with_cwd_capture(self, command: str, sentinel: str) -> str:
        """Run the command in the tracked cwd and report the shell's final $PWD.

        An EXIT trap captures the real shell's final ``$PWD`` even when the
        command calls ``exit N`` (preserving the exit status), without
        hand-parsing bash or mutating the worker process's global cwd. The
        sentinel line is stripped from stdout before it reaches the model.
        """
        # cygpath only exists in MSYS/Cygwin bash; the bundled busybox sh or a
        # KIMO_CLI_SHELL_PATH override cannot run it. Fall back to $PWD there.
        if self._on_windows and self._shell_name == "bash":
            pwd_arg = '"$(cygpath -w "$PWD" 2>/dev/null || printf %s "$PWD")"'
        else:
            pwd_arg = '"$PWD"'
        return (
            f"cd {shlex.quote(self._effective_cwd())} || exit 1\n"
            f"trap 'printf \"\\n{sentinel}%s\\n\" {pwd_arg}' EXIT\n"
            f"{command}\n"
        )

    def effective_cwd(self) -> str:
        """Public view of the tracked shell cwd for callers that wrap commands."""
        return self._effective_cwd()

    def wrap_command_for_cwd_capture(self, command: str) -> tuple[str, str]:
        """Wrap ``command`` with the cwd sentinel; return (wrapped, sentinel).

        Shared by the local Shell tool and the ACP Terminal tool so both keep
        ``runtime.shell_cwd`` in sync the same way.
        """
        sentinel = self._new_cwd_sentinel()
        return self._wrap_with_cwd_capture(command, sentinel), sentinel

    @staticmethod
    def _extract_cwd_sentinel_text(text: str, sentinel: str) -> tuple[str, str | None]:
        """Strip the trailing sentinel line from decoded text output."""
        marker = f"\n{sentinel}"
        idx = text.rfind(marker)
        if idx == -1:
            return text, None
        tail = text[idx + 1 :]
        if not tail.startswith(sentinel) or "\n" in tail.strip():
            return text, None
        new_cwd = tail[len(sentinel) :].strip()
        return text[:idx], (new_cwd or None)

    def finish_cwd_capture(self, output_text: str, sentinel: str, previous_cwd: str) -> str:
        """Record the cwd reported by ``sentinel`` and return clean output text."""
        clean, new_cwd = self._extract_cwd_sentinel_text(output_text, sentinel)
        if new_cwd and new_cwd != previous_cwd and Path(new_cwd).is_dir():
            self._runtime.shell_cwd = new_cwd
        return clean

    @staticmethod
    def _extract_cwd_sentinel(raw_stdout: bytes, sentinel: str) -> tuple[bytes, str | None]:
        """Strip the trailing sentinel line from stdout, returning ``(clean, cwd)``.

        Works on raw bytes so a multi-byte character straddling the tail buffer
        boundary is never re-decoded with replacement characters: only the
        sentinel line itself is decoded.
        """
        marker = f"\n{sentinel}".encode()
        idx = raw_stdout.rfind(marker)
        if idx == -1:
            return raw_stdout, None
        tail = raw_stdout[idx + 1 :].decode("utf-8", errors="replace")
        if not tail.startswith(sentinel) or "\n" in tail.strip():
            return raw_stdout, None
        new_cwd = tail[len(sentinel) :].strip()
        return raw_stdout[:idx], (new_cwd or None)

    @override
    async def __call__(self, params: Params) -> ToolReturnValue:
        builder = ToolResultBuilder()

        if not params.command:
            return builder.error("Command cannot be empty.", brief="Empty command")

        if self._shell_path is None:
            return self._unavailable()

        if params.run_in_background:
            return await self._run_in_background(params)

        command = self.preprocess_command(params.command)

        result = await self._approval.request(
            self.name,
            "run command",
            f"Run command `{command}`",
            display=[
                ShellDisplayBlock(
                    language="bash",
                    command=command,
                )
            ],
        )
        if not result:
            return result.rejection_error()

        sentinel = self._new_cwd_sentinel()
        wrapped_command = self._wrap_with_cwd_capture(command, sentinel)
        pending_stdout = bytearray()
        stdout_decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        previous_cwd = self._effective_cwd()

        def stdout_cb(chunk: bytes):
            # Stream stdout as it arrives, holding back only a bounded tail so
            # the cwd sentinel line never leaks into model-visible output.
            pending_stdout.extend(chunk)
            if len(pending_stdout) > _MAX_CWD_SENTINEL_TAIL:
                overflow = len(pending_stdout) - _MAX_CWD_SENTINEL_TAIL
                builder.write(stdout_decoder.decode(bytes(pending_stdout[:overflow])))
                del pending_stdout[:overflow]

        def stderr_cb(line: bytes):
            line_str = line.decode(encoding="utf-8", errors="replace")
            builder.write(line_str)

        def flush_stdout() -> str | None:
            raw = bytes(pending_stdout)
            pending_stdout.clear()
            clean, new_cwd = self._extract_cwd_sentinel(raw, sentinel)
            # Always finalize the decoder, even when nothing is left: it may
            # still hold a lead byte from a character cut at the buffer edge.
            builder.write(stdout_decoder.decode(clean, final=True))
            return new_cwd

        def record_cwd(new_cwd: str | None) -> str:
            if new_cwd and new_cwd != previous_cwd and Path(new_cwd).is_dir():
                self._runtime.shell_cwd = new_cwd
                return f"\n[Current working directory: {new_cwd}]"
            return ""

        fg_timeout = params.timeout if params.timeout is not None else 60
        try:
            exitcode = await self._run_shell_command(
                wrapped_command, stdout_cb, stderr_cb, fg_timeout
            )
            cwd_notice = record_cwd(flush_stdout())
            if exitcode == 0:
                return builder.ok("Command executed successfully." + cwd_notice)
            else:
                brief = f"Failed with exit code: {exitcode}"
                tail = builder.tail()
                if tail:
                    brief += f"\n{tail}"
                brief += cwd_notice
                return builder.error(
                    f"Command failed with exit code: {exitcode}.{cwd_notice}",
                    brief=brief,
                )
        except TimeoutError:
            cwd_notice = record_cwd(flush_stdout())
            return builder.error(
                f"Command killed by timeout ({fg_timeout}s){cwd_notice}",
                brief=f"Killed by timeout ({fg_timeout}s){cwd_notice}",
            )
        except Exception as e:
            logger.error(
                "Shell command execution failed: {command}: {error}",
                command=params.command,
                error=e,
            )
            return builder.error(
                f"Command execution failed: {e}",
                brief="Execution failed",
            )

    async def _run_in_background(self, params: Params) -> ToolReturnValue:
        tool_call = get_current_tool_call_or_none()
        if tool_call is None:
            return ToolResultBuilder().error(
                "Background shell requires a tool call context.",
                brief="No tool call context",
            )

        command = self.preprocess_command(params.command)

        result = await self._approval.request(
            self.name,
            "run background command",
            f"Run background command `{command}`",
            display=[
                ShellDisplayBlock(
                    language="bash",
                    command=command,
                )
            ],
        )
        if not result:
            return result.rejection_error()

        try:
            view = self._runtime.background_tasks.create_bash_task(
                command=command,
                description=params.description.strip(),
                timeout_s=params.timeout,
                expected_duration_s=params.expected_duration,
                tool_call_id=tool_call.id,
                shell_name=self._shell_name,
                shell_path=str(self._shell_path),
                cwd=self._effective_cwd(),
            )
        except Exception as exc:
            logger.error(
                "Failed to start background shell task: {command}: {error}",
                command=params.command,
                error=exc,
            )
            builder = ToolResultBuilder()
            return builder.error(f"Failed to start background task: {exc}", brief="Start failed")

        return self._background_ok(view)

    def _background_ok(self, view: TaskView) -> ToolReturnValue:
        builder = ToolResultBuilder()
        builder.write(
            "\n".join(
                [
                    format_task(view, include_command=True),
                    "automatic_notification: true",
                    "next_step: You will be automatically notified when it completes.",
                    (
                        "next_step: Use TaskOutput with this task_id for a non-blocking "
                        "status/output snapshot. Only set block=true when you intentionally "
                        "want to wait."
                    ),
                    "next_step: Use TaskStop only if the task must be cancelled.",
                    (
                        "waiting_hint: If you have no other work to do, wait via "
                        "TaskOutput(block=true) or let the turn park; avoid foreground "
                        "sleep-polling loops. A user prompt can interrupt that wait "
                        "while the background task keeps running."
                    ),
                    (
                        "human_shell_hint: For users in the interactive shell, "
                        "the only task-management slash command is /task. "
                        "Do not suggest /task list, /task output, /task stop, or /tasks."
                    ),
                ]
            )
        )
        builder.display(
            BackgroundTaskDisplayBlock(
                task_id=view.spec.id,
                kind=view.spec.kind,
                status=view.runtime.status,
                description=view.spec.description,
            )
        )
        return builder.ok("Background task started", brief=f"Started {view.spec.id}")

    async def _spawn_process(self, command: str, env: dict[str, str]) -> tuple[Any, bool]:
        """Return the process and whether its PID is also a private PGID."""
        current_kaos = kaos.get_current_kaos()
        local_host = isinstance(current_kaos, LocalKaos) and self._on_windows == (os.name == "nt")
        if not local_host:
            return await kaos.exec(*self._shell_args(command), env=env), False

        kwargs: dict[str, Any] = {
            "stdin": asyncio.subprocess.PIPE,
            "stdout": asyncio.subprocess.PIPE,
            "stderr": asyncio.subprocess.PIPE,
            "env": env,
            "cwd": str(KaosPath.cwd()),
            # Chunked reads below do not depend on readline's separator limit.
            "limit": _STREAM_CHUNK_SIZE,
        }
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        else:
            kwargs["start_new_session"] = True
        process = await asyncio.create_subprocess_exec(*self._shell_args(command), **kwargs)
        return process, os.name != "nt"

    async def _run_shell_command(
        self,
        command: str,
        stdout_cb: Callable[[bytes], None],
        stderr_cb: Callable[[bytes], None],
        timeout: int,
    ) -> int:
        async def _read_stream(stream: AsyncReadable, cb: Callable[[bytes], None]) -> None:
            decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
            while chunk := await stream.read(_STREAM_CHUNK_SIZE):
                text = decoder.decode(chunk)
                if text:
                    cb(text.encode("utf-8"))
            tail = decoder.decode(b"", final=True)
            if tail:
                cb(tail.encode("utf-8"))

        async def _signal_process(force: bool) -> None:
            if process is None:
                return
            pid = getattr(process, "pid", -1)
            sig = getattr(signal, "SIGKILL", signal.SIGTERM) if force else signal.SIGTERM
            if os.name != "nt":
                if private_pgid:
                    with contextlib.suppress(ProcessLookupError):
                        os.killpg(process.pid, sig)
                    return
                # Spawned without its own process group (the kaos.exec path):
                # killpg(pid) only matches when pid leads a group, so it is a
                # safe best-effort, then signal the leader itself.
                if isinstance(pid, int) and pid > 0:
                    with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
                        os.killpg(pid, sig)
                with contextlib.suppress(ProcessLookupError):
                    await process.kill()
                return
            if isinstance(pid, int) and pid > 0:
                args = ["taskkill", "/PID", str(pid), "/T"]
                if force:
                    args.append("/F")
                try:
                    await asyncio.to_thread(
                        subprocess.run,
                        args,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        check=False,
                        timeout=_PROCESS_WAIT_TIMEOUT_S,
                    )
                except (subprocess.TimeoutExpired, OSError) as exc:
                    logger.warning(
                        "taskkill failed for shell process {pid}: {error}",
                        pid=pid,
                        error=exc,
                    )
                return
            # Remote process (e.g. SSH) reports pid -1: taskkill cannot reach it.
            with contextlib.suppress(Exception):
                await process.kill()

        async def _cleanup_process() -> None:
            if process is None:
                return
            await _signal_process(force=False)
            if private_pgid or os.name == "nt":
                if private_pgid:
                    await asyncio.sleep(_CLEANUP_GRACE_S)
                await _signal_process(force=True)
            if process.returncode is None:
                try:
                    await asyncio.wait_for(process.wait(), timeout=_PROCESS_WAIT_TIMEOUT_S)
                except TimeoutError:
                    logger.error(
                        "Timed out waiting for shell process {pid} after cleanup",
                        pid=process.pid,
                    )

        env = get_noninteractive_env()
        # Override SHELL so commands that read $SHELL see the bash we're actually
        # running, not an empty/stale value inherited from the parent (most visible
        # on Windows, where the parent's SHELL is typically empty or PowerShell).
        env["SHELL"] = str(self._shell_path)
        process: Any | None = None
        private_pgid = False
        readers: tuple[asyncio.Task[None], ...] = ()
        try:
            spawned_process, private_pgid = await self._spawn_process(command, env)
            process = spawned_process
            # Close stdin immediately so interactive prompts (e.g. git password)
            # get EOF instead of hanging forever waiting for input.
            spawned_process.stdin.close()
            readers = (
                asyncio.create_task(_read_stream(spawned_process.stdout, stdout_cb)),
                asyncio.create_task(_read_stream(spawned_process.stderr, stderr_cb)),
            )
            exitcode = await _wait_for_shell_exit(spawned_process, timeout)
            # The shell itself has exited. Drain the pipes for a bounded grace
            # period only: a background child that inherited stdout/stderr can
            # keep them open forever, and that must not turn an already
            # successful command into a false timeout. The finally block below
            # cancels any reader still blocked on EOF.
            if readers:
                await asyncio.wait(readers, timeout=_DETACHED_OUTPUT_GRACE_S)
            return exitcode
        except BaseException:
            # Timeout, cancellation, reader failures, and post-spawn errors all
            # share the same process-tree cleanup and bounded wait.
            await _cleanup_process()
            raise
        finally:
            for reader in readers:
                if not reader.done():
                    reader.cancel()
            if readers:
                await asyncio.gather(*readers, return_exceptions=True)

    def _shell_args(self, command: str) -> tuple[str, ...]:
        # Enable pipefail for bash so a pipeline's exit code reflects the
        # failing stage (``python x.py | tail`` must not report tail's 0).
        if self._shell_name == "bash":
            command = f"set -o pipefail; {command}"
        return (str(self._shell_path), "-c", command)
