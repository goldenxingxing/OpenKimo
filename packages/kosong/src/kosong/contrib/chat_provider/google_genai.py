try:
    from google import genai as _  # noqa: F401
except ModuleNotFoundError as exc:
    raise ModuleNotFoundError(
        "Google Gemini support requires the optional dependency 'google-genai'. "
        'Install with `pip install "kosong[contrib]"`.'
    ) from exc

import asyncio
import base64
import copy
import inspect
import ipaddress
import json
import mimetypes
import socket
import urllib.parse
import uuid
from collections.abc import AsyncIterator, Sequence
from typing import TYPE_CHECKING, Any, Self, TypedDict, Unpack, cast

import httpx
from google import genai
from google.genai import client as genai_client
from google.genai import errors as genai_errors
from google.genai.types import (
    Content,
    FunctionCall,
    FunctionDeclaration,
    FunctionResponse,
    FunctionResponsePart,
    GenerateContentConfig,
    GenerateContentResponse,
    GenerateContentResponseUsageMetadata,
    HttpOptions,
    Part,
    ThinkingConfig,
    ThinkingLevel,
    Tool,
    ToolConfig,
)

from kosong.chat_provider import (
    APIStatusError,
    APITimeoutError,
    ChatProvider,
    ChatProviderError,
    FinishReason,
    StreamedMessagePart,
    ThinkingEffort,
    TokenUsage,
    convert_httpx_error,
    normalize_finish_reason,
)
from kosong.message import (
    AudioURLPart,
    ContentPart,
    ImageURLPart,
    Message,
    TextPart,
    ThinkPart,
    ToolCall,
)
from kosong.tooling import Tool as KosongTool
from kosong.tooling import ToolReturnValue

if TYPE_CHECKING:

    def type_check(google_genai: "GoogleGenAI"):
        _: ChatProvider = google_genai


