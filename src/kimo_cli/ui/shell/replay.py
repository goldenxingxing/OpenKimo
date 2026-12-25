from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass
from typing import cast

from kosong.message import ContentPart, Message
from kosong.tooling import ToolError, ToolOk

from kimo_cli.notifications.llm import is_notification_message
from kimo_cli.soul.compaction import COMPACTION_OUTPUT_PREFIX
from kimo_cli.soul.message import is_system_reminder_message
from kimo_cli.ui.shell.console import console
from kimo_cli.ui.shell.echo import render_user_echo
from kimo_cli.ui.shell.visualize import visualize
from kimo_cli.utils.aioqueue import QueueShutDown
from kimo_cli.utils.logging import logger
from kimo_cli.utils.message import message_stringify
from kimo_cli.utils.slashcmd import parse_slash_command_call
from kimo_cli.wire import Wire
from kimo_cli.wire.file import WireFile
from kimo_cli.wire.types import (
    Event,
    StatusUpdate,
    SteerInput,
    StepBegin,
    TextPart,
    ToolResult,
    TurnBegin,
    is_event,
)

MAX_REPLAY_TURNS = 5

#: First text of a context-compaction summary message (a ``role="user"``
#: message written by the compactor, not typed by a person). Built from
#: ``compaction.COMPACTION_OUTPUT_PREFIX`` so the two cannot drift.
_COMPACTION_SUMMARY_MARKER = f"<system>{COMPACTION_OUTPUT_PREFIX}</system>"


@dataclass(slots=True)
class _ReplayTurn:
    user_message: Message
    events: list[Event]
    n_steps: int = 0


async def replay_recent_history(
    history: Sequence[Message],
    *,
    wire_file: WireFile | None = None,
    show_thinking_stream: bool = False,
) -> None:
    """
    Replay the most recent user-initiated turns from the provided message history or wire file.
    """
    if not history:
        # if the context history is empty,either this is a new session
        # or the context has been cleared
        return

    start_idx = _find_replay_start(history)
    history_turns = (
        [] if start_idx is None else _build_replay_turns_from_history(history[start_idx:])
    )
    turns, complete = await _scan_wire_turns(wire_file)
    turns = _select_replay_turns(turns, complete=complete, history_turns=history_turns)
    if not turns:
        return

    for turn in turns:
        wire = Wire()
        console.print(render_user_echo(turn.user_message))
        ui_task = asyncio.create_task(
            visualize(
                wire.ui_side(merge=False),
                initial_status=StatusUpdate(),
                show_thinking_stream=show_thinking_stream,
            )
        )
        completed = False
        try:
            for event in turn.events:
                wire.soul_side.send(event)
                await asyncio.sleep(0)  # yield to UI loop
            completed = True
        finally:
            # Always tear both down. Without this, cancellation or an unexpected
            # send error left the visualize task alive and the wire open, so
            # its Rich Live session and keyboard listener outlived the replay.
            wire.shutdown()
            if not completed:
                ui_task.cancel()
            results = await asyncio.gather(ui_task, return_exceptions=True)
            if completed:
                for result in results:
                    if isinstance(result, BaseException) and not isinstance(
                        result, (asyncio.CancelledError, QueueShutDown)
                    ):
                        raise result


async def _build_replay_turns_from_wire(wire_file: WireFile | None) -> list[_ReplayTurn]:
    turns, _complete = await _scan_wire_turns(wire_file)
    return turns


def _select_replay_turns(
    wire_turns: list[_ReplayTurn],
    *,
    complete: bool,
    history_turns: list[_ReplayTurn],
) -> list[_ReplayTurn]:
    """Pick the turns to replay from a wire scan and the history view.

    A complete scan is used when its user turns agree with history. An aborted
    scan may have cut the last turn mid-stream, so that turn is dropped and the
    recovered prefix is merged with the history view; a recovered prefix that
    cannot be aligned with history falls back to history altogether.
    """
    if complete:
        if not wire_turns or (history_turns and not _same_user_turns(wire_turns, history_turns)):
            return history_turns
        return wire_turns

    if not wire_turns:
        return history_turns
    recovered = wire_turns[:-1]
    if not history_turns:
        logger.warning("Replay: wire scan aborted; dropped the truncated final turn")
        return recovered
    if not _is_user_turn_prefix(recovered, history_turns):
        logger.warning("Replay: wire scan aborted; falling back to history")
        return history_turns
    logger.warning("Replay: wire scan aborted; replaying the last turn from history")
    return recovered + history_turns[len(recovered) :]


def _is_user_turn_prefix(lhs: Sequence[_ReplayTurn], rhs: Sequence[_ReplayTurn]) -> bool:
    if len(lhs) > len(rhs):
        return False
    return [message_stringify(turn.user_message) for turn in lhs] == [
        message_stringify(turn.user_message) for turn in rhs[: len(lhs)]
    ]


