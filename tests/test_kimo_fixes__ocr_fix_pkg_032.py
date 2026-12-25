"""Regression tests for OCR fix package pkg_032 (Python side).

Covers C1149/C2078 (aioqueue shutdown), C1159/C1161 (editor command split and
read-back), C1263/C2099 (feishu adapter in-flight handlers and session keys),
C1325/C2124 (wiki value gate grounding and body secrets), C1357/C2134
(tests_ai/scripts/run.py report handling).
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import importlib.util
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import pytest

ROOT = Path(__file__).resolve().parents[1]

import kimo_cli.utils.aioqueue as aioqueue_mod  # noqa: E402
from kimo_cli.utils import editor  # noqa: E402
from kimo_cli.web.im.adapter import AdapterContext  # noqa: E402
from kimo_cli.web.im.feishu_adapter import FeishuAdapter  # noqa: E402
from kimo_cli.wiki.models import PageChange, SourceRef, WikiCandidate, WikiPage  # noqa: E402
from kimo_cli.wiki.triggers import WikiAdmissionGrant  # noqa: E402
from kimo_cli.wiki.value_gate import WikiContext, evaluate_candidate  # noqa: E402


# --------------------------------------------------------------------------- #
# C1149 / C2078 — pre-3.13 aioqueue shutdown
# --------------------------------------------------------------------------- #
def _pre313_queue():
    src_path = Path(aioqueue_mod.__file__).resolve()
    source = src_path.read_text(encoding="utf-8")
    ns: dict[str, object] = {"__name__": "kimo_cli.utils._aioqueue_pre313_pkg032"}
    orig = sys.version_info
    sys.version_info = (3, 12, 0, "final", 0)  # type: ignore[assignment]
    try:
        exec(compile(source, str(src_path), "exec"), ns)
    finally:
        sys.version_info = orig  # type: ignore[assignment]
    return ns["Queue"], ns["QueueShutDown"]


def test_c1149_immediate_shutdown_releases_join() -> None:
    Q, ShutDown = _pre313_queue()

    async def _run() -> None:
        q = Q()
        q.put_nowait("a")
        q.put_nowait("b")
        q.shutdown(immediate=True)
        # Dropped items must not leave the unfinished-task counter (or join()
        # hangs forever after a hard stop).
        await asyncio.wait_for(q.join(), timeout=1)
        with pytest.raises(ShutDown):
            await q.get()

    asyncio.run(_run())


def test_c1149_graceful_shutdown_keeps_items_and_join() -> None:
    Q, ShutDown = _pre313_queue()

    async def _run() -> None:
        q = Q()
        q.put_nowait("a")
        q.shutdown()
        assert await q.get() == "a"
        q.task_done()
        await asyncio.wait_for(q.join(), timeout=1)
        with pytest.raises(ShutDown):
            await q.get()

    asyncio.run(_run())


def test_c2078_shutdown_wakes_every_waiter() -> None:
    Q, ShutDown = _pre313_queue()

    async def _run() -> None:
        q = Q()

        async def _get():
            try:
                return await q.get()
            except ShutDown:
                return "shutdown"

        tasks = [asyncio.create_task(_get()) for _ in range(5)]
        await asyncio.sleep(0)
        q.shutdown()
        assert await asyncio.wait_for(asyncio.gather(*tasks), timeout=1) == ["shutdown"] * 5
        assert q.qsize() == 0
        with pytest.raises(ShutDown):
            q.get_nowait()

    asyncio.run(_run())


# --------------------------------------------------------------------------- #
# C1159 / C1161 — editor
# --------------------------------------------------------------------------- #
def test_c1159_windows_paths_keep_backslashes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(editor.os, "name", "nt")
    cmd = editor._split_command('"C:\\Program Files\\npp\\notepad++.exe" -multiInst')
    assert cmd == ["C:\\Program Files\\npp\\notepad++.exe", "-multiInst"]


def test_c1159_posix_split_unchanged() -> None:
    assert editor._split_command("code --wait") == ["code", "--wait"]


def test_c1161_undecodable_editor_output_returns_none(tmp_path: Path) -> None:
    script = tmp_path / "corrupt.sh"
    script.write_text(
        '#!/bin/sh\nprintf \'\\377\\376\' > "$1"\ntouch -t 203001010000 "$1"\n',
        encoding="utf-8",
    )
    script.chmod(0o755)

    assert editor.edit_text_in_editor("hello", str(script)) is None


# --------------------------------------------------------------------------- #
# C1263 / C2099 — feishu adapter
# --------------------------------------------------------------------------- #
class _FakeAPI:
    def __init__(self) -> None:
        self.replies: list[tuple[str, str]] = []

    async def reply_text(self, message_id: str, text: str) -> None:
        self.replies.append((message_id, text))


class _FakeParser:
    async def parse(self, message_id: str, message_type: str, content: str) -> list[dict]:
        return [{"type": "text", "text": "hello"}]


def _message(chat_type: str = "p2p", chat_id: str = "oc_1"):
    return SimpleNamespace(
        chat_type=chat_type,
        chat_id=chat_id,
        message_type="text",
        content="{}",
    )


def _context(recorded: dict) -> AdapterContext:
    async def _whitelisted(_open_id: str) -> bool:
        return True

    async def _run_turn(external_id: str, display_name: str, _parts) -> str:
        recorded["turn"] = (external_id, display_name)
        return "ok"

    async def _drop(external_id: str) -> None:
        recorded["drop"] = external_id

    return AdapterContext(
        channel_id=1,
        channel_name="t",
        config={},
        is_whitelisted=_whitelisted,
        run_turn=_run_turn,
        drop_session=_drop,
    )


def _adapter(ctx: AdapterContext) -> tuple[FeishuAdapter, _FakeAPI]:
    adapter = FeishuAdapter("id", "sec", Path("/tmp/im-test-media"))
    api = _FakeAPI()
    adapter._ctx = ctx
    adapter._api = api
    adapter._parser = _FakeParser()
    return adapter, api


def test_c2099_group_chat_uses_chat_scoped_session() -> None:
    recorded: dict = {}
    ctx = _context(recorded)
    adapter, _api = _adapter(ctx)

    asyncio.run(adapter._handle(ctx, "ou_1", "m1", _message("group", "oc_9")))

    assert recorded["turn"] == ("chat:oc_9", "chat:oc_9")
    assert FeishuAdapter._session_key("ou_1", _message("p2p", "oc_9")) == "ou_1"


def test_c1263_stop_cancels_inflight_and_awaits_teardown() -> None:
    adapter = FeishuAdapter("id", "sec", Path("/tmp/im-test-media"))
    future: concurrent.futures.Future[None] = concurrent.futures.Future()
    adapter._pending.add(future)

    async def _run() -> None:
        adapter._stopped = asyncio.Event()
        task = asyncio.create_task(adapter.stop())
        await asyncio.sleep(0)
        assert not task.done(), "stop() returned before teardown finished"
        adapter._stopped.set()
        await asyncio.wait_for(task, timeout=1)

    asyncio.run(_run())

    assert future.cancelled()


def test_c1263_inactive_context_does_not_reply() -> None:
    recorded: dict = {}
    ctx = _context(recorded)
    adapter, api = _adapter(ctx)
    adapter._ctx = None  # channel disabled: teardown already detached the ctx

    asyncio.run(adapter._handle(ctx, "ou_1", "m1", _message()))

    assert api.replies == []
    assert "turn" not in recorded


# --------------------------------------------------------------------------- #
# C1325 / C2124 — wiki value gate
# --------------------------------------------------------------------------- #
_SESSION_ID = UUID("123e4567-e89b-12d3-a456-426614174000")
_HASH_A = "sha256:" + "a" * 64
_HASH_B = "sha256:" + "b" * 64
_NOW = datetime(2026, 7, 24, 12, tzinfo=UTC)


def _conversation_source(content_hash: str = _HASH_A) -> SourceRef:
    return SourceRef(kind="conversation", session_id=_SESSION_ID, content_hash=content_hash)


def _candidate(
    source: SourceRef, *, body: str = "Durable notes survive restarts.\n"
) -> WikiCandidate:
    page = WikiPage(
        logical_path="concepts/durable.md",
        title="Durable notes",
        created=_NOW,
        updated=_NOW,
        tags=["wiki"],
        sources=[source],
        revision=1,
        body=body,
    )
    return WikiCandidate(
        summary="Record durable notes",
        pages=[PageChange(page=page, expected_revision=None)],
        sources=[source],
        value="high",
    )


def _grant(*allowed: SourceRef) -> WikiAdmissionGrant:
    from kimo_cli.wiki.triggers import _source_key

    return WikiAdmissionGrant(
        checkpoint_id="cp-1",
        root_turn_id="turn-1",
        session_provenance_id=_SESSION_ID,
        workspace_id=None,
        allowed_source_keys=frozenset(_source_key(source) for source in allowed),
        candidate_hash="sha256:" + "c" * 64,
        high_value=True,
        stable=True,
        grounded=True,
        reliable_source=True,
    )


def test_c1325_grant_grounding_is_not_user_confirmation() -> None:
    source = _conversation_source()
    context = WikiContext.from_grant(_grant(source), "ingest")

    assert context.user_confirmed is False
    assert evaluate_candidate(_candidate(source), context, ()).accepted is True


def test_c1325_grant_rejects_conversation_source_outside_verified_set() -> None:
    verified = _conversation_source(_HASH_A)
    smuggled = _conversation_source(_HASH_B)
    context = WikiContext.from_grant(_grant(verified), "ingest")

    decision = evaluate_candidate(_candidate(smuggled), context, ())

    assert decision.accepted is False
    assert decision.reason == "ungrounded"


def test_c2124_secret_in_page_body_is_rejected_without_echo() -> None:
    source = _conversation_source()
    context = WikiContext(
        session_id=_SESSION_ID,
        cross_turn_utility=True,
        stable=True,
        user_confirmed=True,
    )
    # A short bare `password:` assignment passes the schema's anchored/length
    # patterns but is credential material all the same.
    secret = "hunter2"
    candidate = _candidate(source, body=f"password: {secret}\n")

    decision = evaluate_candidate(candidate, context, ())

    assert decision.accepted is False
    assert decision.reason == "sensitive"
    assert decision.retryable is True
    assert decision.detail and "body" in decision.detail
    assert secret not in decision.detail


# --------------------------------------------------------------------------- #
# C1357 / C2134 — tests_ai/scripts/run.py
# --------------------------------------------------------------------------- #
def _load_run_module():
    path = ROOT / "tests_ai" / "scripts" / "run.py"
    spec = importlib.util.spec_from_file_location("tests_ai_run_pkg032", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_c1357_missing_or_empty_cases_is_an_error() -> None:
    run = _load_run_module()

    with pytest.raises(SystemExit):
        run.emit_results([{"file": "/x/test_a.md", "name": "a"}], use_color=False)
    with pytest.raises(SystemExit):
        run.emit_results([{"file": "/x/test_a.md", "name": "a", "cases": []}], use_color=False)


def test_c2134_stale_report_is_deleted_before_the_agent_runs(tmp_path: Path) -> None:
    run = _load_run_module()
    tests_dir = tmp_path / "tests_ai"
    tests_dir.mkdir()
    (tests_dir / "report.json").write_text(
        '[{"file": "t.md", "name": "n", "cases": [{"name": "c", "pass": true}]}]',
        encoding="utf-8",
    )

    def _fake_agent(_script_dir: Path, target: Path) -> None:
        assert not (target / "report.json").exists(), "stale report survived"

    run.run_agent = _fake_agent  # type: ignore[assignment]

    with pytest.raises(SystemExit) as excinfo:
        run.main([str(tests_dir)])
    assert "report.json not found" in str(excinfo.value)