class GoogleGenAI:
    """
    Chat provider backed by Google's Gemini API.
    """

    name = "google_genai"

    class GenerationKwargs(TypedDict, total=False):
        max_output_tokens: int | None
        temperature: float | None
        top_k: int | None
        top_p: float | None
        # Thinking configuration for supported models
        thinking_config: ThinkingConfig | None
        # Tool configuration
        tool_config: ToolConfig | None
        # Extra headers
        http_options: HttpOptions | None

    def __init__(
        self,
        *,
        model: str,
        api_key: str | None = None,
        base_url: str | None = None,
        stream: bool = True,
        vertexai: bool | None = None,
        default_headers: dict[str, str] | None = None,
        **client_kwargs: Any,
    ):
        self._model = model
        self._stream = stream
        self._base_url = base_url
        http_options = HttpOptions(base_url=base_url, headers=default_headers)
        self._client: genai_client.Client = genai.Client(
            http_options=http_options,
            api_key=api_key,
            vertexai=vertexai,
            **client_kwargs,
        )
        self._generation_kwargs: GoogleGenAI.GenerationKwargs = {}

    @property
    def model_name(self) -> str:
        return self._model

    @property
    def thinking_effort(self) -> "ThinkingEffort | None":
        thinking_config = self._generation_kwargs.get("thinking_config")
        if thinking_config is None:
            return None

        # For gemini-3 models that use thinking_level
        thinking_level = thinking_config.thinking_level
        if thinking_level is not None:
            match thinking_level:
                case ThinkingLevel.LOW | ThinkingLevel.MINIMAL:
                    return "low"
                case ThinkingLevel.MEDIUM:
                    return "medium"
                case ThinkingLevel.HIGH:
                    return "high"
                case _:
                    return None

        # For other models that use thinking_budget
        thinking_budget = thinking_config.thinking_budget
        if thinking_budget is not None:
            if thinking_budget == 0:
                return "off"
            if thinking_budget <= 1024:
                return "low"
            if thinking_budget <= 4096:
                return "medium"
            return "high"
        return None

    async def generate(
        self,
        system_prompt: str,
        tools: Sequence[KosongTool],
        history: Sequence[Message],
    ) -> "GoogleGenAIStreamedMessage":
        config = GenerateContentConfig(**self._generation_kwargs)
        config.system_instruction = system_prompt
        config.tools = [tool_to_google_genai(tool) for tool in tools]

        try:
            # Off the event loop: the conversion downloads any image or audio URL
            # in the history with a synchronous client.
            contents = await asyncio.to_thread(messages_to_google_genai_contents, history)
            if self._stream:
                stream_response = await self._client.aio.models.generate_content_stream(  # type: ignore[reportUnknownMemberType]
                    model=self._model,
                    contents=contents,  # type: ignore[reportArgumentType]
                    config=config,
                )
                return GoogleGenAIStreamedMessage(stream_response)
            else:
                response = await self._client.aio.models.generate_content(  # type: ignore[reportUnknownMemberType]
                    model=self._model,
                    contents=contents,  # type: ignore[reportArgumentType]
                    config=config,
                )
                return GoogleGenAIStreamedMessage(response)
        except ChatProviderError:
            raise
        except httpx.HTTPError as e:
            # Media downloads during history conversion raise raw httpx errors;
            # route them through the shared converter so timeouts, connection
            # failures and HTTP status codes keep their retryable types.
            raise convert_httpx_error(e) from e
        except Exception as e:  # genai_errors.APIError and others
            raise _convert_error(e) from e

    def with_thinking(self, effort: "ThinkingEffort") -> Self:
        thinking_config = ThinkingConfig(include_thoughts=True)

        # Map thinking effort to budget tokens
        if "gemini-3" in self._model:
            match effort:
                case "off":
                    # Gemini 3 cannot disable thinking entirely; at least stop
                    # exposing thought summaries when thinking is turned off.
                    thinking_config.include_thoughts = False
                case "low":
                    thinking_config.thinking_level = ThinkingLevel.LOW
                case "medium":
                    # FIXME: medium not supported yet, use high
                    thinking_config.thinking_level = ThinkingLevel.HIGH
                case "high" | "xhigh" | "max":
                    # xhigh/max are Anthropic-specific; degrade to HIGH for Gemini.
                    thinking_config.thinking_level = ThinkingLevel.HIGH
        else:
            match effort:
                case "off":
                    thinking_config.thinking_budget = 0
                    thinking_config.include_thoughts = False
                case "low":
                    thinking_config.thinking_budget = 1024
                    thinking_config.include_thoughts = True
                case "medium":
                    thinking_config.thinking_budget = 4096
                    thinking_config.include_thoughts = True
                case "high" | "xhigh" | "max":
                    # xhigh/max are Anthropic-specific; cap at Gemini's highest budget.
                    thinking_config.thinking_budget = 32_000
                    thinking_config.include_thoughts = True

        return self.with_generation_kwargs(thinking_config=thinking_config)

    def with_generation_kwargs(self, **kwargs: Unpack[GenerationKwargs]) -> Self:
        """
        Copy the chat provider, updating the generation kwargs with the given values.

        Returns:
            Self: A new instance of the chat provider with updated generation kwargs.
        """
        new_self = copy.copy(self)
        new_self._generation_kwargs = copy.deepcopy(self._generation_kwargs)
        new_self._generation_kwargs.update(kwargs)
        return new_self

    @property
    def model_parameters(self) -> dict[str, Any]:
        """
        The parameters of the model to use.

        For tracing/logging purposes.
        """
        return {
            "model": self._model,
            "base_url": self._base_url,
            **self._generation_kwargs,
        }


