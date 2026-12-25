"""OCR fix pkg_012: sender allowlist + stale cached session recovery."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

from feishu_bridge.bot import FeishuOpenKimoBridge


def _bridge(**overrides: Any) -> FeishuOpenKimoBridge:
    bridge = FeishuOpenKimoBridge.__new__(FeishuOpenKimoBridge)
    bridge.cfg = {
        "show_thinking": False,
        "group_chat_enabled": False,
        "allowed_open_ids": ["ou_ok"],
    }
    bridge.parser = SimpleNamespace(parse=AsyncMock(return_value="原始问题"))
    bridge.sessions = SimpleNamespace(get=lambda open_id: "sid-1")
    bridge.ok = SimpleNamespace(prompt=AsyncMock(return_value="回答"))
    bridge.api = SimpleNamespace(reply_text=AsyncMock())
    bridge._seen = {}
    bridge._busy = set()
    bridge.loop = None
    bridge._create_and_map = AsyncMock(return_value="sid-new")
    for key, value in overrides.items():
        setattr(bridge, key, value)
    return bridge


def _message_event(open_id: str, chat_type: str = "p2p") -> SimpleNamespace:
    return SimpleNamespace(
        event=SimpleNamespace(
            message=SimpleNamespace(
                message_id="om_1",
                chat_type=chat_type,
                message_type="text",
                content="hi",
            ),
            sender=SimpleNamespace(sender_id=SimpleNamespace(open_id=open_id)),
        )
    )


def test_unauthorized_sender_is_rejected_before_parsing() -> None:
    bridge = _bridge()

    bridge.on_message(_message_event("ou_intruder"))  # type: ignore[arg-type]

    bridge.parser.parse.assert_not_called()
    bridge.ok.prompt.assert_not_called()


def test_sender_without_whitelist_configured_is_rejected() -> None:
    # fail-closed: the bridge creates yolo sessions, so an unconfigured
    # allowlist must not admit everyone.
    bridge = _bridge()
    bridge.cfg = {"show_thinking": False, "group_chat_enabled": False}

    bridge.on_message(_message_event("ou_ok"))  # type: ignore[arg-type]

    bridge.parser.parse.assert_not_called()


async def test_stale_cached_session_is_dropped_and_retried_once() -> None:
    dropped: list[str] = []
    bridge = _bridge(sessions=SimpleNamespace(get=lambda open_id: "sid-dead", drop=dropped.append))
    gone = RuntimeError("会话流在 TurnEnd 前关闭（WS CLOSED, close_code=4004）")
    bridge.ok = SimpleNamespace(prompt=AsyncMock(side_effect=[gone, "重试后的回答"]))
    message = SimpleNamespace(message_type="text", content="原始问题")

    await bridge._handle_inner("ou_ok", "om_1", message)

    assert dropped == ["ou_ok"]
    assert bridge.ok.prompt.await_count == 2
    assert bridge.ok.prompt.await_args_list[1].args == ("sid-new", "原始问题")
    bridge.api.reply_text.assert_awaited_once_with("om_1", "重试后的回答")
