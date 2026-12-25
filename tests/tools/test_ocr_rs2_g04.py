"""Wiki retry hints must match whether release_retry actually kept the checkpoint open."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from kimo_cli.soul.agent import Runtime
from kimo_cli.tools.wiki import (
    Params,
    Wiki,
    WikiToolContext,
    reset_wiki_turn_context,
    set_wiki_turn_context,
)
from kimo_cli.wiki.intent import detect_durable_intent
from kimo_cli.wiki.manager import WikiManager
from kimo_cli.wiki.models import PageChange, WikiCandidate, WikiPage
from kimo_cli.wiki.triggers import WikiTurnCoordinator

_NOW = datetime(2026, 8, 3, tzinfo=UTC)


@pytest.fixture
def wiki_runtime(runtime: Runtime, tmp_path: Path):
    manager = WikiManager(tmp_path / "wiki", wal=False)
    workspace = Path(str(runtime.session.work_dir)).resolve()
    workspace_id = manager.registry.register(workspace)
    coordinator = WikiTurnCoordinator(
        provenance_session_id=uuid4(),
        workspace_id=workspace_id,
    )
    runtime.wiki = manager
    runtime.workspace_id = workspace_id
    runtime.wiki_coordinator = coordinator
    runtime.wiki_tool_context = WikiToolContext(
        provenance_session_id=coordinator.provenance_session_id,
        conversation_hashes=frozenset(),
        allowed_workspace_ids=frozenset({workspace_id}),
        candidate_high_value=True,
        stable=True,
        user_confirmed=True,
        reliable_source=True,
        explicit_remember_intent=True,
    )
    try:
        yield runtime
    finally:
        manager.close()


def _unsourced(body: str = "Signed tags only for every release.\n") -> WikiCandidate:
    page = WikiPage(
        logical_path="concepts/release-rule.md",
        title="Release rule",
        created=_NOW,
        updated=_NOW,
        tags=["release"],
        revision=1,
        body=body,
    )
    return WikiCandidate(
        summary="Record the signed-tag release rule",
        pages=[PageChange(page=page, expected_revision=None)],
        value="high",
    )


async def _checkpoint(runtime: Runtime, text: str = "Remember this release rule"):
    coordinator = runtime.wiki_coordinator
    await coordinator.begin_turn(text, text)
    intent = detect_durable_intent(text)
    assert intent is not None
    checkpoint = await coordinator.record_durable_intent(intent)
    assert checkpoint is not None
    token = set_wiki_turn_context(runtime, text, trusted_user_input=True)
    return checkpoint, token


@pytest.mark.asyncio
async def test_release_or_finish_reports_whether_release_succeeded(wiki_runtime) -> None:
    tool = Wiki(wiki_runtime)
    coordinator = wiki_runtime.wiki_coordinator

    assert await tool._release_or_finish(None) is False

    checkpoint, token = await _checkpoint(wiki_runtime)
    try:
        created = await tool(
            Params(
                operation="remember", checkpoint_id=checkpoint.checkpoint_id, candidate=_unsourced()
            )
        )
        assert not created.is_error

        checkpoint2, _ = await _checkpoint(wiki_runtime, "Remember this release rule v2")
        # Reserve a grant by attempting an update without expected_revision while
        # release_retry fails: the checkpoint must be discarded, not reported open.
        coordinator.release_retry = AsyncMock(return_value=False)
        refused = await tool(
            Params(
                operation="remember",
                checkpoint_id=checkpoint2.checkpoint_id,
                candidate=_unsourced("Tags only for every signed release.\n"),
            )
        )
        assert refused.is_error
        assert await coordinator.resolvable_checkpoint(checkpoint2.checkpoint_id) is None
    finally:
        reset_wiki_turn_context(token)


@pytest.mark.asyncio
async def test_revision_mismatch_only_says_still_open_when_released(wiki_runtime) -> None:
    tool = Wiki(wiki_runtime)
    coordinator = wiki_runtime.wiki_coordinator
    checkpoint, token = await _checkpoint(wiki_runtime)
    try:
        created = await tool(
            Params(
                operation="remember", checkpoint_id=checkpoint.checkpoint_id, candidate=_unsourced()
            )
        )
        assert not created.is_error
    finally:
        reset_wiki_turn_context(token)

    checkpoint, token = await _checkpoint(wiki_runtime, "Remember this release rule update")
    try:
        # Successful release keeps checkpoint pending and promises a retry.
        refused = await tool(
            Params(
                operation="remember",
                checkpoint_id=checkpoint.checkpoint_id,
                candidate=_unsourced("Annotated tags only.\n"),
            )
        )
        assert refused.is_error
        assert "still open" in refused.message
        assert await coordinator.resolvable_checkpoint(checkpoint.checkpoint_id) is not None

        # Failed release spends the grant -> checkpoint discarded; hint must say closed.
        monkeypatch_release = AsyncMock(return_value=False)
        orig_release = coordinator.release_retry
        coordinator.release_retry = monkeypatch_release
        try:
            closed = await tool(
                Params(
                    operation="remember",
                    checkpoint_id=checkpoint.checkpoint_id,
                    candidate=_unsourced("Annotated tags only.\n"),
                )
            )
        finally:
            coordinator.release_retry = orig_release
        assert closed.is_error
        assert "still open" not in closed.message
        assert "checkpoint is now closed" in closed.message
        assert await coordinator.resolvable_checkpoint(checkpoint.checkpoint_id) is None
    finally:
        reset_wiki_turn_context(token)


@pytest.mark.asyncio
async def test_retryable_discard_only_says_send_again_when_released(wiki_runtime) -> None:
    tool = Wiki(wiki_runtime)
    coordinator = wiki_runtime.wiki_coordinator

    checkpoint, token = await _checkpoint(wiki_runtime)
    try:
        retryable = await tool(
            Params(
                operation="remember",
                checkpoint_id=checkpoint.checkpoint_id,
                candidate=_unsourced("The rule lives in /Users/someone/decision.md.\n"),
            )
        )
        assert retryable.is_error
        assert "send it again" in retryable.message
        assert await coordinator.resolvable_checkpoint(checkpoint.checkpoint_id) is not None

        orig_release = coordinator.release_retry
        coordinator.release_retry = AsyncMock(return_value=False)
        try:
            closed = await tool(
                Params(
                    operation="remember",
                    checkpoint_id=checkpoint.checkpoint_id,
                    candidate=_unsourced("The rule lives in /Users/someone/decision.md.\n"),
                )
            )
        finally:
            coordinator.release_retry = orig_release
        assert closed.is_error
        assert "send it again" not in closed.message
        assert "checkpoint is now closed" in closed.message
        assert await coordinator.resolvable_checkpoint(checkpoint.checkpoint_id) is None
    finally:
        reset_wiki_turn_context(token)