class GoogleGenAIStreamedMessage:
    def __init__(self, response: GenerateContentResponse | AsyncIterator[GenerateContentResponse]):
        self._response_stream: AsyncIterator[GenerateContentResponse] | None = None
        if isinstance(response, GenerateContentResponse):
            self._iter = self._convert_non_stream_response(response)
        else:
            self._response_stream = response
            self._iter = self._convert_stream_response(response)
        self._id: str | None = None
        self._usage: GenerateContentResponseUsageMetadata | None = None
        self._finish_reason: FinishReason | None = None

    async def aclose(self) -> None:
        """Release the underlying HTTP response.

        Abandoning the iteration — a cancelled generation, a caller that stops
        early — otherwise leaves the connection held until the GC finalizes
        this generator. `kosong.generate` calls this in a finally.
        """
        await self._iter.aclose()
        if self._response_stream is not None:
            # Unlike the stream wrapper, the SDK's response stream is not an
            # async generator we own, so closing our own iterator does not
            # release its HTTP connection.
            await _aclose_stream(self._response_stream)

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

    def _record_finish_reason(self, candidate: Any) -> None:
        raw = getattr(candidate, "finish_reason", None)
        if raw is not None:
            self._finish_reason = normalize_finish_reason(str(getattr(raw, "value", raw)))

    @property
    def usage(self) -> TokenUsage | None:
        if self._usage is None:
            return None
        cached = self._usage.cached_content_token_count or 0
        thoughts = self._usage.thoughts_token_count or 0
        return TokenUsage(
            # Gemini's prompt_token_count already includes cached_content_token_count.
            input_other=max(0, (self._usage.prompt_token_count or 0) - cached),
            # candidates_token_count excludes thinking tokens, which are billed
            # as output; without them the reported output/context usage is
            # undercounted.
            output=(self._usage.candidates_token_count or 0) + thoughts,
            input_cache_read=cached,
            input_cache_creation=0,
            reasoning_output=thoughts,
        )

    async def _convert_non_stream_response(
        self,
        response: GenerateContentResponse,
    ) -> AsyncIterator[StreamedMessagePart]:
        # Extract usage information
        if response.usage_metadata:
            self._usage = response.usage_metadata
        # Extract ID if available
        if response.response_id is not None:
            self._id = response.response_id

        # Process candidates
        for candidate in response.candidates or []:
            self._record_finish_reason(candidate)
            parts = candidate.content.parts if candidate.content else None
            if not parts:
                continue
            for part in parts:
                async for message_part in self._process_part_async(part):
                    yield message_part

    async def _convert_stream_response(
        self,
        response_stream: AsyncIterator[GenerateContentResponse],
    ) -> AsyncIterator[StreamedMessagePart]:
        try:
            async for response in response_stream:
                # Extract ID from first response
                if not self._id and response.response_id is not None:
                    self._id = response.response_id

                # Extract usage information
                if response.usage_metadata:
                    self._usage = response.usage_metadata

                # Process candidates
                for candidate in response.candidates or []:
                    self._record_finish_reason(candidate)
                    parts = candidate.content.parts if candidate.content else None
                    if not parts:
                        continue
                    for part in parts:
                        async for message_part in self._process_part_async(part):
                            yield message_part
        except genai_errors.APIError as exc:
            raise _convert_error(exc) from exc
        except httpx.HTTPError as exc:
            raise convert_httpx_error(exc) from exc
        finally:
            # Release the HTTP response on early exit and on error too.
            await _aclose_stream(response_stream)

    def _process_part(self, part: Part):
        """Process a single part and yield message components (synchronous generator).

        Handles different part types from Gemini API:
        - synthetic thinking parts (part.thought is True)
        - encrypted thinking parts (part.thought_signature is not None)
        - text parts
        - function calls
        """
        if part.thought:
            # Synthetic thinking part. The signature must travel back with the
            # thought or the history is rejected on replay, so keep it in
            # ThinkPart.encrypted (base64, like the tool-call signature).
            signature = part.thought_signature
            if part.text or signature:
                yield ThinkPart(
                    think=part.text or "",
                    encrypted=base64.b64encode(signature).decode("ascii") if signature else None,
                )
        elif part.text:
            # Regular text part
            yield TextPart(text=part.text)
        elif part.function_call:
            func_call = part.function_call
            if func_call.name is None:
                # Skip function calls without a name
                return
            id_ = func_call.id or uuid.uuid4().hex
            tool_call_id = f"{func_call.name}_{id_}"
            # Gemini uses thought_signature to store the encrypted thinking signature.
            # part.thought is synthetic
            # See: https://colab.research.google.com/github/GoogleCloudPlatform/generative-ai/blob/main/gemini/thinking/intro_thought_signatures.ipynb
            thought_signature_b64 = (
                base64.b64encode(part.thought_signature).decode("ascii")
                if part.thought_signature
                else None
            )
            yield ToolCall(
                id=tool_call_id,
                function=ToolCall.FunctionBody(
                    name=func_call.name,
                    arguments=json.dumps(func_call.args) if func_call.args else "{}",
                ),
                extras={
                    "thought_signature_b64": thought_signature_b64,
                }
                if thought_signature_b64
                else None,
            )

    async def _process_part_async(self, part: Part) -> AsyncIterator[StreamedMessagePart]:
        """Async wrapper for _process_part."""
        for message_part in self._process_part(part):
            yield message_part


