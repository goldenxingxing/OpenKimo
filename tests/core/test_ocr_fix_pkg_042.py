"""Regression tests for OCR fix package pkg_042 (wire jsonrpc / wire types / root conftest)."""

from __future__ import annotations

import asyncio
from collections.abc import Callable

import pytest
from pydantic import ValidationError

from kimo_cli.wire.jsonrpc import (
    JSONRPCCancelMessage,
    JSONRPCInMessageAdapter,
    JSONRPCSuccessResponse,
)
from kimo_cli.wire.types import ApprovalRequest, HookRequest, QuestionItem, QuestionRequest


def test_inbound_frame_without_method_is_not_accepted_as_replay() -> None:
    # A bare id frame has neither result nor error: previously `method` defaulted
    # to "replay" and the frame validated as JSONRPCReplayMessage.
    with pytest.raises(ValidationError):
        JSONRPCInMessageAdapter.validate_python({"jsonrpc": "2.0", "id": "abc"})


def test_cancel_frame_with_result_is_discriminated_by_method() -> None:
    # Smart-union scoring used to pick the leftmost member, JSONRPCSuccessResponse.
    msg = JSONRPCInMessageAdapter.validate_python(
        {"jsonrpc": "2.0", "method": "cancel", "id": "abc", "result": {}}
    )
    assert isinstance(msg, JSONRPCCancelMessage)
    assert msg.id == "abc"


def test_plain_response_still_validates() -> None:
    msg = JSONRPCInMessageAdapter.validate_python({"jsonrpc": "2.0", "id": "abc", "result": {}})
    assert isinstance(msg, JSONRPCSuccessResponse)


def _make_requests() -> list[tuple[object, Callable[[], None], object]]:
    hook = HookRequest(id="h1", event="PreToolUse")
    approval = ApprovalRequest(
        id="a1", tool_call_id="tc1", sender="tool", action="shell", description="run"
    )
    question = QuestionRequest(
        id="q1",
        tool_call_id="tc1",
        questions=[QuestionItem(question="ok?", options=[])],
    )
    return [
        (hook, lambda: hook.resolve("allow", "ok"), ("allow", "ok")),
        (approval, lambda: approval.resolve("approve"), "approve"),
        (question, lambda: question.resolve({"ok?": "yes"}), {"ok?": "yes"}),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("index", [0, 1, 2])
async def test_cancelling_a_waiter_does_not_cancel_the_shared_future(index: int) -> None:
    request, resolve, expected = _make_requests()[index]
    waiter = asyncio.create_task(request.wait())  # type: ignore[attr-defined]
    await asyncio.sleep(0)
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter

    # The request was never answered, so it must not report resolved.
    assert request.resolved is False  # type: ignore[attr-defined]

    resolve()
    assert request.resolved is True  # type: ignore[attr-defined]
    assert await asyncio.wait_for(request.wait(), timeout=1) == expected  # type: ignore[attr-defined]


def test_task_output_tool_fixture_keeps_tool_call_context(task_output_tool) -> None:  # type: ignore[no-untyped-def]
    from kimo_cli.soul.toolset import get_current_tool_call_or_none

    current = get_current_tool_call_or_none()
    assert current is not None
    assert current.function.name == "TaskOutput"
