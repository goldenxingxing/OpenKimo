"""
Kosong is an LLM abstraction layer designed for modern AI agent applications.
It unifies message structures, asynchronous tool orchestration, and pluggable chat providers so you
can build agents with ease and avoid vendor lock-in.

Key features:

- `kosong.generate` creates a completion stream and merges streamed message parts (including
  content and tool calls) from any `ChatProvider` into a complete `Message` plus optional
  `TokenUsage`.
- `kosong.step` layers tool dispatch (`Tool`, `Toolset`, `SimpleToolset`) over `generate`,
  exposing `StepResult` with awaited tool outputs and streaming callbacks.
- Message structures and tool abstractions live under `kosong.message` and `kosong.tooling`.

Example:

```python
import asyncio

from pydantic import BaseModel

import kosong
from kosong import StepResult
from kosong.contrib.chat_provider.openai_legacy import OpenAILegacy
from kosong.message import Message
from kosong.tooling import CallableTool2, ToolOk, ToolReturnValue
from kosong.tooling.simple import SimpleToolset


class AddToolParams(BaseModel):
    a: int
    b: int


class AddTool(CallableTool2[AddToolParams]):
    name: str = "add"
    description: str = "Add two integers."
    params: type[AddToolParams] = AddToolParams

    async def __call__(self, params: AddToolParams) -> ToolReturnValue:
        return ToolOk(output=str(params.a + params.b))


async def main() -> None:
    provider = OpenAILegacy(
        base_url="https://api.openai.com/v1",
        api_key="your_openai_api_key_here",
        model="gpt-4o",
    )

    toolset = SimpleToolset()
    toolset += AddTool()

    history = [
        Message(role="user", content="Please add 2 and 3 with the add tool."),
    ]

    result: StepResult = await kosong.step(
        chat_provider=provider,
        system_prompt="You are a precise math tutor.",
        toolset=toolset,
        history=history,
    )
    print(result.message)
    print(await result.tool_results())


asyncio.run(main())
```
"""

import asyncio
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from loguru import logger

from kosong._generate import GenerateResult, generate
from kosong.chat_provider import ChatProvider, FinishReason, StreamedMessagePart, TokenUsage
from kosong.message import Message, ToolCall
from kosong.tooling import ToolError, ToolResult, ToolResultFuture, Toolset
from kosong.utils.aio import Callback

# Explicitly import submodules
from . import chat_provider, contrib, message, tooling, utils

logger.disable("kosong")

__all__ = [
    # submodules
    "chat_provider",
    "tooling",
    "message",
    "utils",
    "contrib",
    # classes and functions
    "generate",
    "GenerateResult",
    "step",
    "StepResult",
]


