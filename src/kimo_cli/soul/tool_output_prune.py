"""Clear old tool outputs from the request, in batches, without touching the history.

Tool outputs are most of a long session's context, and they never shrank: only a
full compaction, an LLM call that loses detail, got rid of them. Following opencode,
outputs older than the most recent `protect_tokens` of tool output are replaced by a
short placeholder once there are at least `minimum_tokens` of them.

The replacement happens in batches and a cleared output stays cleared, so the request
prefix is identical from one step to the next between batches and the provider's
prefix cache keeps hitting. Clearing whatever falls out of a sliding window at every
step would change the prefix every step. The context file keeps the full outputs;
this is a view of the history for the request, and only compaction rewrites history.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from kosong.message import Message, TextPart

from kimo_cli.soul.compaction import estimate_message_bytes

# A tool_call_id is not unique across a session: providers reuse ids in later
# steps (history_repair.repair_tool_pairing matches a reused id by occurrence),
# so a cleared output is keyed by (tool_call_id, occurrence index) rather than
# by the id alone. Keying by id alone made a later call with the same id render
# as "old output cleared" and let an old placeholder's tool name change when the
# id was reused under another tool — breaking the prefix cache this module keeps.
_ClearedKey = tuple[str, int]


def _tokens(message: Message) -> int:
    return estimate_message_bytes([message]) // 4


@dataclass(frozen=True)
class _ClearedOutput:
    tool_call_id: str
    # Frozen when the output is cleared: regenerating it later (with a newer
    # tool name, say) would change the request prefix between steps.
    placeholder: str


def _tool_keys(history: Sequence[Message]) -> list[_ClearedKey | None]:
    """Per-message key: (tool_call_id, n-th occurrence of that id) for tool messages."""
    seen: dict[str, int] = {}
    keys: list[_ClearedKey | None] = []
    for message in history:
        if message.role != "tool" or not message.tool_call_id:
            keys.append(None)
            continue
        occurrence = seen.get(message.tool_call_id, 0)
        seen[message.tool_call_id] = occurrence + 1
        keys.append((message.tool_call_id, occurrence))
    return keys


def _placeholder_text(tool_name: str, size: int) -> str:
    return (
        f"[Old {tool_name} output cleared to save context ({size} bytes). "
        "Run the tool again if you need it.]"
    )


class ToolOutputPruner:
    def __init__(self, *, protect_tokens: int = 40_000, minimum_tokens: int = 20_000) -> None:
        self.protect_tokens = protect_tokens
        self.minimum_tokens = minimum_tokens
        self._cleared: dict[_ClearedKey, _ClearedOutput] = {}

    @property
    def cleared(self) -> frozenset[str]:
        """Tool call ids whose output is cleared from requests."""
        return frozenset(entry.tool_call_id for entry in self._cleared.values())

    def update(self, history: Sequence[Message]) -> bool:
        """Clear the next batch if it is due. Returns whether anything was cleared."""
        keys = _tool_keys(history)
        protected = 0
        due: list[tuple[_ClearedKey, Message]] = []
        due_tokens = 0
        for message, key in zip(reversed(history), reversed(keys), strict=True):
            if key is None:
                continue
            tokens = _tokens(message)
            if protected < self.protect_tokens:
                protected += tokens
                continue
            if key not in self._cleared:
                due.append((key, message))
                due_tokens += tokens
        if not (due and due_tokens >= self.minimum_tokens):
            return False
        tool_names = {
            tool_call.id: tool_call.function.name
            for message in history
            for tool_call in message.tool_calls or ()
        }
        for key, message in due:
            tool_name = tool_names.get(message.tool_call_id, "tool")
            self._cleared[key] = _ClearedOutput(
                tool_call_id=message.tool_call_id,
                placeholder=_placeholder_text(tool_name, estimate_message_bytes([message])),
            )
        return True

    def view(self, history: Sequence[Message]) -> list[Message]:
        """`history` with the cleared outputs replaced by a placeholder."""
        if not self._cleared:
            return list(history)
        keys = _tool_keys(history)
        result: list[Message] = []
        for message, key in zip(history, keys, strict=True):
            entry = self._cleared.get(key) if key is not None else None
            if entry is None:
                result.append(message)
            else:
                result.append(_placeholder(message, entry.placeholder))
        return result


def _placeholder(message: Message, text: str) -> Message:
    return message.model_copy(update={"content": [TextPart(text=text)]})
