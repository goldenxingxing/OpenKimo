"""Regression tests for OCR fix package pkg_037 (soul slash commands)."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
from kosong.message import Message

from kimo_cli.soul import StatusSnapshot
from kimo_cli.soul import slash as soul_slash
from kimo_cli.wire.types import StatusUpdate, TextPart


def _capture_sent(monkeypatch: pytest.MonkeyPatch) -> list:
    captured: list = []
    monkeypatch.setattr(soul_slash, "wire_send", captured.append)
    return captured


def _snapshot() -> StatusSnapshot:
    return StatusSnapshot(context_usage=0.25, context_tokens=250, max_context_tokens=1000)


# ---------------------------------------------------------------------------
# C0121: /init restores plan-mode bindings even when the temp soul fails
# ---------------------------------------------------------------------------


async def test_init_rebinds_plan_mode_tools_when_temp_soul_construction_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import kimo_cli.soul.kimosoul as kimosoul

    soul = Mock(spec=kimosoul.KimoSoul)
    soul.agent = Mock()

    class _Boom:
        def __init__(self, *args: object, **kwargs: object) -> None:
            raise RuntimeError("constructor failed")

    monkeypatch.setattr(kimosoul, "KimoSoul", _Boom)

    with pytest.raises(RuntimeError, match="constructor failed"):
        await soul_slash.init(soul, "")

    # The constructor had already rebound the shared toolset before failing.
    soul.rebind_plan_mode_tools.assert_called_once_with()


# ---------------------------------------------------------------------------
# C0956: /compact looks at real history, not checkpoint count
# ---------------------------------------------------------------------------


async def test_compact_runs_when_history_exists_without_any_checkpoint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from kimo_cli.soul.kimosoul import KimoSoul

    captured = _capture_sent(monkeypatch)
    soul = Mock(spec=KimoSoul)
    soul.context.history = [Message(role="user", content=[TextPart(text="hi")])]
    soul.context.n_checkpoints = 0
    soul.compact_context = AsyncMock()
    soul.status = _snapshot()

    await soul_slash.compact(soul, "")

    soul.compact_context.assert_awaited_once_with(manual=True, custom_instruction="")
    assert any(isinstance(m, TextPart) and "has been compacted" in m.text for m in captured)


async def test_compact_still_reports_an_empty_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from kimo_cli.soul.kimosoul import KimoSoul

    captured = _capture_sent(monkeypatch)
    soul = Mock(spec=KimoSoul)
    soul.context.history = []
    soul.compact_context = AsyncMock()

    await soul_slash.compact(soul, "")

    soul.compact_context.assert_not_awaited()
    assert len(captured) == 1
    assert isinstance(captured[0], TextPart)
    assert captured[0].text == "The context is empty."


# ---------------------------------------------------------------------------
# C0959: /import refreshes the client's context usage snapshot
# ---------------------------------------------------------------------------


async def test_import_sends_a_status_update_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kimo_cli.soul.kimosoul import KimoSoul
    from kimo_cli.utils import export

    captured = _capture_sent(monkeypatch)
    monkeypatch.setattr(
        export,
        "perform_import",
        AsyncMock(return_value=("file: ctx.md", 18)),
    )
    soul = Mock(spec=KimoSoul)
    soul.runtime.session.work_dir = tmp_path
    soul.runtime.session.id = "soul-session-id"
    soul.runtime.llm = None
    soul.context.append_message = AsyncMock()
    soul.status = _snapshot()

    source = tmp_path / "ctx.md"
    source.write_text("important context", encoding="utf-8")
    await soul_slash.import_context(soul, str(source))

    texts = [m.text for m in captured if isinstance(m, TextPart)]
    assert any("Imported context" in t for t in texts)
    updates = [m for m in captured if isinstance(m, StatusUpdate)]
    assert len(updates) == 1
    assert updates[0].context_tokens == 250
    assert updates[0].max_context_tokens == 1000
    assert updates[0].context_usage == pytest.approx(0.25)
