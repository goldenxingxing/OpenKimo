"""Regression tests for F14 kosong fixes (R21, R24, R27, R28, R29, R35)."""

import ast
import errno
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import google.genai.types as genai_types
import pytest

from kosong.chat_provider import APIConnectionError
from kosong.chat_provider.echo.dsl import parse_echo_script
from kosong.chat_provider.openai_common import close_response_stream
from kosong.contrib.chat_provider.common import extract_reasoning
from kosong.contrib.chat_provider.google_genai import GoogleGenAIStreamedMessage
from kosong.message import ThinkPart, ToolCallPart
from kosong.utils.jsonschema import ensure_property_types


def _load_bash_tool() -> tuple[type[Any], type[Any]]:
    """Load BashTool from kosong/__main__.py without executing top-level main()."""
    import kosong

    source_path = Path(kosong.__file__).parent / "__main__.py"
    tree = ast.parse(source_path.read_text())
    body = [
        node
        for node in tree.body
        if isinstance(node, (ast.Import, ast.ImportFrom))
        or (isinstance(node, ast.ClassDef) and node.name in {"BashToolParams", "BashTool"})
    ]
    module = ast.Module(body=body, type_ignores=[])
    ast.fix_missing_locations(module)
    namespace: dict[str, Any] = {}
    exec(compile(module, str(source_path), "exec"), namespace)
    return namespace["BashTool"], namespace["BashToolParams"]


async def test_bash_tool_does_not_read_parent_stdin() -> None:
    bash_cls, params_cls = _load_bash_tool()
    tool = bash_cls()
    start = time.monotonic()
    result = await tool(params_cls(command="cat"))
    assert time.monotonic() - start < 5
    assert result.is_error is False
    assert result.output == ""


async def test_bash_tool_times_out_and_kills_child() -> None:
    bash_cls, params_cls = _load_bash_tool()
    tool = bash_cls()
    tool.timeout = 0.2
    start = time.monotonic()
    result = await tool(params_cls(command="sleep 30"))
    assert time.monotonic() - start < 5
    assert result.is_error is True
    assert "timed out" in result.message


def test_echo_tool_call_part_accepts_non_string_scalars() -> None:
    parts, _, _ = parse_echo_script(
        "tool_call_part: 0\ntool_call_part: true\ntool_call_part: 1.5\n"
    )
    assert all(isinstance(p, ToolCallPart) for p in parts)
    assert [p.arguments_part for p in parts] == ["0", "true", "1.5"]  # type: ignore[attr-defined]


class _BrokenCloseStream:
    def __init__(self) -> None:
        self.sync_called = False

    def close(self) -> Any:
        self.sync_called = True
        raise RuntimeError("broken close")


class _BrokenAsyncCloseStream:
    async def close(self) -> None:
        raise OSError(errno.EPIPE, "broken pipe")


async def test_close_response_stream_swallows_close_errors() -> None:
    sync_stream = _BrokenCloseStream()
    await close_response_stream(sync_stream)
    assert sync_stream.sync_called
    await close_response_stream(_BrokenAsyncCloseStream())
    await close_response_stream(object())
    # Plain iterators have no close and remain fine.


async def test_close_response_stream_does_not_mask_primary_error() -> None:
    primary = APIConnectionError("connection lost")
    with pytest.raises(APIConnectionError) as exc_info:
        try:
            raise primary
        finally:
            await close_response_stream(_BrokenAsyncCloseStream())
    assert exc_info.value is primary


@pytest.mark.parametrize(
    ("obj", "expected"),
    [
        (SimpleNamespace(reasoning_content={"text": "hi"}, reasoning="fallback"), "fallback"),
        (SimpleNamespace(reasoning_content=["part"], reasoning=""), None),
        (SimpleNamespace(reasoning_content=["part"], reasoning=123), None),
    ],
)
def test_extract_reasoning_ignores_non_string_values(
    obj: SimpleNamespace, expected: str | None
) -> None:
    assert extract_reasoning(obj) == expected


def test_think_part_accepts_extracted_reasoning() -> None:
    value = extract_reasoning(SimpleNamespace(reasoning_content={"type": "text"}, reasoning="ok"))
    assert ThinkPart(think=value).think == "ok"


@pytest.mark.parametrize(
    ("prompt_count", "cached_count", "expected_other"),
    [(100, 30, 70), (30, 50, 0), (None, 10, 0), (None, None, 0)],
)
def test_google_genai_usage_excludes_cached_tokens(
    prompt_count: int | None, cached_count: int | None, expected_other: int
) -> None:
    stream = GoogleGenAIStreamedMessage.__new__(GoogleGenAIStreamedMessage)
    stream._usage = genai_types.GenerateContentResponseUsageMetadata(
        prompt_token_count=prompt_count,
        cached_content_token_count=cached_count,
        candidates_token_count=7,
    )
    usage = stream.usage
    assert usage is not None
    assert usage.input_other == expected_other
    assert usage.input_cache_read == (cached_count or 0)
    assert usage.total == usage.input + 7


def test_ensure_property_types_recurses_into_extra_keywords() -> None:
    schema: dict[str, Any] = {
        "type": "object",
        "patternProperties": {"^x": {"enum": ["a", "b"]}},
        "prefixItems": [{"enum": [1, 2]}],
        "contains": {"minimum": 1},
        "propertyNames": {"minLength": 1},
    }
    result = ensure_property_types(schema)
    assert result["patternProperties"]["^x"] == {"enum": ["a", "b"], "type": "string"}
    assert result["prefixItems"][0] == {"enum": [1, 2], "type": "integer"}
    assert result["contains"] == {"minimum": 1, "type": "number"}
    assert result["propertyNames"] == {"minLength": 1, "type": "string"}
