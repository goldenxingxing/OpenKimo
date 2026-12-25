from collections.abc import Sequence
from dataclasses import dataclass, field

from loguru import logger

from kosong.chat_provider import (
    APIEmptyResponseError,
    ChatProvider,
    FinishReason,
    StreamedMessagePart,
    TokenUsage,
)
from kosong.message import ContentPart, Message, TextPart, ThinkPart, ToolCall, ToolCallPart
from kosong.tooling import Tool
from kosong.utils.aio import Callback, callback


async def generate(
    chat_provider: ChatProvider,
    system_prompt: str,
    tools: Sequence[Tool],
    history: Sequence[Message],
    *,
    on_message_part: Callback[[StreamedMessagePart], None] | None = None,
    on_tool_call: Callback[[ToolCall], None] | None = None,
    on_trace_id: Callback[[str | None], None] | None = None,
) -> "GenerateResult":
    """
    Generate one message based on the given context.
    Parts of the message will be streamed to the specified callbacks if provided.

    Args:
        chat_provider: The chat provider to use for generation.
        system_prompt: The system prompt to use for generation.
        tools: The tools available for the model to call.
        history: The message history to use for generation.
        on_message_part: An optional callback to be called for each raw message part.
        on_tool_call: An optional callback to be called for each complete tool call.
        on_trace_id: An optional callback fired with the request's ``x-trace-id``
            response header as soon as it is available (before streaming starts).

    Returns:
        A `GenerateResult` with the generated message and metadata such as the token usage
        (if available).
        All parts in the message are guaranteed to be complete and merged as much as possible.

    Raises:
        APIConnectionError: If the API connection fails.
        APITimeoutError: If the API request times out.
        APIStatusError: If the API returns a status code of 4xx or 5xx.
        APIEmptyResponseError: If the API returns an empty response.
        ChatProviderError: If any other recognized chat provider error occurs.
    """
    message = Message(role="assistant", content=[])
    pending_part: ContentPart | None = None  # non-tool content part currently incomplete
    # Tool calls are appended to message.tool_calls in arrival order and merged
    # by tool_call_id so interleaved parallel calls never splice into one slot.
    tool_calls_by_id: dict[str, ToolCall] = {}
    last_tool_call: ToolCall | None = None
    pending_tool_calls: list[ToolCall] = []  # ToolCalls not yet passed to on_tool_call
    # The tool call most recently created or extended by a delta. On a `length`
    # cutoff this is the call that was actually truncated (interleaved parallel
    # calls may finish out of header order).
    active_tool_call: ToolCall | None = None

    async def _dispatch_pending_tool_calls() -> None:
        nonlocal active_tool_call, last_tool_call
        pending = list(pending_tool_calls)
        pending_tool_calls.clear()
        for tool_call in pending:
            # A dispatched call is complete: late deltas for it must be dropped
            # rather than splicing into an object on_tool_call already saw.
            tool_calls_by_id.pop(tool_call.id, None)
            if last_tool_call is tool_call:
                last_tool_call = None
            if active_tool_call is tool_call:
                active_tool_call = None
            if on_tool_call:
                await callback(on_tool_call, tool_call)

    logger.trace("Generating with history: {history}", history=history)
    stream = await chat_provider.generate(system_prompt, tools, history)
    try:
        if on_trace_id:
            # Inside the try so an exception or cancellation here still closes
            # the stream that was just acquired.
            # getattr for robustness against third-party StreamedMessage
            # implementations that predate the trace_id property.
            await callback(on_trace_id, getattr(stream, "trace_id", None))
        async for part in stream:
            logger.trace("Received part: {part}", part=part)
            if on_message_part:
                await callback(on_message_part, part.model_copy(deep=True))

            if isinstance(part, ToolCall):
                if pending_part is not None:
                    _message_append(message, pending_part)
                    pending_part = None
                if message.tool_calls is None:
                    message.tool_calls = []
                message.tool_calls.append(part)
                tool_calls_by_id[part.id] = part
                last_tool_call = part
                active_tool_call = part
                pending_tool_calls.append(part)
            elif isinstance(part, ToolCallPart):
                if pending_part is not None:
                    _message_append(message, pending_part)
                    pending_part = None
                if part.tool_call_id is not None:
                    target = tool_calls_by_id.get(part.tool_call_id)
                else:
                    # Providers that don't tag deltas attach them to the most
                    # recent tool call (sequential tool-call streaming).
                    target = last_tool_call
                if target is not None:
                    target.merge_in_place(part)
                    active_tool_call = target
                # An orphan ToolCallPart (no matching/earlier ToolCall) is dropped,
                # as _message_append always did for unmerged ToolCallParts.
            else:
                # Non-tool content after tool calls marks them complete.
                await _dispatch_pending_tool_calls()
                if pending_part is None:
                    pending_part = part
                elif not pending_part.merge_in_place(part):  # try merge into the pending part
                    # unmergeable part must push the pending part to the buffer
                    _message_append(message, pending_part)
                    pending_part = part
    finally:
        # Close it here rather than leaving it to the GC: on a cancellation
        # mid-stream the provider's HTTP response is still open, and nobody
        # else is going to do it. getattr for robustness against third-party
        # StreamedMessage implementations, like trace_id above.
        aclose = getattr(stream, "aclose", None)
        if aclose is not None:
            await aclose()

    # end of message
    finish_reason: FinishReason | None = getattr(stream, "finish_reason", None)
    undispatched_tool_calls: list[ToolCall] = []
    if pending_part is not None:
        _message_append(message, pending_part)
    if pending_tool_calls:
        if finish_reason == "length":
            # The output token limit cut off generation: the tool call that was
            # most recently extended has incomplete arguments and must not run,
            # while the others were complete. Leave only that one undispatched,
            # which for sequential streams is the trailing one.
            held = active_tool_call
            if held is None or not any(tc is held for tc in pending_tool_calls):
                held = pending_tool_calls[-1]
            for index, tc in enumerate(pending_tool_calls):
                if tc is held:
                    del pending_tool_calls[index]
                    break
            undispatched_tool_calls.append(held)
        await _dispatch_pending_tool_calls()

    if not message.content and not message.tool_calls:
        raise APIEmptyResponseError("The API returned an empty response.")

    # A response with only ThinkPart (no TextPart, no tool calls) indicates an
    # abnormal termination — typically a stream interruption or max_tokens
    # exhaustion during reasoning.  The model should always produce visible
    # output after thinking; a think-only response is never intentional.
    has_think = any(isinstance(p, ThinkPart) for p in message.content)
    # Any non-think content (text, image/audio/video, third-party ContentPart)
    # means this is not a think-only response.
    has_other_content = any(
        not isinstance(p, ThinkPart) and not (isinstance(p, TextPart) and not p.text.strip())
        for p in message.content
    )
    if has_think and not has_other_content and not message.tool_calls:
        raise APIEmptyResponseError(
            "The API returned a response containing only thinking content "
            "without any text or tool calls. This usually indicates the "
            "stream was interrupted or the output token budget was exhausted "
            "during reasoning."
        )

    return GenerateResult(
        id=stream.id,
        message=message,
        usage=stream.usage,
        trace_id=getattr(stream, "trace_id", None),
        finish_reason=finish_reason,
        undispatched_tool_calls=undispatched_tool_calls,
    )


@dataclass(frozen=True, slots=True)
class GenerateResult:
    """The result of a generation."""

    id: str | None
    """The ID of the generated message."""
    message: Message
    """The generated message."""
    usage: TokenUsage | None
    """The token usage of the generated message."""
    trace_id: str | None = None
    """The ``x-trace-id`` response header of the request, if the provider exposes it."""
    finish_reason: FinishReason | None = None
    """Why the model stopped, if the provider said; ``"length"`` means it was cut off."""
    undispatched_tool_calls: list[ToolCall] = field(default_factory=list[ToolCall])
    """Tool calls in `message` that were not passed to ``on_tool_call``: the one the
    output token limit cut off. The caller still owes each of them a result."""


def _message_append(message: Message, part: StreamedMessagePart) -> None:
    match part:
        case ContentPart():
            message.content.append(part)
        case ToolCall():
            if message.tool_calls is None:
                message.tool_calls = []
            message.tool_calls.append(part)
        case _:
            # may be an orphaned `ToolCallPart`
            return
