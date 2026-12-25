import copy
import logging
import uuid
from collections.abc import AsyncIterator, Sequence
from typing import TYPE_CHECKING, Any, Self, TypedDict, Unpack, cast, get_args

import httpx
from openai import AsyncStream, OpenAIError
from openai.types.responses import (
    Response,
    ResponseInputItemParam,
    ResponseInputParam,
    ResponseOutputMessageParam,
    ResponseOutputTextParam,
    ResponseReasoningItemParam,
    ResponseStreamEvent,
    ResponseUsage,
    ToolParam,
)
from openai.types.responses.response_function_call_output_item_list_param import (
    ResponseFunctionCallOutputItemListParam,
)
from openai.types.responses.response_input_file_content_param import (
    ResponseInputFileContentParam,
)
from openai.types.responses.response_input_file_param import ResponseInputFileParam
from openai.types.responses.response_input_message_content_list_param import (
    ResponseInputMessageContentListParam,
)
from openai.types.shared.reasoning import Reasoning
from openai.types.shared.reasoning_effort import ReasoningEffort
from openai.types.shared_params.responses_model import ResponsesModel

from kosong.chat_provider import (
    ChatProvider,
    ChatProviderError,
    FinishReason,
    RetryableChatProvider,
    StreamedMessagePart,
    ThinkingEffort,
    TokenUsage,
    normalize_finish_reason,
)
from kosong.chat_provider.openai_common import (
    close_replaced_openai_client,
    close_response_stream,
    convert_error,
    create_openai_client,
    reasoning_effort_to_thinking_effort,
    thinking_effort_to_reasoning_effort,
)
from kosong.contrib.chat_provider.common import ToolMessageConversion
from kosong.message import (
    AudioURLPart,
    ContentPart,
    ImageURLPart,
    Message,
    TextPart,
    ThinkPart,
    ToolCall,
)
from kosong.tooling import Tool

logger = logging.getLogger(__name__)

if TYPE_CHECKING:

    def type_check(openai_responses: "OpenAIResponses"):
        _: ChatProvider = openai_responses
        _: RetryableChatProvider = openai_responses


def get_openai_models_set() -> set[str]:
    """Return a set of all available OpenAI response models.

    This extracts all literal values from the ResponsesModel TypeAlias, which includes
    both ChatModel and additional response-specific models.
    """
    responses_model_args = get_args(ResponsesModel)
    # responses_model_args is (str, ChatModel, Literal[...])
    # Extract from ChatModel (index 1)
    chat_models = set(get_args(responses_model_args[1]))
    # Extract from the Literal part (index 2)
    response_models = set(get_args(responses_model_args[2]))

    return chat_models | response_models


_openai_models = get_openai_models_set()


def is_openai_model(model_name: str) -> bool:
    """Judge if the model name is an OpenAI model."""
    return model_name in _openai_models


