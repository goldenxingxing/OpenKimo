"""Regression tests for fix package pkg_010 (ReadFile, Wiki tool, DingTalk adapter)."""

from __future__ import annotations

import asyncio
import importlib
import os
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from kimo_cli.tools.file.read import MAX_BYTES, MAX_LINES, Params
from kimo_cli.tools.wiki import (
    Wiki,
    WikiToolContext,
    _current_wiki_turn_context,
    _has_explicit_remember_intent,
    _is_remember_revocation,
    extend_wiki_turn_context,
)
from kimo_cli.wiki.models import PageChange, SourceRef, WikiCandidate, WikiPage

_NOW = "2026-01-01T00:00:00Z"


# ------------------------------------------------------------------ ReadFile


async def test_read_exact_max_lines_reports_eof_not_cap(read_file_tool, temp_work_dir):
    """C0139: EOF takes precedence when the last read line is the file's last."""
    path = temp_work_dir / "exact_max.txt"
    await path.write_text("\n".join(f"line {i}" for i in range(1, MAX_LINES + 1)))
    result = await read_file_tool(Params(path=str(path)))
    assert not result.is_error
    assert "End of file reached." in result.message
    assert f"Max {MAX_LINES} lines reached." not in result.message


async def test_read_tail_byte_trim_preserves_requested_start(read_file_tool, temp_work_dir):
    """C1021: when n_lines stops short of EOF, byte trimming keeps a prefix."""
    path = temp_work_dir / "long_lines.txt"
    line = "a" * 2000
    await path.write_text("\n".join([line] * 200))
    # Files are ASCII, so 2000 bytes/line; 55 lines exceed MAX_BYTES.
    assert MAX_BYTES < 55 * 2000
    result = await read_file_tool(Params(path=str(path), line_offset=-60, n_lines=55))
    assert not result.is_error
    numbers = [int(row.split("\t", 1)[0]) for row in result.output.splitlines() if "\t" in row]
    assert numbers, result.message
    # Tail window is lines 141..200; the requested start is 141 and the kept
    # lines must be a contiguous prefix of the window (not the newest lines).
    assert numbers[0] == 141
    assert numbers == list(range(141, 141 + len(numbers)))
    assert len(numbers) < 55
    assert f"Max {MAX_BYTES} bytes reached." in result.message


async def test_read_refuses_sensitive_file_reached_through_symlink(
    read_file_tool, temp_work_dir, tmp_path: Path
):
    """C2045: sensitive-file check must follow symlinks to the real target."""
    secret = tmp_path / ".env"
    secret.write_text("TOKEN=1\n")
    link = Path(str(temp_work_dir)) / "notes.txt"
    os.symlink(secret, link)

    result = await read_file_tool(Params(path=str(link)))
    assert result.is_error
    assert result.brief == "Sensitive file"


# ------------------------------------------------------------------ Wiki intent


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("保存这个文件", False),
        ("记录这个问题", False),
        ("add the wiki link to README.md", False),
        ("save the output, then check the wiki", False),
        ("remember this release rule", True),
        ("Don't save the password, but remember this release rule", True),
        ("别保存密码，但记住这个发布规则", True),
        ("don't remember this", False),
    ],
)
def test_explicit_remember_intent_is_narrow(text: str, expected: bool):
    """C0148: no bare Chinese targets, tight English patterns, local negation."""
    assert _has_explicit_remember_intent(text) is expected


def test_steer_revocation_clears_intent_and_confirmation():
    """C0148: a later 'actually don't remember' retracts the turn's consent."""
    assert _is_remember_revocation("actually, don't remember that")
    assert not _is_remember_revocation("don't save the password")

    context = WikiToolContext(
        provenance_session_id=uuid4(),
        conversation_hashes=frozenset(),
        allowed_workspace_ids=frozenset(),
        candidate_high_value=False,
        stable=False,
        user_confirmed=True,
        reliable_source=False,
        explicit_remember_intent=True,
        user_confirmed_by_intent=True,
    )
    token = _current_wiki_turn_context.set(context)
    try:
        extend_wiki_turn_context("actually, don't remember that")
        active = _current_wiki_turn_context.get()
        assert active is not None
        assert not active.explicit_remember_intent
        assert not active.user_confirmed
    finally:
        _current_wiki_turn_context.reset(token)


# ------------------------------------------------------------------ Wiki fill sources