async def _scan_wire_turns(wire_file: WireFile | None) -> tuple[list[_ReplayTurn], bool]:
    """Return the parsed turns plus whether the wire file was scanned to the end."""
    if wire_file is None or not wire_file.path.exists():
        return [], False

    size = wire_file.path.stat().st_size
    if size > 20 * 1024 * 1024:
        logger.info(
            "Wire file too large for replay, skipping: {file} ({size} bytes)",
            file=wire_file.path,
            size=size,
        )
        return [], False

    turns: deque[_ReplayTurn] = deque(maxlen=MAX_REPLAY_TURNS)
    complete = False
    try:
        async for record in wire_file.iter_records():
            wire_msg = record.to_wire_message()

            if isinstance(wire_msg, TurnBegin):
                if _is_clear_command_input(wire_msg.user_input):
                    turns.clear()
                    continue
                turns.append(
                    _ReplayTurn(
                        user_message=_message_from_user_input(wire_msg.user_input),
                        events=[],
                    )
                )
                continue

            if isinstance(wire_msg, SteerInput):
                turns.append(
                    _ReplayTurn(
                        user_message=_message_from_user_input(wire_msg.user_input),
                        events=[],
                    )
                )
                continue

            if not is_event(wire_msg) or not turns:
                continue

            current_turn = turns[-1]
            if isinstance(wire_msg, StepBegin):
                current_turn.n_steps = wire_msg.n
            current_turn.events.append(wire_msg)
        complete = True
    except Exception:
        # Keep what was already parsed. Returning [] made the caller fall back
        # to history_turns, so a single malformed record near the end of a long
        # wire file silently replaced the whole replay with the shorter view —
        # with nothing on screen to say a turn had failed to parse.
        logger.exception("Failed to build replay turns from wire file {file}:", file=wire_file.path)
    return list(turns), complete


def _message_from_user_input(user_input: str | list[ContentPart]) -> Message:
    content = cast(
        list[ContentPart],
        list(user_input) if isinstance(user_input, list) else [TextPart(text=user_input)],
    )
    return Message(role="user", content=content)


def _same_user_turns(lhs: Sequence[_ReplayTurn], rhs: Sequence[_ReplayTurn]) -> bool:
    return [message_stringify(turn.user_message) for turn in lhs] == [
        message_stringify(turn.user_message) for turn in rhs
    ]


def _is_clear_command_input(user_input: str | list[ContentPart]) -> bool:
    if isinstance(user_input, list):
        text = Message(role="user", content=user_input).extract_text(" ").strip()
    else:
        text = str(user_input).strip()
    call = parse_slash_command_call(text)
    if call is None:
        return False
    return call.name in {"clear", "reset"}


def _is_user_message(message: Message) -> bool:
    # FIXME: should consider non-text tool call results which are sent as user messages
    if message.role != "user":
        return False
    if message.extract_text().startswith("<system>CHECKPOINT"):
        return False
    if _is_compaction_summary(message):
        return False
    if is_notification_message(message):
        return False
    return not is_system_reminder_message(message)


def _is_compaction_summary(message: Message) -> bool:
    """Whether *message* is a context-compaction summary, not human input."""
    first = message.content[0] if message.content else None
    return isinstance(first, TextPart) and first.text == _COMPACTION_SUMMARY_MARKER


def _find_replay_start(history: Sequence[Message]) -> int | None:
    indices = [idx for idx, message in enumerate(history) if _is_user_message(message)]
    if not indices:
        return None
    # only replay last MAX_REPLAY_TURNS messages
    return indices[max(0, len(indices) - MAX_REPLAY_TURNS)]


def _build_replay_turns_from_history(history: Sequence[Message]) -> list[_ReplayTurn]:
    turns: list[_ReplayTurn] = []
    current_turn: _ReplayTurn | None = None
    for message in history:
        if _is_user_message(message):
            # start a new turn
            if current_turn is not None:
                turns.append(current_turn)
            current_turn = _ReplayTurn(user_message=message, events=[])
        elif message.role == "assistant":
            if current_turn is None:
                continue
            current_turn.n_steps += 1
            current_turn.events.append(StepBegin(n=current_turn.n_steps))
            current_turn.events.extend(message.content)
            current_turn.events.extend(message.tool_calls or [])
        elif message.role == "tool":
            if current_turn is None:
                continue
            if message.tool_call_id is None:
                continue
            # Only the leading text part can be the error marker: a failed
            # result is ``[<system>ERROR: ...</system>, ...output]`` while the
            # output of a successful call is appended after the system prompt,
            # so scanning every part misreads output that starts with that text.
            first_text = next(
                (part for part in message.content if isinstance(part, TextPart)), None
            )
            if first_text is not None and first_text.text.startswith("<system>ERROR:"):
                result = ToolError(message=message_stringify(message), output="", brief="")
            else:
                result = ToolOk(output=message.content)
            current_turn.events.append(
                ToolResult(tool_call_id=message.tool_call_id, return_value=result)
            )
    if current_turn is not None:
        turns.append(current_turn)
    return turns
