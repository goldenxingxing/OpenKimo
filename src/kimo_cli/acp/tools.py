import asyncio
from contextlib import suppress

import acp
from kaos import get_current_kaos
from kaos.local import local_kaos
from kosong.tooling import CallableTool2, ToolReturnValue

from kimo_cli.soul.agent import Runtime
from kimo_cli.soul.approval import Approval
from kimo_cli.soul.toolset import KimoToolset
from kimo_cli.tools.shell import Params as ShellParams
from kimo_cli.tools.shell import Shell
from kimo_cli.tools.utils import ToolResultBuilder
from kimo_cli.wire.types import DisplayBlock


def replace_tools(
    client_capabilities: acp.schema.ClientCapabilities,
    acp_conn: acp.Client,
    acp_session_id: str,
    toolset: KimoToolset,
    runtime: Runtime,
) -> None:
    current_kaos = get_current_kaos().name
    if current_kaos not in (local_kaos.name, "acp"):
        # Only replace tools when running locally or under ACPKaos.
        return

    if client_capabilities.terminal and (shell_tool := toolset.find(Shell)):
        # Replace the Shell tool with the ACP Terminal tool if supported.
        toolset.add(
            Terminal(
                shell_tool,
                acp_conn,
                acp_session_id,
                runtime.approval,
            )
        )


#: Bound for post-timeout terminal cleanup/output RPCs against a stalled client.
_POST_TIMEOUT_RPC_SECONDS = 5.0


class HideOutputDisplayBlock(DisplayBlock):
    """A special DisplayBlock that indicates output should be hidden in ACP clients."""

    type: str = "acp/hide_output"