def tool_to_google_genai(tool: KosongTool) -> Tool:
    """Convert a Kosong tool to GoogleGenAI tool format."""
    # Use parameters_json_schema instead of parameters to bypass the SDK's
    # Pydantic validation (extra='forbid') which rejects standard JSON Schema
    # metadata fields like $schema, $id, $comment, examples, etc.
    # This is the SDK's official way to pass raw JSON Schema directly to the API.
    return Tool(
        function_declarations=[
            FunctionDeclaration(
                name=tool.name,
                description=tool.description,
                parameters_json_schema=tool.parameters,
            )
        ]
    )


_MAX_MEDIA_BYTES = 32 * 1024 * 1024
_MEDIA_URL_SCHEMES = frozenset({"http", "https"})
_IMAGE_MIME_TYPES = ("image/png", "image/jpeg", "image/gif", "image/webp")
_AUDIO_MIME_TYPES = (
    "audio/wav",
    "audio/mp3",
    "audio/aiff",
    "audio/aac",
    "audio/ogg",
    "audio/flac",
)


async def _aclose_stream(stream: object) -> None:
    """Best-effort close of an SDK response stream or async generator."""
    closer = getattr(stream, "aclose", None) or getattr(stream, "close", None)
    if closer is None:
        return
    try:
        result = closer()
        if inspect.isawaitable(result):
            await result
    except Exception:
        # Cleanup only: a transport error here must not hide the generation
        # result or the original exception.
        pass


def _ensure_public_media_url(url: str) -> None:
    """Reject media URLs that would make this process fetch a non-public target.

    The URL arrives in the conversation, so it can point at loopback, the LAN,
    cloud metadata endpoints or a non-HTTP scheme (``file:``, ``gopher:``).
    Only http(s) URLs that resolve exclusively to globally routable addresses
    are fetched. httpx does not follow redirects by default, so a 3xx response
    cannot hop to a private target behind this check.
    """
    parsed = urllib.parse.urlsplit(url)
    scheme = parsed.scheme.lower()
    if scheme not in _MEDIA_URL_SCHEMES:
        raise ChatProviderError(f"Unsupported media URL scheme: {parsed.scheme or '(none)'}")
    host = parsed.hostname
    if not host:
        raise ChatProviderError(f"Media URL has no host: {url}")
    try:
        port = parsed.port or (443 if scheme == "https" else 80)
    except ValueError as exc:
        raise ChatProviderError(f"Media URL has an invalid port: {url}") from exc
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise ChatProviderError(f"Could not resolve media URL host: {host}") from exc
    addresses = {str(info[4][0]) for info in infos}
    if not addresses:
        raise ChatProviderError(f"Could not resolve media URL host: {host}")
    for address in addresses:
        try:
            ip = ipaddress.ip_address(address.split("%", 1)[0])
        except ValueError as exc:
            raise ChatProviderError(
                f"Media URL host resolved to an invalid address: {address}"
            ) from exc
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        if (
            not ip.is_global
            or ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_unspecified
        ):
            raise ChatProviderError(
                f"Media URL host {host} resolves to a non-public address; refusing to fetch"
            )