class OpenAIResponses:
    """
    A chat provider that uses the OpenAI Responses API.

    Similar to `OpenAILegacy`, but uses `client.responses` under the hood.

    This provider enables reasoning when `reasoning_effort` is set.
    If you want to use a non-reasoning model, please use `OpenAILegacy` instead.

    >>> chat_provider = OpenAIResponses(model="gpt-5-codex", api_key="sk-1234567890")
    >>> chat_provider.name
    'openai-responses'
    >>> chat_provider.model_name
    'gpt-5-codex'
    """

    name = "openai-responses"

    class GenerationKwargs(TypedDict, total=False):
        max_output_tokens: int | None
        max_tool_calls: int | None
        reasoning_effort: ReasoningEffort | None
        temperature: float | None
        top_logprobs: float | None
        top_p: float | None
        user: str | None

    def __init__(
        self,
        *,
        model: str,
        api_key: str | None = None,
        base_url: str | None = None,
        stream: bool = True,
        tool_message_conversion: ToolMessageConversion | None = None,
        **client_kwargs: Any,
    ):
        self._model = model
        self._stream = stream
        self._tool_message_conversion: ToolMessageConversion | None = tool_message_conversion
        self._api_key: str | None = api_key
        self._base_url: str | None = base_url
        self._client_kwargs: dict[str, Any] = dict(client_kwargs)
        self._client = create_openai_client(
            api_key=self._api_key,
            base_url=self._base_url,
            client_kwargs=self._client_kwargs,
        )
        self._generation_kwargs: OpenAIResponses.GenerationKwargs = {}

    @property
    def model_name(self) -> str:
        return self._model

    @property
    def thinking_effort(self) -> ThinkingEffort | None:
        reasoning_effort = self._generation_kwargs.get("reasoning_effort")
        if reasoning_effort is None:
            return None
        return reasoning_effort_to_thinking_effort(reasoning_effort)

    async def generate(
        self,
        system_prompt: str,
        tools: Sequence[Tool],
        history: Sequence[Message],
    ) -> "OpenAIResponsesStreamedMessage":
        inputs: ResponseInputParam = []
        if system_prompt:
            system_message: ResponseInputItemParam = {"role": "system", "content": system_prompt}
            if is_openai_model(self.model_name):
                system_message["role"] = "developer"
            inputs.append(system_message)
        # The `Message` type is OpenAI-compatible for Responses API `input` messages.

        for message in history:
            inputs.extend(self._convert_message(message))

        generation_kwargs: dict[str, Any] = {}
        generation_kwargs.update(self._generation_kwargs)
        reasoning_effort = generation_kwargs.pop("reasoning_effort", None)
        if reasoning_effort is not None:
            generation_kwargs["reasoning"] = Reasoning(
                effort=reasoning_effort,
                summary="auto",
            )
            generation_kwargs["include"] = ["reasoning.encrypted_content"]

        try:
            response = await self._client.responses.create(
                stream=self._stream,
                model=self._model,
                input=inputs,
                tools=[_convert_tool(tool) for tool in tools],
                store=False,
                **generation_kwargs,
            )
            return OpenAIResponsesStreamedMessage(response)
        except (OpenAIError, httpx.HTTPError) as e:
            raise convert_error(e) from e

    def on_retryable_error(self, error: BaseException) -> bool:
        old_client = self._client
        self._client = create_openai_client(
            api_key=self._api_key,
            base_url=self._base_url,
            client_kwargs=self._client_kwargs,
        )
        close_replaced_openai_client(old_client, client_kwargs=self._client_kwargs)
        return True

    def with_thinking(self, effort: ThinkingEffort) -> Self:
        reasoning_effort = thinking_effort_to_reasoning_effort(effort)
        return self.with_generation_kwargs(reasoning_effort=reasoning_effort)

    def with_generation_kwargs(self, **kwargs: Unpack[GenerationKwargs]) -> Self:
        """
        Copy the chat provider, updating the generation kwargs with the given values.

        Returns:
            Self: A new instance of the chat provider with updated generation kwargs.
        """
        new_self = copy.copy(self)
        new_self._generation_kwargs = copy.deepcopy(self._generation_kwargs)
        new_self._generation_kwargs.update(kwargs)
        # Copies must not share a client: on_retryable_error closes the replaced
        # client, which would break the original or sibling copies.
        new_self._client = create_openai_client(
            api_key=self._api_key,
            base_url=self._base_url,
            client_kwargs=self._client_kwargs,
        )
        return new_self

    @property
    def model_parameters(self) -> dict[str, Any]:
        """
        The parameters of the model to use.

        For tracing/logging purposes.
        """

        model_parameters: dict[str, Any] = {"base_url": str(self._client.base_url)}
        model_parameters.update(self._generation_kwargs)
        return model_parameters

    def _convert_message(self, message: Message) -> list[ResponseInputItemParam]:
        """Convert a single message to OpenAI Responses input format.

        Rules:
        - role in {user, assistant}: map to EasyInputMessageParam with role kept
        role == system: map to role=developer for OpenAI models, otherwise kept
        content: str kept; list[ContentPart] mapped to ResponseInputMessageContentListParam
        - role == tool: map to FunctionCallOutput with call_id and output
        """

        role = message.role
        if is_openai_model(self.model_name) and role == "system":
            role = "developer"

        # tool role → function_call_output (return value from a prior tool call)
        if role == "tool":
            call_id = message.tool_call_id or ""
            if self._tool_message_conversion == "extract_text":
                content = message.extract_text(sep="\n")
            else:
                content = message.content
            output = _message_content_to_function_output_items(content)

            return [
                {
                    "call_id": call_id,
                    "output": output,
                    "type": "function_call_output",
                }
            ]

        result: list[ResponseInputItemParam] = []

        # user/system/assistant → message input item
        if len(message.content) > 0:
            # Split into two kinds of blocks: contiguous non-ThinkPart message blocks, and
            # contiguous ThinkPart groups (grouped by the same `encrypted` value)
            pending_parts: list[ContentPart] = []

            def flush_pending_parts() -> None:
                if not pending_parts:
                    return
                if role == "assistant":
                    output_items = _content_parts_to_output_items(pending_parts)
                    if not output_items:
                        # Nothing replayable (e.g. only unsupported parts): never
                        # send a message item with an empty content list.
                        pending_parts.clear()
                        return
                    # the "id" key is missing by purpose
                    result.append(
                        cast(
                            ResponseOutputMessageParam,
                            {
                                "content": output_items,
                                "role": role,
                                "type": "message",
                            },
                        )
                    )
                else:
                    result.append(
                        {
                            "content": _content_parts_to_input_items(pending_parts),
                            "role": role,
                            "type": "message",
                        }
                    )
                pending_parts.clear()

            i = 0
            n = len(message.content)
            while i < n:
                part = message.content[i]
                if isinstance(part, ThinkPart):
                    # Flush accumulated non-reasoning parts first
                    flush_pending_parts()
                    # Aggregate consecutive ThinkPart items with the same `encrypted` value
                    encrypted_value = part.encrypted
                    summaries = [{"type": "summary_text", "text": part.think or ""}]
                    i += 1
                    while i < n:
                        next_part = message.content[i]
                        if not isinstance(next_part, ThinkPart):
                            break
                        if next_part.encrypted != encrypted_value:
                            break
                        summaries.append({"type": "summary_text", "text": next_part.think or ""})
                        i += 1
                    if encrypted_value is None and not any(s["text"] for s in summaries):
                        # A reasoning shell with neither text nor an encrypted payload:
                        # replaying it sends an empty summary with no id and no blob,
                        # which carries no reasoning state at all.
                        continue
                    reasoning: dict[str, Any] = {"summary": summaries, "type": "reasoning"}
                    if encrypted_value is not None:
                        # `encrypted_content` is Optional[str]: sending an explicit
                        # `null` is not the same as omitting the key.
                        reasoning["encrypted_content"] = encrypted_value
                    result.append(cast(ResponseReasoningItemParam, reasoning))
                else:
                    pending_parts.append(part)
                    i += 1

            # Handle remaining trailing non-reasoning parts
            flush_pending_parts()

        for tool_call in message.tool_calls or []:
            result.append(
                {
                    "arguments": tool_call.function.arguments or "{}",
                    "call_id": tool_call.id,
                    "name": tool_call.function.name,
                    "type": "function_call",
                }
            )

        return result


