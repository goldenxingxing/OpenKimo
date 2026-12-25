from __future__ import annotations

import json
from typing import Any, cast

from kosong.chat_provider import (
    APIConnectionError,
    APIStatusError,
    APITimeoutError,
    ChatProviderError,
    StreamedMessagePart,
    TokenUsage,
)
from kosong.message import (
    AudioURLPart,
    ImageURLPart,
    TextPart,
    ThinkPart,
    ToolCall,
    ToolCallPart,
    VideoURLPart,
)


def parse_echo_script(
    script: str,
) -> tuple[list[StreamedMessagePart], str | None, TokenUsage | None]:
    parts: list[StreamedMessagePart] = []
    message_id: str | None = None
    usage: TokenUsage | None = None

    for lineno, raw_line in enumerate(script.splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#") or line.startswith("```"):
            continue
        if line.lower() == "echo":
            continue
        key, sep, payload = line.partition(":")
        if not sep:
            raise ChatProviderError(f"Invalid echo DSL at line {lineno}: {raw_line!r}")

        kind = key.strip().lower()
        # Echo DSL syntax: `kind: value` consumes exactly ONE separator space
        # after the colon. Any additional leading spaces belong to the value
        # (e.g. `text:  world!` -> `" world!"`), so test scripts can assert
        # intentional leading whitespace. Trailing/usage fields strip fully.
        payload = payload[1:] if payload.startswith(" ") else payload
        if kind == "error":
            _raise_simulated_error(payload.strip(), lineno, raw_line)
        if kind == "id":
            message_id = _strip_quotes(payload.strip())
            continue
        if kind == "usage":
            usage = _parse_usage(payload)
            continue

        part = _parse_part(kind, payload, lineno, raw_line)
        parts.append(part)

    return parts, message_id, usage


def _parse_part(kind: str, payload: str, lineno: int, raw_line: str) -> StreamedMessagePart:
    match kind:
        case "text":
            return TextPart(text=_strip_quotes(payload))
        case "think":
            return ThinkPart(think=_strip_quotes(payload))
        case "image_url":
            url, image_id = _parse_url_payload(payload, kind)
            return ImageURLPart(image_url=ImageURLPart.ImageURL(url=url, id=image_id))
        case "audio_url":
            url, audio_id = _parse_url_payload(payload, kind)
            return AudioURLPart(audio_url=AudioURLPart.AudioURL(url=url, id=audio_id))
        case "video_url":
            url, video_id = _parse_url_payload(payload, kind)
            return VideoURLPart(video_url=VideoURLPart.VideoURL(url=url, id=video_id))
        case "tool_call":
            return _parse_tool_call(payload, lineno, raw_line)
        case "tool_call_part":
            return _parse_tool_call_part(payload)
        case _:
            raise ChatProviderError(
                f"Unknown echo DSL kind '{kind}' at line {lineno}: {raw_line!r}"
            )


_USAGE_FIELDS = frozenset(
    {
        "input_other",
        "output",
        "input_cache_read",
        "input_cache_creation",
        "reasoning_output",
    }
)
_USAGE_REQUIRED_FIELDS = ("input_other", "output")


def _coerce_int(key: str, value: Any) -> int:
    if isinstance(value, (bool, float)) or (
        isinstance(value, str) and not value.strip().lstrip("-").isdigit()
    ):
        raise ChatProviderError(f"Usage field '{key}' must be an integer, got {value!r}")
    try:
        return int(value)
    except (TypeError, ValueError):
        raise ChatProviderError(f"Usage field '{key}' must be an integer, got {value!r}") from None


def _parse_usage(payload: str) -> TokenUsage:
    mapping = _parse_mapping(payload, context="usage")
    unknown = sorted(set(mapping) - _USAGE_FIELDS)
    if unknown:
        raise ChatProviderError(f"Unknown usage field(s): {', '.join(unknown)}")
    for required in _USAGE_REQUIRED_FIELDS:
        if required not in mapping:
            raise ChatProviderError(f"Usage payload is missing required field '{required}'.")

    def _int_value(key: str) -> int:
        return _coerce_int(key, mapping.get(key, 0))

    def _optional_int_value(key: str) -> int | None:
        value = mapping.get(key)
        if value is None:
            return None
        return _coerce_int(key, value)

    return TokenUsage(
        input_other=_int_value("input_other"),
        output=_int_value("output"),
        input_cache_read=_int_value("input_cache_read"),
        input_cache_creation=_int_value("input_cache_creation"),
        reasoning_output=_optional_int_value("reasoning_output"),
    )


def _parse_url_payload(payload: str, kind: str) -> tuple[str, str | None]:
    value = _parse_value(payload)
    if isinstance(value, dict):
        mapping = cast(dict[str, Any], value)
        url = mapping.get("url")
        if not isinstance(url, str):
            raise ChatProviderError(f"{kind} requires a url field, got {mapping!r}")
        content_id = mapping.get("id")
        if content_id is not None and not isinstance(content_id, str):
            raise ChatProviderError(f"{kind} id must be a string when provided.")
        return url, content_id
    if not isinstance(value, str):
        raise ChatProviderError(f"{kind} expects url string or object, got {value!r}")
    return value, None


_TOOL_CALL_FIELDS = frozenset({"id", "name", "arguments", "extras", "function"})
_FUNCTION_FIELDS = frozenset({"name", "arguments", "extras"})


def _parse_tool_call(payload: str, lineno: int, raw_line: str) -> ToolCall:
    mapping = _parse_mapping(payload, context="tool_call")
    unknown = sorted(set(mapping) - _TOOL_CALL_FIELDS)
    if unknown:
        raise ChatProviderError(
            f"Unknown tool_call field(s): {', '.join(unknown)} at line {lineno}: {raw_line!r}"
        )
    raw_function = mapping.get("function")
    if raw_function is not None and not isinstance(raw_function, dict):
        raise ChatProviderError(
            f"tool_call.function must be an object at line {lineno}, "
            f"got {type(raw_function).__name__}"
        )
    function: dict[str, Any] | None = cast(dict[str, Any], raw_function) if raw_function else None
    if function:
        unknown_fn = sorted(set(function) - _FUNCTION_FIELDS)
        if unknown_fn:
            raise ChatProviderError(
                f"Unknown tool_call.function field(s): {', '.join(unknown_fn)} at line {lineno}: "
                f"{raw_line!r}"
            )

    tool_call_id = mapping.get("id")
    name = mapping.get("name") or (function.get("name") if function else None)
    arguments = mapping.get("arguments")
    extras = mapping.get("extras")

    if function:
        if arguments is None:
            arguments = function.get("arguments")
        if extras is None:
            extras = function.get("extras")

    if not isinstance(tool_call_id, str) or not isinstance(name, str):
        raise ChatProviderError(
            f"tool_call requires string id and name at line {lineno}: {raw_line!r}"
        )

    if arguments is not None and not isinstance(arguments, str):
        raise ChatProviderError(
            f"tool_call.arguments must be a string at line {lineno}, got {type(arguments).__name__}"
        )

    if extras is not None and not isinstance(extras, dict):
        raise ChatProviderError(
            f"tool_call.extras must be an object or null at line {lineno}, "
            f"got {type(extras).__name__}"
        )

    return ToolCall(
        id=tool_call_id,
        function=ToolCall.FunctionBody(name=name, arguments=arguments),
        extras=cast(dict[str, Any], extras) if isinstance(extras, dict) else None,
    )


def _parse_tool_call_part(payload: str) -> ToolCallPart:
    value = _parse_value(payload)
    if isinstance(value, dict):
        value = cast(dict[str, Any], value)
        arguments_part: Any | None = value.get("arguments_part")
    else:
        arguments_part = value
    if isinstance(arguments_part, (dict, list)):
        arguments_part = json.dumps(arguments_part, separators=(",", ":"))
    elif arguments_part is not None and not isinstance(arguments_part, str):
        # Non-string scalars (e.g. `0`, `true`) can be streamed argument chunks.
        arguments_part = json.dumps(arguments_part)
    return ToolCallPart(arguments_part=None if arguments_part in (None, "") else arguments_part)


def _parse_mapping(raw: str, *, context: str) -> dict[str, Any]:
    raw = raw.strip()
    try:
        loaded = json.loads(raw)
    except json.JSONDecodeError:
        loaded = None
    if isinstance(loaded, dict):
        return cast(dict[str, Any], loaded)
    if loaded is not None:
        raise ChatProviderError(f"{context} payload must be an object, got {loaded!r}")

    mapping: dict[str, Any] = {}
    for token in _split_shorthand(raw, context):
        if "=" not in token:
            raise ChatProviderError(f"Invalid token '{token}' in {context} payload.")
        key, value = token.split("=", 1)
        mapping[key.strip()] = _parse_value(value.strip())

    if not mapping:
        raise ChatProviderError(f"{context} payload cannot be empty.")
    return mapping


def _split_shorthand(raw: str, context: str) -> list[str]:
    """Split ``key=value`` tokens on commas/whitespace outside quotes and brackets.

    Values holding JSON or quoted strings may contain separators themselves
    (``arguments={"q": "hi"}``), so those are kept intact.
    """
    tokens: list[str] = []
    buf: list[str] = []
    quote: str | None = None
    depth = 0
    escaped = False
    for char in raw:
        if quote is not None:
            buf.append(char)
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == quote:
                quote = None
            continue
        if char in "\"'":
            quote = char
            buf.append(char)
        elif char in "{[":
            depth += 1
            buf.append(char)
        elif char in "}]":
            depth -= 1
            if depth < 0:
                raise ChatProviderError(f"Unbalanced '{char}' in {context} payload.")
            buf.append(char)
        elif depth == 0 and (char == "," or char.isspace()):
            if buf:
                tokens.append("".join(buf))
                buf = []
        else:
            buf.append(char)
    if quote is not None:
        raise ChatProviderError(f"Unterminated string in {context} payload.")
    if depth != 0:
        raise ChatProviderError(f"Unbalanced brackets in {context} payload.")
    if buf:
        tokens.append("".join(buf))
    return tokens


def _parse_value(raw: str) -> Any:
    raw = raw.strip()
    if not raw:
        return None
    lowered = raw.lower()
    if lowered in {"null", "none"}:
        return None
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return _strip_quotes(raw)


def _strip_quotes(value: str) -> str:
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
        if value[0] == '"':
            # Decode JSON escapes so `text: "say \\"hi\\""` and `\\n` behave as
            # in JSON; fall back to plain stripping when it is not valid JSON.
            try:
                decoded = json.loads(value)
            except json.JSONDecodeError:
                pass
            else:
                if isinstance(decoded, str):
                    return decoded
        return value[1:-1]
    return value


def _raise_simulated_error(payload: str, lineno: int, raw_line: str) -> None:
    """Raise a simulated provider error from an ``error:`` DSL directive.

    Formats::

        error: <status_code>                    → APIStatusError
        error: <status_code> <message>          → APIStatusError
        error: connection <message>             → APIConnectionError
        error: timeout <message>                → APITimeoutError
    """
    if not payload:
        raise ChatProviderError(f"Empty error payload at line {lineno}: {raw_line!r}")
    first, _, rest = payload.partition(" ")
    message = rest.strip() if rest else ""
    lower = first.lower()
    if lower == "connection":
        raise APIConnectionError(message or "Simulated connection error")
    if lower == "timeout":
        raise APITimeoutError(message or "Simulated timeout error")
    try:
        status_code = int(first)
    except ValueError:
        raise ChatProviderError(
            f"Invalid error spec at line {lineno}: expected status code or "
            f"'connection'/'timeout', got {first!r}"
        ) from None
    raise APIStatusError(status_code, message or f"Simulated {status_code} error")
