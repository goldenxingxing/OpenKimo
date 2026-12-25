"""OCR fix pkg_012: a reused tool_call_id must not be cleared retroactively."""

from __future__ import annotations

from kosong.message import Message, TextPart, ToolCall

from kimo_cli.soul.tool_output_prune import ToolOutputPruner

OUT = "o" * 400


def _round(call_id: str, name: str = "Shell", output: str | None = None) -> list[Message]:
    return [
        Message(
            role="assistant",
            content=[TextPart(text="step")],
            tool_calls=[
                ToolCall(id=call_id, function=ToolCall.FunctionBody(name=name, arguments="{}"))
            ],
        ),
        Message(
            role="tool",
            tool_call_id=call_id,
            content=[TextPart(text=output if output is not None else f"{call_id}:{OUT}")],
        ),
    ]


def _history(n: int) -> list[Message]:
    history = [Message(role="user", content=[TextPart(text="go")])]
    for i in range(n):
        history.extend(_round(f"c{i}"))
    return history


def _pruner() -> ToolOutputPruner:
    return ToolOutputPruner(protect_tokens=250, minimum_tokens=50)


def test_a_newer_result_reusing_a_cleared_id_is_not_replaced() -> None:
    pruner = _pruner()
    history = _history(10)
    assert pruner.update(history)

    # A later call reuses the cleared id c0 (providers do this) and returns a
    # fresh result the model must actually see.
    history.extend(_round("c0", output="fresh output"))
    view = pruner.view(history)

    tool_messages = [m for m in view if m.role == "tool"]
    assert "cleared to save context" in tool_messages[0].extract_text()
    assert tool_messages[-1].tool_call_id == "c0"
    assert tool_messages[-1].extract_text() == "fresh output"


def test_frozen_placeholder_keeps_the_tool_name_it_was_cleared_with() -> None:
    pruner = _pruner()
    history = _history(10)
    assert pruner.update(history)
    first_view = pruner.view(history)

    # The same id comes back under a different tool name: the old placeholder's
    # text must not change (that would change the request prefix).
    history.extend(_round("c0", name="Read", output="fresh output"))
    second_view = pruner.view(history)

    assert first_view[2].extract_text() == second_view[2].extract_text()
    assert "Old Shell output cleared" in second_view[2].extract_text()
