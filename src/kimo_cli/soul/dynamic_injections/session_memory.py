from __future__ import annotations

import json
from collections.abc import Sequence
from typing import TYPE_CHECKING

from kosong.message import Message

from kimo_cli.memory.entry import MemoryEntry
from kimo_cli.soul.dynamic_injection import DynamicInjection, DynamicInjectionProvider

if TYPE_CHECKING:
    from kimo_cli.soul.kimosoul import KimoSoul

_INJECTION_TYPE = "session_memory"


class SessionMemoryInjectionProvider(DynamicInjectionProvider):
    """Surfaces ``SessionState.session_memory`` to the LLM as a system-reminder.

    Re-injects only when the set of entries (or their content) has changed
    since the previous injection. This avoids spamming the conversation when
    the agent never touched the Memory tool, while still keeping the model
    in sync with newly-added notes.
    """

    def __init__(self) -> None:
        self._last_signature: str | None = None
        # The rendered reminder last handed to history, so a context clear or
        # rewind (which drops it without notifying providers) re-injects.
        self._last_rendered: str | None = None

    async def on_context_compacted(self) -> None:
        self._last_signature = None
        self._last_rendered = None

    async def get_injections(
        self,
        history: Sequence[Message],
        soul: KimoSoul,
    ) -> list[DynamicInjection]:
        _ = history  # kept: the signature still carries the unused-parameter marker
        entries: list[MemoryEntry] = list(soul.runtime.session.state.session_memory)
        signature = _signature(entries)

        # First pass with no entries -> nothing to inject, but lock in the
        # signature so the agent isn't reminded "memory is empty" each step.
        if not entries:
            self._last_signature = signature
            self._last_rendered = None
            return []

        if signature == self._last_signature and (
            not history or _history_contains(history, self._last_rendered)
        ):
            return []
        content = _render(entries)
        self._last_signature = signature
        self._last_rendered = content
        return [DynamicInjection(type=_INJECTION_TYPE, content=content)]


def _history_contains(history: Sequence[Message], marker: str | None) -> bool:
    """Whether the previously injected reminder is still literally in context."""
    if not marker:
        return True
    for message in history:
        for part in message.content:
            text = getattr(part, "text", None)
            if isinstance(text, str) and marker in text:
                return True
    return False


def _signature(entries: Sequence[MemoryEntry]) -> str:
    return json.dumps(
        [entry.model_dump(mode="json") for entry in entries],
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def _render(entries: Sequence[MemoryEntry]) -> str:
    lines = [
        "Session memory (in-conversation notes you've recorded via the Memory tool):",
        "",
    ]
    for e in entries:
        lines.append(e.render())
    lines.extend(
        [
            "",
            "Treat these as authoritative facts/preferences for the current session.",
            "Update or remove them with the Memory tool when they change.",
        ]
    )
    return "\n".join(lines)