# Sent in place of an empty content/output list: the Responses API rejects both.
_UNSUPPORTED_CONTENT_TEXT = "[unsupported content omitted]"

# Inline audio subtypes the ``input_file`` hand-off can name a file extension for.
_AUDIO_DATA_URI_EXTENSIONS = {"mp3": "mp3", "mpeg": "mp3", "wav": "wav"}


def _convert_tool(tool: Tool) -> ToolParam:
    """Convert a Kosong tool to an OpenAI Responses tool."""
    return {
        "type": "function",
        "name": tool.name,
        "description": tool.description,
        "parameters": tool.parameters,
        "strict": False,
    }


def _content_parts_to_input_items(parts: list[ContentPart]) -> ResponseInputMessageContentListParam:
    """Map internal ContentPart list → ResponseInputMessageContentListParam items."""
    items: ResponseInputMessageContentListParam = []
    for part in parts:
        if isinstance(part, TextPart):
            if part.text:
                items.append({"type": "input_text", "text": part.text})
        elif isinstance(part, ImageURLPart):
            # default detail
            url = part.image_url.url
            items.append(
                {
                    "type": "input_image",
                    "detail": "auto",
                    "image_url": url,
                }
            )
        elif isinstance(part, AudioURLPart):
            mapped = _map_audio_url_to_input_item(part.audio_url.url)
            if mapped is not None:
                items.append(mapped)
        else:
            # Unknown content – ignore
            continue
    if parts and not items:
        # Every part was unsupported (e.g. an audio format we cannot map). An empty
        # content list is rejected by the API, so leave a visible marker instead.
        items.append({"type": "input_text", "text": _UNSUPPORTED_CONTENT_TEXT})
    return items


