"""OCR fix regressions for replay and streaming blocks (pkg_026)."""

from __future__ import annotations

import asyncio
import importlib
from pathlib import Path
from typing import Any

import pytest
from kosong.message import Message
from kosong.tooling import ToolOk

import kimo_cli.ui.shell.replay as replay_module
from kimo_cli.soul.compaction import COMPACTION_OUTPUT_PREFIX
from kimo_cli.ui.shell.replay import _build_replay_turns_from_history
from kimo_cli.ui.shell.visualize import (
    _ContentBlock,
    _find_committed_boundary,
    _ToolCallBlock,
)
from kimo_cli.utils.aioqueue import QueueShutDown
from kimo_cli.wire.file import WireMessageRecord
from kimo_cli.wire.types import (
    StepBegin,
    TextPart,
    ToolCall,
    ToolCallPart,
    ToolResult,
    ToolReturnValue,
    TurnBegin,
)

# ``kimo_cli.ui.shell.visualize`` is shadowed by the re-exported function, so the
# subpackage module has to be imported by name.
blocks_module = importlib.import_module("kimo_cli.ui.shell.visualize._blocks")

# ---------------------------------------------------------------------------
# C0155 / C1105 — what counts as a replayable user turn
# ---------------------------------------------------------------------------


def _tool_result_turn(content: list[TextPart]) -> list[Any]:
    history = [
        Message(role="user", content=[TextPart(text="run it")]),
        Message(
            role="assistant",
            content=[TextPart(text="calling")],
            tool_calls=[
                ToolCall(
                    id="call_1",
                    function=ToolCall.FunctionBody(name="Shell", arguments='{"command": "ls"}'),
                )
            ],
        ),
        Message(role="tool", tool_call_id="call_1", content=content),
    ]
    turns = _build_replay_turns_from_history(history)
    return [event for event in turns[0].events if isinstance(event, ToolResult)]


def test_error_marker_later_in_output_is_not_a_failure() -> None:
    results = _tool_result_turn(
        [TextPart(text="normal output"), TextPart(text="<system>ERROR: quoted line")]
    )
    assert isinstance(results[0].return_value, ToolOk)


def test_error_text_without_colon_is_not_a_failure() -> None:
    results = _tool_result_turn([TextPart(text="<system>ERRORS in the log")])
    assert isinstance(results[0].return_value, ToolOk)


def test_leading_error_marker_is_a_tool_error() -> None:
    results = _tool_result_turn([TextPart(text="<system>ERROR: boom")])
    assert not isinstance(results[0].return_value, ToolOk)


def test_compaction_summary_is_not_a_user_turn() -> None:
    marker = f"<system>{COMPACTION_OUTPUT_PREFIX}</system>"
    history = [
        Message(role="user", content=[TextPart(text=marker), TextPart(text="digest")]),
        Message(role="assistant", content=[TextPart(text="summary answer")]),
        Message(role="user", content=[TextPart(text="next question")]),
        Message(role="assistant", content=[TextPart(text="next answer")]),
    ]
    turns = _build_replay_turns_from_history(history)
    assert [turn.user_message.extract_text(" ") for turn in turns] == ["next question"]


# ---------------------------------------------------------------------------
# C1103 — aborted wire scan
# ---------------------------------------------------------------------------


class _AbortingWireFile:
    """A wire file whose record stream aborts after *keep* records."""

    def __init__(self, path: Path, records: list[WireMessageRecord], keep: int) -> None:
        self.path = path
        self._records = records
        self._keep = keep

    async def iter_records(self):
        for index, record in enumerate(self._records):
            if index >= self._keep:
                raise RuntimeError("corrupt record")
            yield record


async def _records() -> list[WireMessageRecord]:
    return [
        WireMessageRecord.from_wire_message(
            TurnBegin(user_input=[TextPart(text="T1")]), timestamp=1.0
        ),
        WireMessageRecord.from_wire_message(StepBegin(n=1), timestamp=2.0),
        WireMessageRecord.from_wire_message(TextPart(text="a"), timestamp=3.0),
        WireMessageRecord.from_wire_message(StepBegin(n=2), timestamp=4.0),
        WireMessageRecord.from_wire_message(TextPart(text="b"), timestamp=5.0),
        WireMessageRecord.from_wire_message(
            TurnBegin(user_input=[TextPart(text="T2")]), timestamp=6.0
        ),
        WireMessageRecord.from_wire_message(StepBegin(n=1), timestamp=7.0),
        WireMessageRecord.from_wire_message(TextPart(text="c"), timestamp=8.0),
    ]


def _history() -> list[Message]:
    return [
        Message(role="user", content=[TextPart(text="T1")]),
        Message(role="assistant", content=[TextPart(text="answer 1")]),
        Message(role="user", content=[TextPart(text="T2")]),
        Message(role="assistant", content=[TextPart(text="answer 2")]),
        Message(role="user", content=[TextPart(text="T3")]),
        Message(role="assistant", content=[TextPart(text="answer 3")]),
    ]


async def _replay_step_counts(monkeypatch: pytest.MonkeyPatch, wire_file: Any) -> list[int]:
    step_counts: list[int] = []
    monkeypatch.setattr(replay_module.console, "print", lambda *_a, **_k: None)

    async def fake_visualize(wire_ui, *, initial_status, show_thinking_stream=False) -> None:
        steps = 0
        while True:
            try:
                msg = await wire_ui.receive()
            except QueueShutDown:
                break
            if isinstance(msg, StepBegin):
                steps += 1
        step_counts.append(steps)

    monkeypatch.setattr(replay_module, "visualize", fake_visualize)
    await replay_module.replay_recent_history(_history(), wire_file=wire_file)
    return step_counts


