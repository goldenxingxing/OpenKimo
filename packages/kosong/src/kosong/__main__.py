import asyncio
import contextlib
import os
import shlex
import signal
import textwrap
from argparse import ArgumentParser
from typing import Literal

from dotenv import load_dotenv
from pydantic import BaseModel

import kosong
from kosong.chat_provider import ChatProvider
from kosong.message import Message
from kosong.tooling import CallableTool2, ToolError, ToolOk, ToolResult, ToolReturnValue, Toolset
from kosong.tooling.simple import SimpleToolset


class BashToolParams(BaseModel):
    command: str
    """The bash command to execute."""


class BashTool(CallableTool2[BashToolParams]):
    name: str = "Bash"
    description: str = "Execute a bash command."
    params: type[BashToolParams] = BashToolParams
    timeout: float = 60.0
    max_output_bytes: int = 64 * 1024
    """Upper bound on how many bytes of stdout and stderr are kept per stream."""

    @staticmethod
    async def _read_bounded(stream: asyncio.StreamReader, limit: int) -> tuple[bytes, bool]:
        """Drain a pipe without buffering more than `limit` bytes in memory."""
        kept = bytearray()
        truncated = False
        while True:
            chunk = await stream.read(65536)
            if not chunk:
                break
            room = limit - len(kept)
            if room > 0:
                kept.extend(chunk[:room])
            if len(chunk) > max(room, 0):
                truncated = True
        return bytes(kept), truncated

    @classmethod
    async def _collect(
        cls, proc: asyncio.subprocess.Process, limit: int
    ) -> tuple[bytes, bool, bytes, bool]:
        stdout_task = asyncio.create_task(cls._read_bounded(proc.stdout, limit))  # type: ignore[arg-type]
        stderr_task = asyncio.create_task(cls._read_bounded(proc.stderr, limit))  # type: ignore[arg-type]
        try:
            (stdout, stdout_truncated), (stderr, stderr_truncated) = await asyncio.gather(
                stdout_task, stderr_task
            )
            await proc.wait()
        finally:
            for task in (stdout_task, stderr_task):
                if not task.done():
                    task.cancel()
            for task in (stdout_task, stderr_task):
                with contextlib.suppress(BaseException):
                    await task
        return stdout, stdout_truncated, stderr, stderr_truncated

    @staticmethod
    async def _kill(proc: asyncio.subprocess.Process, timeout: float = 2.0) -> None:
        """Kill the whole process group/session and reap it with a bounded wait."""
        if os.name == "posix":
            with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        else:
            with contextlib.suppress(ProcessLookupError, OSError):
                proc.kill()
        # Never wait unboundedly for EOF: descendants may still hold the pipes.
        with contextlib.suppress(TimeoutError, Exception):
            await asyncio.wait_for(proc.wait(), timeout=timeout)

    async def __call__(self, params: BashToolParams) -> ToolReturnValue:
        # Execute directly without a shell to avoid shell-operator injection.
        # Never inherit the REPL's stdin, and bound runtime so blocking commands
        # cannot hang the agent loop.
        try:
            args = shlex.split(params.command)
        except ValueError as e:
            return ToolError(
                output="",
                message=f"Invalid command: {e}",
                brief="Invalid command.",
            )
        extra: dict[str, bool] = {"start_new_session": True} if os.name == "posix" else {}
        proc = await asyncio.create_subprocess_exec(
            *args,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            **extra,
        )
        try:
            stdout, stdout_truncated, stderr, stderr_truncated = await asyncio.wait_for(
                self._collect(proc, self.max_output_bytes), timeout=self.timeout
            )
        except TimeoutError:
            await self._kill(proc)
            return ToolError(
                output="",
                message=f"Command timed out after {self.timeout} seconds",
                brief="Bash command timed out.",
            )
        except asyncio.CancelledError:
            # The tool task was cancelled (Ctrl+C, a sibling failure...): the
            # child must not keep running detached from the cancelled turn.
            await self._kill(proc)
            raise
        stdout_text = stdout.decode("utf-8", errors="replace").strip()
        stderr_text = stderr.decode("utf-8", errors="replace").strip()
        output_text = "\n".join(filter(None, [stdout_text, stderr_text]))
        if stdout_truncated or stderr_truncated:
            note = f"[output truncated to {self.max_output_bytes} bytes per stream]"
            output_text = f"{output_text}\n{note}" if output_text else note
        if proc.returncode == 0:
            return ToolOk(output=output_text)
        else:
            return ToolError(
                output=output_text,
                message=f"Command failed with exit code {proc.returncode}",
                brief="Bash command failed.",
            )