def _download_media(url: str) -> tuple[bytes, str | None]:
    """Fetch a media URL, bounded in time, in size and to public hosts.

    The URL arrives in the conversation, so nothing guarantees it is small,
    public, or that the server answers promptly. `generate` runs the whole
    conversion off the event loop, so this staying synchronous is fine;
    blocking the loop on it, as it used to, was not.

    Returns the body and the response Content-Type (None when absent).
    """
    _ensure_public_media_url(url)
    with httpx.stream("GET", url, timeout=30.0) as response:
        response.raise_for_status()
        content_type = response.headers.get("content-type")
        chunks: list[bytes] = []
        total = 0
        for chunk in response.iter_bytes():
            total += len(chunk)
            if total > _MAX_MEDIA_BYTES:
                raise ChatProviderError(f"Media at {url} is larger than {_MAX_MEDIA_BYTES} bytes")
            chunks.append(chunk)
    return b"".join(chunks), content_type


def _decode_data_url(url: str, *, kind: str) -> tuple[bytes, str]:
    """Decode a base64 ``data:`` URL into (bytes, media type)."""
    # data:[<media-type>][;base64],<data>
    res = url[5:].split(";base64,", 1)
    if len(res) != 2:
        raise ChatProviderError(f"Invalid data URL for {kind}: {url}")
    media_type, data_b64 = res
    supported = _IMAGE_MIME_TYPES if kind == "image" else _AUDIO_MIME_TYPES
    if media_type not in supported:
        raise ChatProviderError(
            f"Unsupported media type for base64 {kind}: {media_type}, url: {url}. "
            f"Supported types: {supported}"
        )
    return base64.b64decode(data_b64), media_type


def _guess_mime_type(url: str, *, kind: str, default: str) -> str:
    mime_type, _ = mimetypes.guess_type(url)
    if mime_type and mime_type.startswith(f"{kind}/"):
        return mime_type
    return default


def _media_type_from_content_type(content_type: str | None, *, kind: str, fallback: str) -> str:
    """Pick the mime type for downloaded media: Content-Type first, then the URL guess."""
    if content_type:
        media_type = content_type.split(";", 1)[0].strip().lower()
        supported = _IMAGE_MIME_TYPES if kind == "image" else _AUDIO_MIME_TYPES
        if media_type in supported:
            return media_type
    return fallback


def _image_bytes_and_mime(url: str) -> tuple[bytes, str]:
    if url.startswith("data:"):
        return _decode_data_url(url, kind="image")
    data_bytes, content_type = _download_media(url)
    guessed = _guess_mime_type(url, kind="image", default="image/png")
    return data_bytes, _media_type_from_content_type(content_type, kind="image", fallback=guessed)


def _audio_bytes_and_mime(url: str) -> tuple[bytes, str]:
    if url.startswith("data:"):
        return _decode_data_url(url, kind="audio")
    data_bytes, content_type = _download_media(url)
    guessed = _guess_mime_type(url, kind="audio", default="audio/mp3")
    return data_bytes, _media_type_from_content_type(content_type, kind="audio", fallback=guessed)


def _image_url_part_to_google_genai(part: ImageURLPart) -> Part:
    """Convert an image URL part to GoogleGenAI format."""
    data_bytes, mime_type = _image_bytes_and_mime(part.image_url.url)
    return Part.from_bytes(data=data_bytes, mime_type=mime_type)


def _audio_url_part_to_google_genai(part: AudioURLPart) -> Part:
    """Convert an audio URL part to GoogleGenAI format."""
    data_bytes, mime_type = _audio_bytes_and_mime(part.audio_url.url)
    return Part.from_bytes(data=data_bytes, mime_type=mime_type)