def _content_parts_to_output_items(parts: list[ContentPart]) -> list[ResponseOutputTextParam]:
    """Map internal ContentPart list → ResponseOutputTextParam list items."""
    items: list[ResponseOutputTextParam] = []
    for part in parts:
        if isinstance(part, TextPart):
            if part.text:
                items.append({"type": "output_text", "text": part.text, "annotations": []})
        else:
            # Unknown content – ignore
            continue
    return items


def _message_content_to_function_output_items(
    content: str | list[ContentPart],
) -> str | ResponseFunctionCallOutputItemListParam:
    """Map ContentPart list → ResponseFunctionCallOutputItemListParam items."""
    output: str | ResponseFunctionCallOutputItemListParam
    # If tool_result_process is `extract_text`, patch all text parts into one string
    if isinstance(content, str):
        output = content
    else:
        items: ResponseFunctionCallOutputItemListParam = []
        for part in content:
            if isinstance(part, TextPart):
                if part.text:
                    items.append({"type": "input_text", "text": part.text})
            elif isinstance(part, ImageURLPart):
                url = part.image_url.url
                items.append({"type": "input_image", "image_url": url})
            elif isinstance(part, AudioURLPart):
                mapped = _map_audio_url_to_file_content(part.audio_url.url)
                if mapped is not None:
                    items.append(mapped)
            else:
                continue
        # An empty output list is rejected by the API: leave a visible marker.
        output = items if items else _UNSUPPORTED_CONTENT_TEXT
    return output


def _parse_audio_data_uri(url: str) -> tuple[str, str] | None:
    """Return ``(extension, base64_payload)`` for a supported inline audio URI.

    Returns ``None`` — and logs why — for a malformed URI or an audio subtype the
    ``input_file`` hand-off cannot name. Silently dropping it left an empty content
    list behind, which the API rejects.
    """
    try:
        header, b64 = url.split(",", 1)
    except ValueError:
        logger.warning("Ignoring audio data URI without a payload separator")
        return None
    if "/" not in header:
        logger.warning("Ignoring malformed audio data URI header")
        return None
    subtype = header.split("/", 1)[1].split(";", 1)[0].lower()
    ext = _AUDIO_DATA_URI_EXTENSIONS.get(subtype)
    if ext is None:
        logger.warning(
            "Ignoring inline audio of unsupported subtype %r (supported: %s)",
            subtype,
            ", ".join(sorted(set(_AUDIO_DATA_URI_EXTENSIONS.values()))),
        )
        return None
    return ext, b64


def _map_audio_url_to_input_item(url: str) -> ResponseInputFileParam | None:
    """Map audio URL/data URI to an input content item (always an input_file).

    OpenAI Responses message content no longer accepts `input_audio`, so both inline
    data and remote URLs are converted to `input_file` items instead.
    """
    if url.startswith("data:audio/"):
        parsed = _parse_audio_data_uri(url)
        if parsed is None:
            return None
        ext, b64 = parsed
        item: ResponseInputFileParam = {"type": "input_file", "file_data": b64}
        item["filename"] = f"inline.{ext}"
        return item
    if url.startswith("http://") or url.startswith("https://"):
        return {"type": "input_file", "file_url": url}
    logger.warning("Ignoring audio URL that is neither inline data nor http(s)")
    return None


def _map_audio_url_to_file_content(url: str) -> ResponseInputFileContentParam | None:
    """Map audio URL/data URI to a file content item for function_call_output.

    Same rules as ``_map_audio_url_to_input_item``: only the subtypes with a known
    extension are mapped, and the inline payload is always given a filename.
    """
    if url.startswith("http://") or url.startswith("https://"):
        return {"type": "input_file", "file_url": url}
    if url.startswith("data:audio/"):
        parsed = _parse_audio_data_uri(url)
        if parsed is None:
            return None
        ext, b64 = parsed
        return {"type": "input_file", "file_data": b64, "filename": f"inline.{ext}"}
    logger.warning("Ignoring audio URL that is neither inline data nor http(s)")
    return None