class Terminal(CallableTool2[ShellParams]):
    def __init__(
        self,
        shell_tool: Shell,
        acp_conn: acp.Client,
        acp_session_id: str,
        approval: Approval,
    ) -> None:
        # Use the `name`, `description`, and `params` from the existing Shell tool,
        # so that when this is added to the toolset, it replaces the original Shell tool.
        super().__init__(shell_tool.name, shell_tool.description, shell_tool.params)
        self._shell_tool = shell_tool
        self._acp_conn = acp_conn
        self._acp_session_id = acp_session_id
        self._approval = approval

    async def __call__(self, params: ShellParams) -> ToolReturnValue:
        from kimo_cli.acp.session import get_current_acp_tool_call_id_or_none

        if params.run_in_background:
            return await self._shell_tool(params)

        builder = ToolResultBuilder()

        if not params.command:
            # Return before adding HideOutputDisplayBlock so ACP clients receive
            # the error text instead of an empty failed update.
            return builder.error("Command cannot be empty.", brief="Empty command")

        # Hide tool output because we use `TerminalToolCallContent` which already streams output
        # directly to the user.
        builder.display(HideOutputDisplayBlock())

        # Same rewrites as local execution (`Shell.preprocess_command`): without
        # them `>nul` is not rewritten on Windows and a command behaves
        # differently depending on whether it runs through the ACP client.
        # `set -o pipefail` is deliberately not injected here: the ACP client
        # owns the shell, and prepending it to a non-bash shell breaks every
        # command, so pipeline exit codes are the client's responsibility.
        command = self._shell_tool.preprocess_command(params.command)

        approval_result = await self._approval.request(
            self.name,
            "run shell command",
            f"Run command `{command}`",
        )
        if not approval_result:
            return approval_result.rejection_error()

        # Keep the tracked cwd in sync with local Shell execution: the tool
        # description promises `cd` persists across calls. Wrap the command in
        # the same EXIT-trap sentinel and report the starting cwd to the client
        # so both paths resolve relative paths against the same directory.
        cwd: str | None = None
        sentinel: str | None = None
        if isinstance(self._shell_tool, Shell):
            cwd = self._shell_tool.effective_cwd()
            command, sentinel = self._shell_tool.wrap_command_for_cwd_capture(command)

        # Params.timeout is None when unset (the shell tool defaults
        # foreground execution to 60s); mirror that default here.
        timeout_seconds = float(params.timeout if params.timeout is not None else 60)
        timeout_label = f"{timeout_seconds:g}s"
        terminal_id: str | None = None
        exit_status: (
            acp.schema.WaitForTerminalExitResponse | acp.schema.TerminalExitStatus | None
        ) = None
        timed_out = False
        kill_confirmed = False

        try:
            resp = await self._acp_conn.create_terminal(
                command=command,
                session_id=self._acp_session_id,
                cwd=cwd,
                # Client limit is in bytes while builder.max_chars counts
                # characters; budget 4 bytes per char so the character budget
                # is the limit that triggers first for multi-byte UTF-8.
                output_byte_limit=builder.max_chars * 4,
            )
            terminal_id = resp.terminal_id

            acp_tool_call_id = get_current_acp_tool_call_id_or_none()
            if not acp_tool_call_id:
                raise RuntimeError("Expected to have an ACP tool call ID in context")
            await self._acp_conn.session_update(
                session_id=self._acp_session_id,
                update=acp.schema.ToolCallProgress(
                    session_update="tool_call_update",
                    tool_call_id=acp_tool_call_id,
                    status="in_progress",
                    content=[
                        acp.schema.TerminalToolCallContent(
                            type="terminal",
                            terminal_id=terminal_id,
                        )
                    ],
                ),
            )

            try:
                async with asyncio.timeout(timeout_seconds):
                    exit_status = await self._acp_conn.wait_for_terminal_exit(
                        session_id=self._acp_session_id,
                        terminal_id=terminal_id,
                    )
            except TimeoutError:
                timed_out = True
                # Best-effort kill: a dropped connection here must not mask the
                # timeout result; `release_terminal` in `finally` still runs.
                with suppress(Exception):
                    async with asyncio.timeout(_POST_TIMEOUT_RPC_SECONDS):
                        await self._acp_conn.kill_terminal(
                            session_id=self._acp_session_id,
                            terminal_id=terminal_id,
                        )
                    kill_confirmed = True

            output_response: acp.schema.TerminalOutputResponse | None = None
            try:
                async with asyncio.timeout(_POST_TIMEOUT_RPC_SECONDS):
                    output_response = await self._acp_conn.terminal_output(
                        session_id=self._acp_session_id,
                        terminal_id=terminal_id,
                    )
            except TimeoutError:
                # A stalled client must not hang the post-timeout cleanup; only
                # the timeout path can tolerate losing the output snapshot.
                if not timed_out:
                    raise
            if output_response is not None:
                output_text = output_response.output
                if sentinel is not None and cwd is not None:
                    assert isinstance(self._shell_tool, Shell)
                    output_text = self._shell_tool.finish_cwd_capture(output_text, sentinel, cwd)
                builder.write(output_text)
                # wait_for_terminal_exit is authoritative; only fall back to the
                # output snapshot when the wait never produced a result (timeout).
                if exit_status is None and output_response.exit_status:
                    exit_status = output_response.exit_status

            exit_code = exit_status.exit_code if exit_status else None
            exit_signal = exit_status.signal if exit_status else None

            truncated_note = (
                " Output was truncated by the client output limit."
                if output_response is not None and output_response.truncated
                else ""
            )

            tail = builder.tail()
            tail_md = f"\n{tail}" if tail else ""
            if timed_out:
                if not kill_confirmed:
                    # The kill RPC failed or was dropped: the command may still
                    # be running in the client, and saying "killed" would be a
                    # lie. Still a failure (the tool could not report a result).
                    return builder.error(
                        f"Command timeout ({timeout_label}); kill could not be confirmed, "
                        f"the command may still be running{truncated_note}",
                        brief=f"Timed out ({timeout_label}); kill unconfirmed{tail_md}",
                    )
                return builder.error(
                    f"Command killed by timeout ({timeout_label}){truncated_note}",
                    brief=f"Killed by timeout ({timeout_label}){tail_md}",
                )
            if exit_signal:
                return builder.error(
                    f"Command terminated by signal: {exit_signal}.{truncated_note}",
                    brief=f"Signal: {exit_signal}{tail_md}",
                )
            if exit_code is None:
                # Neither wait_for_terminal_exit nor the output snapshot gave an
                # exit status: the command's outcome is unknown, so this cannot
                # be reported as success.
                return builder.error(
                    f"Command finished without an exit status.{truncated_note}",
                    brief=f"No exit status{tail_md}",
                )
            if exit_code != 0:
                return builder.error(
                    f"Command failed with exit code: {exit_code}.{truncated_note}",
                    brief=f"Failed with exit code: {exit_code}{tail_md}",
                )
            return builder.ok(f"Command executed successfully.{truncated_note}")
        finally:
            if terminal_id is not None:
                with suppress(Exception):
                    # Bounded: a stalled client must not turn result reporting
                    # into a hang.
                    async with asyncio.timeout(_POST_TIMEOUT_RPC_SECONDS):
                        await self._acp_conn.release_terminal(
                            session_id=self._acp_session_id,
                            terminal_id=terminal_id,
                        )