def _tool_result_media_part(url: str, *, kind: str) -> FunctionResponsePart:
    """Convert a media URL from a tool result into a Gemini function-response part.

    Gemini cannot fetch arbitrary http(s)/data URLs given as ``file_uri``, and
    ``from_uri`` raises when no mime type can be guessed from the URI. Inline
    the bytes instead, and pass through only the file references the API can
    resolve itself (``gs://`` objects and uploaded ``files/...`` names).
    """
    if url.startswith("data:"):
        data_bytes, mime_type = _decode_data_url(url, kind=kind)
        return FunctionResponsePart.from_bytes(data=data_bytes, mime_type=mime_type)
    default = "image/png" if kind == "image" else "audio/mp3"
    if url.startswith("gs://") or url.startswith("files/"):
        return FunctionResponsePart.from_uri(
            file_uri=url, mime_type=_guess_mime_type(url, kind=kind, default=default)
        )
    data_bytes, mime_type = (
        _image_bytes_and_mime(url) if kind == "image" else _audio_bytes_and_mime(url)
    )
    return FunctionResponsePart.from_bytes(data=data_bytes, mime_type=mime_type)


def _tool_result_to_response_and_parts(
    parts: list[ContentPart],
) -> tuple[dict[str, str], list[FunctionResponsePart]]:
    """Convert tool response content to Gemini function response format."""
    genai_parts: list[FunctionResponsePart] = []
    response: str = ""

    for part in parts:
        if isinstance(part, TextPart):
            if part.text:
                response += part.text
        elif isinstance(part, ImageURLPart):
            genai_parts.append(_tool_result_media_part(part.image_url.url, kind="image"))
        elif isinstance(part, AudioURLPart):
            genai_parts.append(_tool_result_media_part(part.audio_url.url, kind="audio"))
        else:
            # Skip unsupported parts (like ThinkPart, etc.)
            continue

    return {"output": response}, genai_parts


def _tool_call_id_to_name(tool_call_id: str, tool_name_by_id: dict[str, str]) -> str:
    """Resolve Gemini `FunctionResponse.name` from a tool_call_id."""
    if tool_call_id in tool_name_by_id:
        return tool_name_by_id[tool_call_id]
    # Fallback for older ids of the form "{tool_name}_{id}".
    # rsplit, not split: the id is "{tool_name}_{id}" and tool names have
    # underscores in them — "get_weather_12345" split from the left gives "get".
    return tool_call_id.rsplit("_", 1)[0]


def _tool_message_to_function_response_part(
    message: Message,
    *,
    tool_name_by_id: dict[str, str],
) -> Part:
    if message.role != "tool":  # pragma: no cover - defensive guard
        raise ChatProviderError("Expected a tool message.")
    if message.tool_call_id is None:
        raise ChatProviderError("Tool response is missing `tool_call_id`.")

    response_data, tool_result_parts = _tool_result_to_response_and_parts(message.content)
    return Part(
        function_response=FunctionResponse(
            name=_tool_call_id_to_name(message.tool_call_id, tool_name_by_id),
            response=response_data,
            parts=tool_result_parts,
        )
    )


def _tool_messages_to_google_genai_content(
    messages: Sequence[Message],
    *,
    tool_name_by_id: dict[str, str],
    expected_tool_call_ids: Sequence[str] | None = None,
    require_all_expected: bool = False,
) -> Content:
    """Pack one-or-more tool results into a single Gemini "user" turn.

    VertexAI-backed Gemini enforces that, for a tool-calling turn, the next
    turn contains the same number of `functionResponse` parts as the preceding
    `functionCall` parts. Packing multiple tool results into a single "user"
    Content keeps us compliant and avoids ordering issues from parallel tool
    execution.
    """
    if not messages:
        raise ChatProviderError("Expected at least one tool message.")

    expected_index: dict[str, int] = (
        {tool_call_id: i for i, tool_call_id in enumerate(expected_tool_call_ids)}
        if expected_tool_call_ids is not None
        else {}
    )
    seen_tool_call_ids: set[str] = set()
    indexed_messages = list(enumerate(messages))
    indexed_messages.sort(
        key=lambda t: (expected_index.get(cast(str, t[1].tool_call_id), 10**9), t[0])
    )

    parts: list[Part] = []
    actual_tool_call_ids: list[str] = []
    for _, message in indexed_messages:
        if message.tool_call_id is None:
            raise ChatProviderError("Tool response is missing `tool_call_id`.")
        if message.tool_call_id in seen_tool_call_ids:
            raise ChatProviderError(f"Duplicate tool response for id: {message.tool_call_id}")
        seen_tool_call_ids.add(message.tool_call_id)
        actual_tool_call_ids.append(message.tool_call_id)
        parts.append(
            _tool_message_to_function_response_part(message, tool_name_by_id=tool_name_by_id)
        )

    if expected_tool_call_ids is not None and require_all_expected:
        expected_set = set(expected_tool_call_ids)
        missing = [
            tool_call_id
            for tool_call_id in expected_tool_call_ids
            if tool_call_id not in seen_tool_call_ids
        ]
        extra = [
            tool_call_id
            for tool_call_id in actual_tool_call_ids
            if tool_call_id not in expected_set
        ]
        if missing:
            raise ChatProviderError(f"Missing tool responses for ids: {missing}")
        if extra:
            raise ChatProviderError(f"Unexpected tool responses for ids: {extra}")

    return Content(role="user", parts=parts)