class OpenAIResponsesStreamedMessage:
    def __init__(self, response: Response | AsyncStream[ResponseStreamEvent]):
        self._response: AsyncStream[ResponseStreamEvent] | None = None
        if isinstance(response, Response):
            self._iter = self._convert_non_stream_response(response)
        else:
            # Kept beyond the generator: an async generator that never started
            # runs no `finally`, so `aclose()` could not reach the stream to close it.
            self._response = response
            self._iter = self._convert_stream_response(response)
        self._id: str | None = None
        self._usage: ResponseUsage | None = None
        self._finish_reason: FinishReason | None = None

    async def aclose(self) -> None:
        """Release the underlying HTTP response.

        Abandoning the iteration — a cancelled generation, a caller that stops
        early — otherwise leaves the connection held until the GC finalizes
        this generator. `kosong.generate` calls this in a finally.
        """
        try:
            await self._iter.aclose()
        finally:
            if self._response is not None:
                await close_response_stream(self._response)

    def __aiter__(self) -> AsyncIterator[StreamedMessagePart]:
        return self

    async def __anext__(self) -> StreamedMessagePart:
        return await self._iter.__anext__()

    @property
    def id(self) -> str | None:
        return self._id

    @property
    def trace_id(self) -> str | None:
        return None

    @property
    def finish_reason(self) -> FinishReason | None:
        """Why the model stopped; known once iteration has finished."""
        return self._finish_reason

    def _record_finish_reason(self, response: Response) -> None:
        status = getattr(response, "status", None)
        if status == "failed":
            # A failed response is not a normal completion: surface the API's error
            # instead of reporting a `stop`.
            error = getattr(response, "error", None)
            message = getattr(error, "message", None) or (
                str(error) if error is not None else "unknown error"
            )
            raise ChatProviderError(f"OpenAI response failed: {message}")
        if status == "incomplete":
            details = response.incomplete_details
            self._finish_reason = normalize_finish_reason(details.reason if details else None)
        elif status == "completed":
            # A turn that stopped to run tools is `tool_calls`, not `stop`.
            has_tool_call = any(
                getattr(item, "type", None) == "function_call" for item in response.output or []
            )
            self._finish_reason = "tool_calls" if has_tool_call else "stop"

    @property
    def usage(self) -> TokenUsage | None:
        if self._usage:
            cached = 0
            other_input = self._usage.input_tokens
            if self._usage.input_tokens_details and self._usage.input_tokens_details.cached_tokens:
                cached = self._usage.input_tokens_details.cached_tokens
                other_input -= cached
            return TokenUsage(
                input_other=other_input,
                output=self._usage.output_tokens,
                input_cache_read=cached,
            )
        return None

    async def _convert_non_stream_response(
        self, response: Response
    ) -> AsyncIterator[StreamedMessagePart]:
        """Convert a non-streaming Responses API result into message parts."""
        self._id = response.id
        self._usage = response.usage
        self._record_finish_reason(response)
        for item in response.output:
            if item.type == "message":
                for content in item.content or []:
                    if content.type == "output_text":
                        yield TextPart(text=content.text)
            elif item.type == "function_call":
                yield ToolCall(
                    id=item.call_id or str(uuid.uuid4()),
                    function=ToolCall.FunctionBody(
                        name=item.name,
                        arguments=item.arguments,
                    ),
                )
            elif item.type == "reasoning":
                emitted = False
                for summary in item.summary or []:
                    emitted = True
                    yield ThinkPart(
                        think=summary.text,
                        encrypted=item.encrypted_content,
                    )
                if not emitted and item.encrypted_content:
                    # No summary text, but the encrypted blob still carries the
                    # reasoning state: drop it and the next turn cannot replay it.
                    yield ThinkPart(think="", encrypted=item.encrypted_content)

    async def _convert_stream_response(
        self, response: AsyncStream[ResponseStreamEvent]
    ) -> AsyncIterator[StreamedMessagePart]:
        """Convert streaming Responses events into message parts.

        ``function_call`` items are accumulated by ``item_id`` and emitted as one
        complete ``ToolCall`` when the item finishes. The API carries ``item_id``
        on every delta precisely because events for concurrent output items may
        interleave, and a ``ToolCallPart`` can only be merged into the most
        recent ``ToolCall`` — streaming the deltas through in arrival order would
        splice arguments into the wrong call. The cost is that tool-call
        arguments no longer stream in token by token; they arrive complete.
        """
        pending_fc: dict[str, tuple[str, str, list[str]]] = {}
        emitted_fc: set[str] = set()
        terminal_seen = False

        def emit_fc(item_id: str) -> ToolCall | None:
            if item_id in emitted_fc or item_id not in pending_fc:
                return None
            call_id, name, parts = pending_fc.pop(item_id)
            emitted_fc.add(item_id)
            return ToolCall(
                id=call_id,
                function=ToolCall.FunctionBody(name=name, arguments="".join(parts)),
            )

        try:
            async for chunk in response:
                if chunk.type == "response.output_text.delta":
                    yield TextPart(text=chunk.delta)
                elif chunk.type == "response.created":
                    # The response id, the same thing the non-streaming path
                    # reports. This used to be set from each output item's own
                    # id below, so `GenerateResult.id` meant a different thing
                    # depending on whether the call streamed.
                    self._id = chunk.response.id
                elif chunk.type == "response.output_item.added":
                    item = chunk.item
                    if item.type == "function_call":
                        initial = [item.arguments] if item.arguments else []
                        pending_fc[item.id] = (
                            item.call_id or str(uuid.uuid4()),
                            item.name,
                            initial,
                        )
                elif chunk.type == "response.output_item.done":
                    item = chunk.item
                    if item.type == "function_call":
                        # output_item.done carries the authoritative full
                        # arguments; prefer them over the accumulated deltas,
                        # which may be partial if function_call_arguments.done
                        # has not arrived yet.
                        entry = pending_fc.get(item.id)
                        if entry is not None and item.arguments:
                            entry[2][:] = [item.arguments]
                        fc = emit_fc(item.id)
                        if fc is not None:
                            yield fc
                    elif item.type == "reasoning":
                        yield ThinkPart(think="", encrypted=item.encrypted_content)
                elif chunk.type == "response.function_call_arguments.delta":
                    entry = pending_fc.get(chunk.item_id)
                    if entry is not None:
                        entry[2].append(chunk.delta)
                elif chunk.type == "response.function_call_arguments.done":
                    # The done event carries the authoritative full arguments.
                    entry = pending_fc.get(chunk.item_id)
                    if entry is not None:
                        entry[2][:] = [chunk.arguments]
                        fc = emit_fc(chunk.item_id)
                        if fc is not None:
                            yield fc
                elif chunk.type == "response.reasoning_summary_part.added":
                    yield ThinkPart(think="")
                elif chunk.type == "response.reasoning_summary_text.delta":
                    yield ThinkPart(think=chunk.delta)
                elif chunk.type == "response.failed":
                    error = getattr(chunk.response, "error", None)
                    message = getattr(error, "message", None) or (
                        str(error) if error is not None else "unknown error"
                    )
                    raise ChatProviderError(f"OpenAI response failed: {message}")
                elif chunk.type == "response.completed" or chunk.type == "response.incomplete":
                    terminal_seen = True
                    self._id = chunk.response.id
                    self._usage = chunk.response.usage
                    self._record_finish_reason(chunk.response)
            if not terminal_seen:
                # A stream that ends without `response.completed`/`response.incomplete`
                # was cut off: the buffered function calls are partial, and completing
                # them on EOF would run a tool with silently truncated arguments.
                raise ChatProviderError("OpenAI response stream ended before a terminal event")
            # Stream completed: flush any function_call whose done event never
            # arrived, so a call is never silently dropped.
            for item_id in list(pending_fc):
                fc = emit_fc(item_id)
                if fc is not None:
                    yield fc
        except (OpenAIError, httpx.HTTPError) as e:
            raise convert_error(e) from e
        finally:
            await close_response_stream(response)


