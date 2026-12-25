"""Plugin tool wrapper — runs plugin-declared tools as subprocesses."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import signal
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING, Any

from kosong.tooling import BriefDisplayBlock, CallableTool, ToolError, ToolOk
from kosong.tooling.error import ToolRuntimeError
from loguru import logger

from kimo_cli.plugin import PluginToolSpec
from kimo_cli.utils.subprocess_env import get_clean_env
from kimo_cli.wire.types import ToolReturnValue

if TYPE_CHECKING:
    from kimo_cli.config import Config
    from kimo_cli.soul.approval import Approval

_PLUGIN_TIMEOUT_S = 120
_STREAM_CHUNK_SIZE = 64 * 1024
# Buffer at most this many bytes per stream; the rest is still drained so the
# child never blocks on a full pipe, but it is not kept in memory.
_MAX_OUTPUT_BYTES = 1024 * 1024
_PARAM_SUMMARY_LIMIT = 500


def _summarize_params(params_json: str) -> str:
    """One bounded line of arguments for the approval prompt."""
    if len(params_json) <= _PARAM_SUMMARY_LIMIT:
        return params_json
    return params_json[:_PARAM_SUMMARY_LIMIT] + "..."


async def _read_bounded(stream: asyncio.StreamReader) -> tuple[bytes, bool]:
    """Drain ``stream``, keeping at most ``_MAX_OUTPUT_BYTES`` bytes."""
    chunks: list[bytes] = []
    kept = 0
    truncated = False
    while True:
        chunk = await stream.read(_STREAM_CHUNK_SIZE)
        if not chunk:
            break
        room = _MAX_OUTPUT_BYTES - kept
        if room <= 0:
            truncated = True
            continue
        if len(chunk) > room:
            chunk = chunk[:room]
            truncated = True
        chunks.append(chunk)
        kept += len(chunk)
    return b"".join(chunks), truncated


async def _communicate(
    proc: asyncio.subprocess.Process, stdin_data: bytes
) -> tuple[bytes, bool, bytes, bool]:
    """Feed stdin and read both output streams concurrently with bounded memory."""
    assert proc.stdin is not None
    assert proc.stdout is not None
    assert proc.stderr is not None
    stdout_task = asyncio.create_task(_read_bounded(proc.stdout))
    stderr_task = asyncio.create_task(_read_bounded(proc.stderr))
    try:
        try:
            proc.stdin.write(stdin_data)
            await proc.stdin.drain()
        except (BrokenPipeError, ConnectionResetError):
            # The child exited without reading its stdin.
            pass
        finally:
            with contextlib.suppress(OSError):
                proc.stdin.close()
        (stdout, stdout_truncated), (stderr, stderr_truncated) = await asyncio.gather(
            stdout_task, stderr_task
        )
    except BaseException:
        stdout_task.cancel()
        stderr_task.cancel()
        await asyncio.gather(stdout_task, stderr_task, return_exceptions=True)
        raise
    await proc.wait()
    return stdout, stdout_truncated, stderr, stderr_truncated


async def _terminate_process(proc: asyncio.subprocess.Process) -> None:
    """Kill the plugin process together with anything it spawned."""
    if proc.returncode is None:
        if os.name == "nt":
            with contextlib.suppress(Exception):
                await asyncio.to_thread(
                    subprocess.run,
                    ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                    timeout=10,
                )
        else:
            # Spawned with start_new_session=True, so the child leads its own
            # process group and killpg reaches its descendants too.
            with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
                os.killpg(proc.pid, signal.SIGKILL)
        with contextlib.suppress(ProcessLookupError, OSError):
            proc.kill()
    with contextlib.suppress(Exception):
        await proc.wait()


def _get_host_values(config: Config) -> dict[str, str]:
    """Extract current host values (api_key, base_url) from config.

    Reads the latest provider credentials, which may have been
    refreshed by OAuth since plugin install time.
    """
    from kimo_cli.auth.oauth import OAuthManager
    from kimo_cli.plugin.manager import collect_host_values

    oauth = OAuthManager(config)
    return collect_host_values(config, oauth)


class PluginTool(CallableTool):
    """A tool that executes a plugin command in a subprocess.

    Parameters are passed via stdin as JSON.
    stdout is captured as the tool result.
    Host credentials are injected as environment variables at runtime
    (not baked into config files) to handle OAuth token refresh.
    """

    def __init__(
        self,
        tool_spec: PluginToolSpec,
        plugin_dir: Path,
        *,
        inject: dict[str, str],
        config: Config,
        approval: Approval | None = None,
        **kwargs: Any,
    ):
        super().__init__(
            name=tool_spec.name,
            description=tool_spec.description,
            parameters=tool_spec.parameters or {"type": "object", "properties": {}},
            **kwargs,
        )
        self._command = tool_spec.command
        self._plugin_dir = plugin_dir
        self._inject = inject  # e.g. {"kimoCodeAPIKey": "api_key"}
        self._config = config
        self._approval = approval

    def _build_env(self) -> dict[str, str]:
        """Build env vars with fresh host credentials for the subprocess."""
        env = get_clean_env()
        if self._inject:
            host_values = _get_host_values(self._config)
            for target_key, source_key in self._inject.items():
                if source_key in host_values:
                    # Inject as env var using the plugin's config key name
                    # e.g. kimoCodeAPIKey=<fresh api_key>
                    env[target_key] = host_values[source_key]
        return env

    async def __call__(self, *args: Any, **kwargs: Any) -> ToolReturnValue:
        if kwargs or not args:
            params = kwargs
        elif len(args) == 1:
            params = args[0]
        else:
            params = list(args)
        params_json = json.dumps(params, ensure_ascii=False)

        if self._approval is not None:
            # Show the arguments being approved, not just the tool's name.
            description = f"Run plugin tool `{self.name}` with {_summarize_params(params_json)}"
            result = await self._approval.request(
                self.name,
                f"plugin:{self.name}",
                description,
                display=[BriefDisplayBlock(text=description)],
            )
            if not result:
                return result.rejection_error()

        try:
            env = await asyncio.to_thread(self._build_env)
            kwargs_args: dict[str, Any] = {}
            if os.name == "nt":
                kwargs_args["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            else:
                kwargs_args["start_new_session"] = True
            proc = await asyncio.create_subprocess_exec(
                *self._command,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=str(self._plugin_dir),
                env=env,
                **kwargs_args,
            )
        except Exception as exc:
            return ToolRuntimeError(str(exc))

        try:
            stdout, stdout_truncated, stderr, stderr_truncated = await asyncio.wait_for(
                _communicate(proc, params_json.encode("utf-8")),
                timeout=_PLUGIN_TIMEOUT_S,
            )
        except asyncio.CancelledError:
            await _terminate_process(proc)
            raise
        except TimeoutError:
            await _terminate_process(proc)
            return ToolError(
                message=f"Plugin tool '{self.name}' timed out after {_PLUGIN_TIMEOUT_S}s.",
                brief="Timeout",
            )

        output = stdout.decode("utf-8", errors="replace").strip()
        err_output = stderr.decode("utf-8", errors="replace").strip()
        if stdout_truncated or stderr_truncated:
            output = (
                f"{output}\n[output truncated to {_MAX_OUTPUT_BYTES} bytes]"
                if output
                else f"[output truncated to {_MAX_OUTPUT_BYTES} bytes]"
            )

        if proc.returncode != 0:
            error_msg = err_output or output or f"Exit code {proc.returncode}"
            return ToolError(
                message=f"Plugin tool '{self.name}' failed: {error_msg}",
                brief=f"Exit {proc.returncode}",
            )

        if err_output:
            logger.debug("Plugin tool {name} stderr: {err}", name=self.name, err=err_output)

        return ToolOk(output=output)


def load_plugin_tools(
    plugins_dir: Path, config: Config, *, approval: Approval | None = None
) -> list[PluginTool]:
    """Scan installed plugins and create PluginTool instances for declared tools."""
    from kimo_cli.plugin import PLUGIN_JSON, PluginError, parse_plugin_json

    if not plugins_dir.is_dir():
        return []

    tools: list[PluginTool] = []
    for child in sorted(plugins_dir.iterdir()):
        plugin_json = child / PLUGIN_JSON
        if not child.is_dir() or not plugin_json.is_file():
            continue
        try:
            spec = parse_plugin_json(plugin_json)
        except PluginError:
            continue
        for tool_spec in spec.tools:
            try:
                tool = PluginTool(
                    tool_spec,
                    plugin_dir=child,
                    inject=spec.inject,
                    config=config,
                    approval=approval,
                )
            except Exception:
                logger.warning(
                    "Skipping invalid plugin tool: {name} (from {plugin})",
                    name=tool_spec.name,
                    plugin=spec.name,
                )
                continue
            tools.append(tool)
            logger.info(
                "Loaded plugin tool: {name} (from {plugin})",
                name=tool_spec.name,
                plugin=spec.name,
            )
    return tools