def messages_to_google_genai_contents(messages: Sequence[Message]) -> list[Content]:
    """Convert internal messages into a Gemini contents list.

    Tool results for a tool-calling turn are packed into a single "user" message
    with N `functionResponse` parts matching the preceding "model" message's
    N `functionCall` parts. This avoids ordering issues from parallel tool
    execution and satisfies VertexAI's stricter validation.
    """
    contents: list[Content] = []
    tool_name_by_id: dict[str, str] = {}

    i = 0
    while i < len(messages):
        message = messages[i]

        if message.role == "assistant" and message.tool_calls:
            contents.append(message_to_google_genai(message))
            expected_tool_call_ids: list[str] = []
            for tool_call in message.tool_calls:
                tool_name_by_id[tool_call.id] = tool_call.function.name
                expected_tool_call_ids.append(tool_call.id)

            # Collect consecutive tool messages that correspond to this turn.
            j = i + 1
            tool_messages: list[Message] = []
            while j < len(messages) and messages[j].role == "tool":
                tool_messages.append(messages[j])
                j += 1

            if tool_messages:
                contents.append(
                    _tool_messages_to_google_genai_content(
                        tool_messages,
                        tool_name_by_id=tool_name_by_id,
                        expected_tool_call_ids=expected_tool_call_ids,
                        require_all_expected=True,
                    )
                )
                i = j
                continue

            i += 1
            continue

        if message.role == "tool":
            # Tool message without an immediately preceding tool-calling assistant
            # message (e.g. truncated history). Convert it best-effort.
            contents.append(
                _tool_messages_to_google_genai_content([message], tool_name_by_id=tool_name_by_id)
            )
            i += 1
            continue

        contents.append(message_to_google_genai(message))
        i += 1

    return contents


def message_to_google_genai(message: Message) -> Content:
    """Convert a single internal message into GoogleGenAI wire format."""
    role = message.role

    if role == "tool":
        raise ChatProviderError(
            "Tool messages must be converted via messages_to_google_genai_contents "
            "to preserve tool-call ordering and tool-response packing."
        )

    if role == "system":
        # GoogleGenAI does not support system messages in the conversation
        # (Content.role accepts only "user" and "model"). Map it to a special
        # user message, like the Anthropic provider does.
        return Content(
            role="user",
            parts=[Part.from_text(text=f"<system>{message.extract_text(sep='\n')}</system>")],
        )

    # GoogleGenAI uses: "user" and "model" (not "assistant")
    google_genai_role = "model" if role == "assistant" else role
    parts: list[Part] = []

    # Handle content parts
    for part in message.content:
        if isinstance(part, TextPart):
            parts.append(Part.from_text(text=part.text))
        elif isinstance(part, ImageURLPart):
            parts.append(_image_url_part_to_google_genai(part))
        elif isinstance(part, AudioURLPart):
            parts.append(_audio_url_part_to_google_genai(part))
        elif isinstance(part, ThinkPart):
            if part.encrypted:
                # Replay the thought with its signature: Gemini requires the
                # signature back on the same turn it was issued for.
                try:
                    signature = base64.b64decode(part.encrypted)
                except ValueError:
                    continue
                parts.append(Part(text=part.think, thought=True, thought_signature=signature))
            # A synthetic thought summary (no signature) is not replayed.
            continue
        else:
            # Skip unsupported parts
            continue

    # Handle tool calls for assistant messages
    for tool_call in message.tool_calls or []:
        if tool_call.function.arguments:
            try:
                parsed_arguments = json.loads(tool_call.function.arguments, strict=False)
            except json.JSONDecodeError as exc:  # pragma: no cover - defensive guard
                raise ChatProviderError("Tool call arguments must be valid JSON.") from exc
            if not isinstance(parsed_arguments, dict):
                raise ChatProviderError("Tool call arguments must be a JSON object.")
            args = cast(dict[str, object], parsed_arguments)
        else:
            args = {}

        function_call = FunctionCall(
            name=tool_call.function.name,
            args=args,
        )
        function_call_part = Part(function_call=function_call)
        # Add thought_signature back to function_call
        if tool_call.extras and "thought_signature_b64" in tool_call.extras:
            function_call_part.thought_signature = base64.b64decode(
                cast(str, tool_call.extras["thought_signature_b64"])
            )
        parts.append(function_call_part)

    return Content(role=google_genai_role, parts=parts)