if __name__ == "__main__":

    async def _dev_main():
        # Non-streaming example
        chat = OpenAIResponses(model="gpt-5-codex", stream=True)
        system_prompt = "You are a helpful assistant."
        history = [Message(role="user", content="Hello, how are you?")]

        from kosong import generate

        result = await generate(chat, system_prompt, [], history)
        print(result.message)
        print(result.usage)
        history.append(result.message)

        # Streaming example with tools
        tools = [
            Tool(
                name="get_weather",
                description="Get the weather",
                parameters={
                    "type": "object",
                    "properties": {
                        "city": {
                            "type": "string",
                            "description": "The city to get the weather for.",
                        },
                    },
                },
            )
        ]
        history.append(Message(role="user", content="What's the weather in Beijing?"))
        result = await generate(chat, system_prompt, tools, history)
        print(result.message)
        print(result.usage)
        history.append(result.message)
        for tool_call in result.message.tool_calls or []:
            assert tool_call.function.name == "get_weather"
            history.append(Message(role="tool", tool_call_id=tool_call.id, content="Sunny"))
        result = await generate(chat, system_prompt, tools, history)
        print(result.message)
        print(result.usage)

    import asyncio

    from dotenv import load_dotenv

    load_dotenv(override=True)
    asyncio.run(_dev_main())
