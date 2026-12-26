import asyncio
import inspect
import json
from collections.abc import Iterable
from typing import TYPE_CHECKING, Any, Self

from kosong.message import ToolCall
from kosong.tooling import (
    CallableTool,
    CallableTool2,
    HandleResult,
    Tool,
    ToolResult,
    ToolReturnValue,
    Toolset,
)
from kosong.tooling.error import (
    ToolNotFoundError,
    ToolParseError,
    ToolRuntimeError,
)
from kosong.utils.typing import JsonType

if TYPE_CHECKING:

    def type_check(
        simple: "SimpleToolset",
    ):
        _: Toolset = simple


type ToolType = CallableTool | CallableTool2[Any]
"""The tool type that can be added to the `SimpleToolset`."""


def _known_tool_return_value_names() -> set[str]:
    """Names of `ToolReturnValue` and its subclasses, bare and fully qualified."""
    names: set[str] = set()
    pending: list[type] = [ToolReturnValue]
    while pending:
        cls = pending.pop()
        names.add(cls.__name__)
        names.add(f"{cls.__module__}.{cls.__name__}")
        pending.extend(cls.__subclasses__())
    return names


def _resolve_return_annotation(annotation: str, tool_call: Any) -> Any:
    """Evaluate a string return annotation in the tool's globals.

    Only the return annotation is evaluated — parameter annotations are left
    untouched so an unresolvable one cannot reject an otherwise valid tool —
    and nested quoted forward references are unwrapped.
    """
    namespace = getattr(tool_call, "__globals__", {})
    resolved: Any = annotation
    for _ in range(10):
        if not isinstance(resolved, str):
            return resolved
        try:
            resolved = eval(resolved, namespace)  # noqa: S307
        except Exception:
            return None
    return resolved if not isinstance(resolved, str) else None


_MAX_JSON_NESTING = 200


def _nesting_too_deep(text: str) -> bool:
    """Return True when JSON bracket/brace nesting exceeds _MAX_JSON_NESTING.

    Python 3.14 can parse inputs that previously raised RecursionError, so
    relying on json.loads alone no longer bounds nesting depth.
    """
    depth = 0
    in_string = False
    escaped = False
    for ch in text:
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
        elif ch == '"':
            in_string = True
        elif ch in "[{":
            depth += 1
            if depth > _MAX_JSON_NESTING:
                return True
        elif ch in "]}":
            depth = max(0, depth - 1)
    return False


class SimpleToolset:
    """A simple toolset that can handle tool calls concurrently."""

    _tool_dict: dict[str, ToolType]

    def __init__(self, tools: Iterable[ToolType] | None = None):
        """Initialize the simple toolset with an optional iterable of tools."""
        self._tool_dict = {}
        if tools:
            for tool in tools:
                self += tool

    def __iadd__(self, tool: ToolType) -> Self:
        """
        @public
        Add a tool to the toolset.
        """
        return_annotation = inspect.signature(tool.__call__).return_annotation

        # Check if the return annotation is ToolReturnValue
        # Supports both actual type and string annotation (when using
        # `from __future__ import annotations`)
        if isinstance(return_annotation, type) and issubclass(return_annotation, ToolReturnValue):
            pass
        elif isinstance(return_annotation, str):
            resolved = _resolve_return_annotation(return_annotation, tool.__call__)
            is_valid = isinstance(resolved, type) and issubclass(resolved, ToolReturnValue)
            if not is_valid:
                # Unresolvable (e.g. TYPE_CHECKING-only) annotations still match
                # by name: `ToolReturnValue` itself or a known subclass like
                # `ToolOk`.
                annotation_name = return_annotation.strip("'\"")
                is_valid = annotation_name in _known_tool_return_value_names()
            if not is_valid:
                raise TypeError(
                    f"Expected tool `{tool.name}` to return `ToolReturnValue`, "
                    f"but got `{return_annotation}`"
                )
        else:
            raise TypeError(
                f"Expected tool `{tool.name}` to return `ToolReturnValue`, "
                f"but got `{return_annotation}`"
            )

        self._tool_dict[tool.name] = tool
        return self

    def __add__(self, tool: ToolType) -> "SimpleToolset":
        """
        @public
        Return a new toolset with the given tool added.
        """
        new_toolset = SimpleToolset()
        new_toolset._tool_dict = self._tool_dict.copy()
        new_toolset += tool
        return new_toolset

    def add(self, tool: ToolType) -> None:
        """
        @public
        Add a tool to the toolset.
        """
        self += tool

    def remove(self, tool_name: str) -> None:
        """
        @public
        Remove a tool from the toolset.
        """
        if tool_name not in self._tool_dict:
            raise KeyError(f"Tool `{tool_name}` not found in the toolset.")
        del self._tool_dict[tool_name]

    @property
    def tools(self) -> list[Tool]:
        return [tool.base for tool in self._tool_dict.values()]

    def handle(self, tool_call: ToolCall) -> HandleResult:
        if tool_call.function.name not in self._tool_dict:
            return ToolResult(
                tool_call_id=tool_call.id,
                return_value=ToolNotFoundError(tool_call.function.name),
            )

        tool = self._tool_dict[tool_call.function.name]

        raw_arguments = tool_call.function.arguments or "{}"
        if _nesting_too_deep(raw_arguments):
            return ToolResult(
                tool_call_id=tool_call.id,
                return_value=ToolParseError("JSON arguments are nested too deeply"),
            )
        try:
            arguments: JsonType = json.loads(raw_arguments, strict=False)
        except (ValueError, RecursionError) as e:
            # json.JSONDecodeError is a ValueError; deeply nested arguments raise
            # RecursionError, which must not escape `handle()` either.
            return ToolResult(tool_call_id=tool_call.id, return_value=ToolParseError(str(e)))

        async def _call():
            try:
                ret = await tool.call(arguments)
                return ToolResult(tool_call_id=tool_call.id, return_value=ret)
            except Exception as e:
                message = str(e) or type(e).__name__
                return ToolResult(tool_call_id=tool_call.id, return_value=ToolRuntimeError(message))

        return asyncio.create_task(_call())
