"""Regression tests for the OCR fix package pkg_027 (kosong tooling blocks)."""

from __future__ import annotations

from pydantic import BaseModel, TypeAdapter

from kosong.tooling import (
    BriefDisplayBlock,
    DisplayBlock,
    ToolError,
    ToolOk,
    ToolReturnValue,
    UnknownDisplayBlock,
)

_ADAPTER = TypeAdapter(DisplayBlock)


# --------------------------------------------------------------------------- #
# C0036: payloads of type "unknown" still go through the fallback wrapping
# --------------------------------------------------------------------------- #


def test_unknown_type_payload_without_data_is_wrapped() -> None:
    block = _ADAPTER.validate_python({"type": "unknown", "reason": "unsupported"})
    assert isinstance(block, UnknownDisplayBlock)
    assert block.data == {"reason": "unsupported"}


def test_unknown_type_serialized_payload_is_not_nested() -> None:
    block = _ADAPTER.validate_python({"type": "unknown", "data": {"a": 1}})
    assert isinstance(block, UnknownDisplayBlock)
    assert block.data == {"a": 1}


# --------------------------------------------------------------------------- #
# C0635: non-dict UnknownDisplayBlock.data round-trips without an extra layer
# --------------------------------------------------------------------------- #


def test_unknown_block_round_trips_non_dict_data() -> None:
    original = UnknownDisplayBlock(type="custom", data=[1, 2])
    dumped = original.model_dump()
    assert dumped == {"type": "custom", "data": [1, 2]}

    restored = _ADAPTER.validate_python(dumped)
    assert isinstance(restored, UnknownDisplayBlock)
    assert restored.type == "custom"
    assert restored.data == [1, 2]
    assert restored.model_dump() == dumped


# --------------------------------------------------------------------------- #
# C0634: ToolOk / ToolError validate from their own serialized fields
# --------------------------------------------------------------------------- #


def test_tool_ok_model_validate_round_trip() -> None:
    original = ToolOk(output="ok", message="m", brief="b")
    restored = ToolOk.model_validate(original.model_dump())
    assert restored.is_error is False
    assert restored.output == "ok"
    assert restored.message == "m"
    assert restored.brief == "b"
    assert restored.display == [BriefDisplayBlock(text="b")]


def test_tool_error_model_validate_round_trip() -> None:
    original = ToolError(message="bad", brief="nope", output="oops")
    restored = ToolError.model_validate(original.model_dump())
    assert restored.is_error is True
    assert restored.message == "bad"
    assert restored.brief == "nope"
    assert restored.output == "oops"


def test_tool_ok_deserializes_as_base_model_field() -> None:
    class _Envelope(BaseModel):
        result: ToolReturnValue

    original = ToolOk(output="ok", brief="b", extras={"k": "v"})
    envelope = _Envelope.model_validate({"result": original.model_dump()})
    assert envelope.result.is_error is False
    assert envelope.result.output == "ok"
    assert envelope.result.extras == {"k": "v"}
    assert envelope.result.display == [BriefDisplayBlock(text="b")]