def _source(marker: str) -> SourceRef:
    import hashlib

    digest = hashlib.sha256(marker.encode()).hexdigest()
    return SourceRef(kind="conversation", session_id=uuid4(), content_hash=f"sha256:{digest}")


def _candidate(candidate_sources: list[SourceRef], page_sources: list[SourceRef]) -> WikiCandidate:
    return WikiCandidate(
        summary="A durable finding",
        value="high",
        sources=candidate_sources,
        pages=[
            PageChange(
                page=WikiPage(
                    logical_path="concepts/finding.md",
                    title="Finding",
                    created=_NOW,
                    updated=_NOW,
                    tags=["wiki"],
                    sources=page_sources,
                    revision=1,
                    body="A durable sourced conclusion.\n",
                ),
                expected_revision=None,
            )
        ],
    )


async def test_fill_sources_keeps_pages_within_candidate_sources():
    """C1068: filled page sources must stay a subset of candidate.sources."""
    s1, s2 = _source("one"), _source("two")

    class _Coordinator:
        async def checkpoint_sources(self, checkpoint_id: str):
            return [s1, s2]

    runtime = SimpleNamespace(wiki_coordinator=_Coordinator(), workspace_id=None)
    tool = Wiki(runtime)
    checkpoint = SimpleNamespace(checkpoint_id="cp")
    filled = await tool._fill_sources_from_checkpoint(
        checkpoint,
        _candidate([s1], []),  # type: ignore[arg-type]
    )
    candidate_keys = {s.model_dump_json() for s in filled.sources}
    for change in filled.pages:
        assert {s.model_dump_json() for s in change.page.sources} <= candidate_keys


# ------------------------------------------------------------------ Wiki shielded commit


async def test_commit_is_awaited_when_the_waiter_is_cancelled():
    """C1069: cancellation waits for the commit thread's real outcome."""
    finished = threading.Event()

    class _Manager:
        def prepare(self, candidate, context):
            return SimpleNamespace(pages=[1], summary="s")

        def commit(self, prepared):
            time.sleep(0.15)
            finished.set()
            return SimpleNamespace(pages=["p"], global_revision=1, search_index_current=True)

    runtime = SimpleNamespace(
        approval=SimpleNamespace(is_yolo=lambda: True),
        wiki_coordinator=None,
        workspace_id=None,
        wiki_tool_context=None,
    )
    tool = Wiki(runtime)
    params = SimpleNamespace(
        operation="remember", candidate=object(), source=None, checkpoint_id=None
    )
    task = asyncio.create_task(
        tool._prepare_and_commit(
            _Manager(),
            params,
            context=object(),
            resolvable=None,
            grant=None,  # type: ignore[arg-type]
        )
    )
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    # The cancellation handler waited for the worker thread instead of marking
    # the write failed while it was still running.
    assert finished.is_set()


# ------------------------------------------------------------------ DingTalk adapter


def _dingtalk():
    return importlib.import_module("kimo_cli.web.im.dingtalk_adapter")


def test_dingtalk_group_session_key_includes_conversation():
    """C1260: group chats key sessions by conversation + sender, 1:1 by sender."""
    mod = _dingtalk()
    adapter = mod.DingTalkAdapter("id", "secret", Path("/tmp/pkg010-media"))
    group = SimpleNamespace(conversation_type="2", conversation_id="cid-1")
    direct = SimpleNamespace(conversation_type="1", conversation_id="cid-1")
    assert adapter._session_key(group, "user-a") == "cid-1:user-a"
    assert adapter._session_key(group, "user-b") == "cid-1:user-b"
    assert adapter._session_key(direct, "user-a") == "user-a"


def test_dingtalk_media_dir_is_created(tmp_path: Path):
    """C1259: the media directory is created up front for downloaded images."""
    mod = _dingtalk()
    target = tmp_path / "nested" / "media"
    mod.DingTalkAdapter("id", "secret", target)
    assert target.is_dir()


def test_dingtalk_done_callback_logs_handler_failure():
    """C2098: failures of the detached handle() coroutine are not dropped."""
    mod = _dingtalk()
    adapter = mod.DingTalkAdapter("id", "secret", Path("/tmp/pkg010-media"))

    async def _boom():
        raise RuntimeError("handler failed")

    async def _run():
        loop = asyncio.get_running_loop()
        future = asyncio.run_coroutine_threadsafe(_boom(), loop)
        with pytest.raises(RuntimeError):
            await asyncio.wrap_future(future)
        # Does not raise even though the future carries an exception.
        adapter._log_handle_failure(future)

    asyncio.run(_run())
