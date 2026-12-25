"""Regression tests for OCR pkg_004: IM bridge runner fixes.

Covers C1279 (only the final step's text is the reply), C2101 (a bound sender's
session must be looked up in the digest workspace too) and C2102 (the process
cwd chdir interval of turns is serialized).
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from kimo_cli.web.im import runner as im_runner


class _FakeKimo:
    def __init__(self, messages: list[Any], on_run: Any = None) -> None:
        self._messages = messages
        self._on_run = on_run

    @staticmethod
    async def create(session: object, **kwargs: object) -> _FakeKimo:  # noqa: ARG004
        return _FakeKimo._current

    async def run(self, user_input: object, cancel_event: object) -> Any:  # noqa: ARG002
        if self._on_run is not None:
            await self._on_run()
        for msg in self._messages:
            yield msg

    async def close(self) -> None:
        pass


def _install(fake: _FakeKimo) -> None:
    _FakeKimo._current = fake


def _fake_session(tmp_path: Path) -> Any:
    """Minimal session stand-in: ``_run`` claims a lease on ``dir`` and clears it."""
    return SimpleNamespace(
        id="s1",
        dir=tmp_path,
        wire_file=SimpleNamespace(lease=None),
    )


# --- C1279: only the final step's text is returned --------------------------


def test_only_final_step_text_is_returned(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from kosong.message import TextPart

    from kimo_cli.wire.types import StepBegin, StepInterrupted

    messages: list[Any] = [
        StepBegin(n=1),
        TextPart(text="Let me check the files. "),
        StepInterrupted(),
        StepBegin(n=2),
        TextPart(text="Final answer"),
    ]
    _install(_FakeKimo(messages))
    monkeypatch.setattr(im_runner, "KimoCLI", _FakeKimo)

    session = _fake_session(tmp_path)
    result = asyncio.run(im_runner.ImTurnRunner()._run(session, []))  # type: ignore[arg-type]

    assert result == "Final answer"


def test_single_step_reply_is_unchanged(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from kosong.message import TextPart

    from kimo_cli.wire.types import StepBegin

    _install(_FakeKimo([StepBegin(n=1), TextPart(text="Hello "), TextPart(text="there")]))
    monkeypatch.setattr(im_runner, "KimoCLI", _FakeKimo)

    session = _fake_session(tmp_path)
    result = asyncio.run(im_runner.ImTurnRunner()._run(session, []))  # type: ignore[arg-type]

    assert result == "Hello there"


# --- C2101: bound session found in the digest workspace ---------------------


@pytest.mark.asyncio
async def test_bound_session_is_found_in_digest_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(im_runner.share, "get_share_dir", lambda: tmp_path)
    base = tmp_path / "im_bridge" / "workspaces"
    legacy = base / "ch1_user_a.com"
    legacy.mkdir(parents=True)
    digest_dir = im_runner.workspace_path(1, "user@a.com")
    assert digest_dir != legacy

    monkeypatch.setattr(im_runner.db, "get_binding", lambda c, e: "sid-1")
    seen_dirs: list[Path] = []
    candidate = object()

    async def fake_find(work_dir: object, session_id: str) -> object:
        seen_dirs.append(Path(str(work_dir)))
        if Path(str(work_dir)) == digest_dir:
            return candidate
        return None

    monkeypatch.setattr(im_runner.KimoCLISession, "find", staticmethod(fake_find))

    session, created = await im_runner._load_or_create_session(1, "user@a.com", "name", "label")  # noqa: SLF001

    assert session is candidate
    assert created is False
    assert seen_dirs[0] == legacy, "legacy dir is still tried first"
    assert digest_dir in seen_dirs, "the digest workspace must also be looked up"


# --- C2102: turn chdir intervals are serialized process-wide ----------------


@pytest.mark.asyncio
async def test_concurrent_turns_from_different_senders_do_not_overlap(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    active = 0
    max_active = 0

    async def on_run() -> None:
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        await asyncio.sleep(0.05)
        active -= 1

    _install(_FakeKimo([], on_run=on_run))
    monkeypatch.setattr(im_runner, "KimoCLI", _FakeKimo)

    async def fake_load(
        channel_id: int, external_id: str, display: str, label: str
    ) -> tuple[Any, bool]:
        return _fake_session(tmp_path), False

    monkeypatch.setattr(im_runner, "_load_or_create_session", fake_load)

    runner = im_runner.ImTurnRunner()

    async def turn(external_id: str) -> str:
        return await runner.run_turn(
            channel_id=1,
            channel_label="t",
            external_id=external_id,
            display_name=external_id,
            user_input=[],
            timeout_seconds=5,
        )

    await asyncio.gather(turn("a"), turn("b"))

    assert max_active == 1, "two senders' turns ran with interleaved process cwd"