async def step(
    chat_provider: ChatProvider,
    system_prompt: str,
    toolset: Toolset,
    history: Sequence[Message],
    *,
    on_message_part: Callback[[StreamedMessagePart], None] | None = None,
    on_tool_result: Callable[[ToolResult], None] | None = None,
    on_trace_id: Callback[[str | None], None] | None = None,
) -> "StepResult":
    """
    Run one agent "step". In one step, the function generates LLM response based on the given
    context for exactly one time. All new message parts will be streamed to `on_message_part` in
    real-time if provided. Tool calls will be handled by `toolset`. The generated message will be
    returned in a `StepResult`. Depending on the toolset implementation, the tool calls may be
    handled asynchronously and the results need to be fetched with `await result.tool_results()`.

    The message history will NOT be modified in this function.

    The token usage will be returned in the `StepResult` if available.

    Raises:
        APIConnectionError: If the API connection fails.
        APITimeoutError: If the API request times out.
        APIStatusError: If the API returns a status code of 4xx or 5xx.
        APIEmptyResponseError: If the API returns an empty response.
        ChatProviderError: If any other recognized chat provider error occurs.
        asyncio.CancelledError: If the step is cancelled.
    """

    tool_calls: list[ToolCall] = []
    # One future per tool call, by position — NOT keyed by tool_call.id: ids
    # are not guaranteed unique within a response, and a dict keyed by id let
    # a duplicate overwrite (and leak) the earlier call's future.
    tool_result_futures: list[ToolResultFuture] = []
    # Set once this step is aborting. A done callback that was already queued
    # on the event loop before remove_done_callback() still runs, so the
    # callback itself must stay quiet after an abort.
    aborted = False

    def future_done_callback(future: ToolResultFuture):
        if aborted or not on_tool_result:
            return
        try:
            result = future.result()
        except asyncio.CancelledError:
            return
        on_tool_result(result)

    async def on_tool_call(tool_call: ToolCall):
        tool_calls.append(tool_call)
        result = toolset.handle(tool_call)

        if isinstance(result, ToolResult):
            future = ToolResultFuture()
            future.add_done_callback(future_done_callback)
            future.set_result(result)
        else:
            future = result
            future.add_done_callback(future_done_callback)
        tool_result_futures.append(future)

    try:
        result = await generate(
            chat_provider,
            system_prompt,
            toolset.tools,
            history,
            on_message_part=on_message_part,
            on_tool_call=on_tool_call,
            on_trace_id=on_trace_id,
        )
    except BaseException:
        # Cancel all the futures to avoid hanging tasks. Any exception at all:
        # this used to name only ChatProviderError and CancelledError, and
        # anything else out of generate() — an on_message_part callback
        # raising, a provider error nobody mapped, a conversion failure —
        # left the tool tasks running with no one awaiting them.
        aborted = True
        for future in tool_result_futures:
            future.remove_done_callback(future_done_callback)
            future.cancel()
        # Drain shielded: a second cancellation while waiting must not
        # interrupt the children's own cleanup (e.g. subprocess teardown) or
        # replace the exception we are about to re-raise.
        if tool_result_futures:
            drain = asyncio.gather(*tool_result_futures, return_exceptions=True)
            while not drain.done():
                try:
                    await asyncio.shield(drain)
                except asyncio.CancelledError:
                    continue
        raise

    for tool_call in result.undispatched_tool_calls:
        tool_calls.append(tool_call)
        future = ToolResultFuture()
        future.add_done_callback(future_done_callback)
        future.set_result(
            ToolResult(tool_call_id=tool_call.id, return_value=_truncated_tool_call_error())
        )
        tool_result_futures.append(future)

    return StepResult(
        result.id,
        result.message,
        result.usage,
        tool_calls,
        tool_result_futures,
        trace_id=result.trace_id,
        finish_reason=result.finish_reason,
    )


def _truncated_tool_call_error() -> ToolError:
    return ToolError(
        message=(
            "Your reply hit the output token limit while you were writing the arguments "
            "of this tool call, so the arguments are incomplete and the call was not "
            "executed. Call it again. If the arguments are large (for example long file "
            "content), split the work into several smaller calls."
        ),
        brief="Not run: arguments cut off by the output token limit",
    )


@dataclass(frozen=True, slots=True)
class StepResult:
    id: str | None
    """The ID of the generated message."""

    message: Message
    """The message generated in this step."""

    usage: TokenUsage | None
    """The token usage in this step."""

    tool_calls: list[ToolCall]
    """All the tool calls generated in this step."""

    _tool_result_futures: list[ToolResultFuture]
    """@private The futures of the results, positionally parallel to `tool_calls`."""

    trace_id: str | None = None
    """The ``x-trace-id`` response header of the request, if the provider exposes it."""

    finish_reason: FinishReason | None = None
    """Why the model stopped, if the provider said; ``"length"`` means it was cut off."""

    async def tool_results(self) -> list[ToolResult]:
        """All the tool results returned by corresponding tool calls."""
        futures = [future for future in self._tool_result_futures if future is not None]
        if not futures:
            return []

        try:
            results: list[ToolResult] = []
            # Positional: the future for a call sits at the call's own index,
            # so duplicate tool_call ids still map to their own futures.
            for future in futures:
                result = await future
                results.append(result)
            return results
        finally:
            # one exception should cancel all the futures to avoid hanging tasks
            for future in futures:
                future.cancel()
            await asyncio.gather(*futures, return_exceptions=True)