async def agent_loop(chat_provider: ChatProvider, toolset: Toolset):
    system_prompt = "You are a helpful assistant."
    history: list[Message] = []

    while True:
        try:
            user_input = input("You: ").strip()
        except (EOFError, KeyboardInterrupt):
            break
        if not user_input:
            continue
        if user_input.lower() in {"exit", "quit"}:
            break

        history.append(Message(role="user", content=user_input))

        while True:
            result = await kosong.step(
                chat_provider=chat_provider,
                system_prompt=system_prompt,
                toolset=toolset,
                history=history,
            )

            tool_results = await result.tool_results()

            assistant_message = result.message
            tool_messages = [tool_result_to_message(tr) for tr in tool_results]

            history.append(assistant_message)
            history.extend(tool_messages)

            if s := assistant_message.extract_text():
                print("Assistant:\n", textwrap.indent(s, "  "))
            for tool_msg in tool_messages:
                if s := tool_msg.extract_text():
                    print("Tool:\n", textwrap.indent(s, "  "))

            if not result.tool_calls:
                break


def tool_result_to_message(result: ToolResult) -> Message:
    return_value = result.return_value
    content = return_value.output
    message = return_value.message
    if isinstance(content, str):
        if return_value.is_error:
            # Providers only serialize `content`, so without an explicit marker a
            # failure that carries its explanation in `message` (timeouts, missing
            # files, malformed arguments...) looks like an empty success.
            if message and message not in content:
                content = f"[error] {message}" + (f"\n{content}" if content else "")
            elif not content:
                content = "[error]"
        elif not content and message:
            content = message
    return Message(
        role="tool",
        tool_call_id=result.tool_call_id,
        content=content,
    )


async def main():
    load_dotenv()

    parser = ArgumentParser(description="A simple agent.")
    parser.add_argument(
        "provider",
        choices=["openai", "anthropic", "google"],
        help="The chat provider to use.",
    )
    parser.add_argument(
        "--with-bash",
        action="store_true",
        help="Enable Bash tool.",
    )
    args = parser.parse_args()

    provider: Literal["openai", "anthropic", "google"] = args.provider
    with_bash: bool = args.with_bash

    provider_upper = provider.upper()
    base_url = os.getenv(f"{provider_upper}_BASE_URL")
    api_key = os.getenv(f"{provider_upper}_API_KEY")
    model = os.getenv(f"{provider_upper}_MODEL_NAME")

    match provider:
        case "openai":
            from kosong.contrib.chat_provider.openai_responses import OpenAIResponses

            base_url = base_url or "https://api.openai.com/v1"
            if api_key is None:
                raise ValueError("Expect OPENAI_API_KEY environment variable")
            model = model or "gpt-5"

            chat_provider = OpenAIResponses(base_url=base_url, api_key=api_key, model=model)
        case "anthropic":
            from kosong.contrib.chat_provider.anthropic import Anthropic

            base_url = base_url or "https://api.anthropic.com"
            if api_key is None:
                raise ValueError("Expect ANTHROPIC_API_KEY environment variable")
            model = model or "claude-sonnet-4-5"

            chat_provider = Anthropic(
                base_url=base_url, api_key=api_key, model=model, default_max_tokens=50_000
            )
        case "google":
            from kosong.contrib.chat_provider.google_genai import GoogleGenAI

            api_key = api_key or os.getenv("GEMINI_API_KEY")
            if api_key is None:
                raise ValueError("Expect GOOGLE_API_KEY or GEMINI_API_KEY environment variable")
            model = model or "gemini-3-pro-preview"
            chat_provider = GoogleGenAI(
                base_url=base_url, api_key=api_key, model=model
            ).with_thinking("high")

    toolset = SimpleToolset()
    if with_bash:
        toolset += BashTool()

    await agent_loop(chat_provider, toolset)


if __name__ == "__main__":
    asyncio.run(main())