@pytest.mark.asyncio
async def test_aborted_scan_merges_recovered_prefix_with_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "wire.jsonl"
    path.write_text("", encoding="utf-8")
    records = await _records()
    wire_file = _AbortingWireFile(path, records, keep=6)

    # T1 keeps the richer wire view (2 steps); T2 came from the aborted tail and
    # T3 was never reached, so both come from history.
    assert await _replay_step_counts(monkeypatch, wire_file) == [2, 1, 1]


@pytest.mark.asyncio
async def test_aborted_scan_with_unrelated_prefix_falls_back_to_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "wire.jsonl"
    path.write_text("", encoding="utf-8")
    records = await _records()
    # A recovered turn whose user text matches nothing in history.
    records[0] = WireMessageRecord.from_wire_message(
        TurnBegin(user_input=[TextPart(text="some other text")]), timestamp=1.0
    )
    wire_file = _AbortingWireFile(path, records, keep=6)

    assert await _replay_step_counts(monkeypatch, wire_file) == [1, 1, 1]


# ---------------------------------------------------------------------------
# C2063 — replay loop tears the UI task down on failure
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_replay_cancels_visualize_when_sending_events_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _RaisingSide:
        def __init__(self) -> None:
            self.sent = 0

        def send(self, _event: Any) -> None:
            self.sent += 1
            # Fail on the second event so the visualize task has had a chance
            # to start before it is cancelled.
            if self.sent >= 2:
                raise RuntimeError("send failed")

    class _FakeWire:
        instances: list[_FakeWire] = []

        def __init__(self) -> None:
            self.soul_side = _RaisingSide()
            self.shutdown_called = False
            _FakeWire.instances.append(self)

        def ui_side(self, *, merge: bool = False) -> object:
            return object()

        def shutdown(self) -> None:
            self.shutdown_called = True

    ui_done = asyncio.Event()

    async def fake_visualize(*_args: Any, **_kwargs: Any) -> None:
        try:
            await asyncio.sleep(3600)
        finally:
            ui_done.set()

    monkeypatch.setattr(replay_module, "Wire", _FakeWire)
    monkeypatch.setattr(replay_module, "visualize", fake_visualize)
    monkeypatch.setattr(replay_module.console, "print", lambda *_a, **_k: None)

    with pytest.raises(RuntimeError, match="send failed"):
        await replay_module.replay_recent_history(_history())

    assert ui_done.is_set()
    assert _FakeWire.instances[0].shutdown_called


# ---------------------------------------------------------------------------
# C1128 / C2072 — CRLF and bare-CR streams
# ---------------------------------------------------------------------------


def test_crlf_blank_line_between_blocks_is_printed(monkeypatch: pytest.MonkeyPatch) -> None:
    printed: list[Any] = []
    monkeypatch.setattr(blocks_module.console, "print", lambda *a, **_k: printed.append(a))
    block = _ContentBlock(is_think=False)
    block.append("alpha\r\n\r\nbeta\r\n\r\n")
    # One print for the block, one for the blank-line separator between blocks.
    assert len(printed) == 2
    assert block.raw_text[block._committed_len :] == "beta\r\n\r\n"


def test_bare_cr_line_endings_do_not_raise() -> None:
    text = "alpha\rbeta\rgamma\n\n```python\nunclosed code\n"
    boundary = _find_committed_boundary(text)
    assert boundary == len("alpha\rbeta\rgamma\n")
    assert text[boundary:].startswith("\n```python")


# ---------------------------------------------------------------------------
# C1129 — streaming a long single block stays linear
# ---------------------------------------------------------------------------


def test_unclosed_fence_stream_does_not_reparse_each_line(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[int] = []
    original = blocks_module._find_committed_boundary

    def counted(text: str) -> int | None:
        calls.append(len(text))
        return original(text)

    monkeypatch.setattr(blocks_module, "_find_committed_boundary", counted)
    block = _ContentBlock(is_think=False)
    block.append("```python\n")
    for i in range(200):
        block.append(f"print({i})\n")
    assert calls == []
    assert block.has_pending()
    assert block.raw_text.endswith("print(199)\n")


# ---------------------------------------------------------------------------
# C2071 — subagent deltas go to the call named by tool_call_id
# ---------------------------------------------------------------------------


def _sub_call(call_id: str) -> ToolCall:
    return ToolCall(id=call_id, function=ToolCall.FunctionBody(name="Shell", arguments=""))


def test_tagged_delta_goes_to_owning_sub_call() -> None:
    block = _ToolCallBlock(
        ToolCall(id="outer", function=ToolCall.FunctionBody(name="Subagent", arguments="{}"))
    )
    first = _sub_call("A")
    second = _sub_call("B")
    block.append_sub_tool_call(first)
    block.append_sub_tool_call(second)

    block.append_sub_tool_call_part(ToolCallPart(tool_call_id="A", arguments_part='{"x":1}'))

    assert first.function.arguments == '{"x":1}'
    assert second.function.arguments == ""


def test_untagged_delta_continues_on_still_running_call() -> None:
    block = _ToolCallBlock(
        ToolCall(id="outer", function=ToolCall.FunctionBody(name="Subagent", arguments="{}"))
    )
    first = _sub_call("A")
    second = _sub_call("B")
    block.append_sub_tool_call(first)
    block.append_sub_tool_call(second)

    block.finish_sub_tool_call(
        ToolResult(
            tool_call_id="B",
            return_value=ToolReturnValue(is_error=False, output="ok", message="ok", display=[]),
        )
    )
    block.append_sub_tool_call_part(ToolCallPart(arguments_part="more"))

    assert first.function.arguments == "more"
