"""Regression tests for OCR fix package pkg_037 (IM bridge manager)."""

from __future__ import annotations

import threading
from types import SimpleNamespace

import pytest

from kimo_cli.web.im import manager as manager_module


def _row(channel_id: int, *, enabled: bool) -> SimpleNamespace:
    return SimpleNamespace(
        id=channel_id,
        type="feishu",
        app_id="app",
        app_secret="secret",
        name="Feishu",
        config={},
        enabled=enabled,
    )


# ---------------------------------------------------------------------------
# C1268: a restart drops the previous incarnation's crash status
# ---------------------------------------------------------------------------


async def test_restart_clears_stale_error_after_the_channel_was_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = manager_module.ImBridgeManager()
    manager._last[7] = {"running": False, "last_error": "old crash"}
    monkeypatch.setattr(manager_module.db, "get_channel", lambda _id: _row(7, enabled=False))

    await manager.restart_channel(7)

    assert manager.status(7) == {"running": False, "last_error": None}


async def test_restart_clears_stale_error_for_a_restarted_channel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = manager_module.ImBridgeManager()
    manager._last[7] = {"running": False, "last_error": "old crash"}
    monkeypatch.setattr(manager_module.db, "get_channel", lambda _id: _row(7, enabled=True))
    monkeypatch.setattr(manager, "_build_adapter", lambda _channel: None)

    await manager.restart_channel(7)

    assert manager.status(7) == {"running": False, "last_error": None}
    assert 7 not in manager._last


# ---------------------------------------------------------------------------
# C1266 / C1267: channel queries run off the event loop
# ---------------------------------------------------------------------------


async def test_channel_queries_run_in_a_worker_thread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = manager_module.ImBridgeManager()
    loop_thread = threading.current_thread()
    seen: list[threading.Thread] = []

    def list_channels() -> list:
        seen.append(threading.current_thread())
        return [_row(1, enabled=False)]

    def get_channel(channel_id: int):
        seen.append(threading.current_thread())
        return _row(channel_id, enabled=False)

    monkeypatch.setattr(manager_module.db, "list_channels", list_channels)
    monkeypatch.setattr(manager_module.db, "get_channel", get_channel)

    await manager.start()
    await manager.restart_channel(1)

    assert len(seen) == 2
    assert all(thread is not loop_thread for thread in seen)


async def test_whitelist_and_pending_callbacks_run_in_a_worker_thread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = manager_module.ImBridgeManager()
    loop_thread = threading.current_thread()
    seen: list[threading.Thread] = []

    def is_whitelisted(channel_id: int, external_id: str) -> bool:
        seen.append(threading.current_thread())
        return True

    def record_pending(channel_id: int, external_id: str, display_name: str) -> None:
        seen.append(threading.current_thread())

    monkeypatch.setattr(manager_module.db, "is_whitelisted", is_whitelisted)
    monkeypatch.setattr(manager_module.db, "record_pending", record_pending)

    context = manager._make_context(_row(3, enabled=True), {"running": True})
    assert await context.is_whitelisted("ou_user") is True
    await context.record_pending("ou_user", "Alice")

    assert len(seen) == 2
    assert all(thread is not loop_thread for thread in seen)