def _convert_error(error: Exception) -> ChatProviderError:
    """Convert a GoogleGenAI error to a Kosong chat provider error."""
    # Handle specific GoogleGenAI error types with detailed status code mapping
    if isinstance(error, genai_errors.ClientError):
        # 4xx client errors
        status_code = getattr(error, "code", 400)
        if status_code == 401:
            return APIStatusError(401, f"Authentication failed: {error}")
        elif status_code == 403:
            return APIStatusError(403, f"Permission denied: {error}")
        elif status_code == 429:
            return APIStatusError(429, f"Rate limit exceeded: {error}")
        return APIStatusError(status_code, str(error))
    elif isinstance(error, genai_errors.ServerError):
        # 5xx server errors
        status_code = getattr(error, "code", 500)
        return APIStatusError(status_code, f"Server error: {error}")
    elif isinstance(error, genai_errors.APIError):
        # Generic API errors
        status_code = getattr(error, "code", 500)
        return APIStatusError(status_code, str(error))
    elif isinstance(error, TimeoutError):
        return APITimeoutError(f"Request timed out: {error}")
    else:
        # Fallback for unexpected errors
        return ChatProviderError(f"Unexpected GoogleGenAI error: {error}")


if __name__ == "__main__":

    async def main():
        import os
        from typing import override

        from pydantic import BaseModel

        import kosong
        from kosong.tooling import CallableTool2, ToolOk
        from kosong.tooling.simple import SimpleToolset

        chat = GoogleGenAI(
            model="gemini-3-pro-preview",
            vertexai=True,
            api_key=os.getenv("VERTEXAI_API_KEY"),
        ).with_thinking("high")
        system_prompt = "You are a helpful assistant."

        class GetWeatherParams(BaseModel):
            city: str

        class GetWeather(CallableTool2[GetWeatherParams]):
            name: str = "get_weather"
            description: str = "Get the weather of a city"
            params: type[GetWeatherParams] = GetWeatherParams

            @override
            async def __call__(self, params: GetWeatherParams) -> ToolReturnValue:
                return ToolOk(output="Sunny")

        toolset = SimpleToolset()
        toolset += GetWeather()
        history = [
            Message(
                role="user",
                content=(
                    "What's the weather like in Beijing and Shanghai? "
                    "Spawn parallel tool calls to get the answer."
                ),
            )
        ]
        result = await kosong.step(chat, system_prompt, toolset, history)
        tool_results = await result.tool_results()

        assistant_message = result.message
        tool_messages = [
            Message(role="tool", content=tr.return_value.output, tool_call_id=tr.tool_call_id)
            for tr in tool_results
        ]
        history.extend([assistant_message] + tool_messages)

        async for part in await chat.generate(system_prompt, toolset.tools, history):
            print(part.model_dump(exclude_none=True))

    import asyncio

    from dotenv import load_dotenv

    load_dotenv()
    asyncio.run(main())
