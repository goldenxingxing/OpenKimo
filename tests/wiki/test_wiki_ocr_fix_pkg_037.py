"""Regression tests for OCR fix package pkg_037 (wiki manager)."""

from __future__ import annotations

import os
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

import pytest

from kimo_cli.wiki.models import CurrentSource, PageChange, SourceRef, WikiCandidate, WikiPage
from kimo_cli.wiki.value_gate import DiscardedCandidate, WikiContext

_SESSION_ID = UUID("223e4567-e89b-12d3-a456-426614174000")
_NOW = datetime(2026, 7, 24, 12, tzinfo=UTC)


@pytest.fixture
def manager(tmp_path: Path):
    from kimo_cli.wiki.manager import WikiManager

    instance = WikiManager(tmp_path / "wiki", wal=False)
    yield instance
    instance.close()


def _context() -> WikiContext:
    return WikiContext(
        session_id=_SESSION_ID,
        cross_turn_utility=True,
        stable=True,
        user_confirmed=True,
    )


def _workspace_source(workspace_id: UUID, path: str, marker: str) -> SourceRef:
    from kimo_cli.wiki.schema import content_hash

    return SourceRef(
        kind="workspace-file",
        workspace_id=workspace_id,
        path=path,
        content_hash=content_hash(marker.encode("utf-8")),
    )


def _candidate(
    sources: list[SourceRef],
    *,
    path: str = "concepts/cache-mode.md",
    expected_revision: int | None = None,
    marker: str = "a",
) -> WikiCandidate:
    page = WikiPage(
        logical_path=path,
        title="Cache mode",
        created=_NOW,
        updated=_NOW,
        tags=["sqlite", "wiki"],
        sources=sources,
        revision=(expected_revision or 0) + 1,
        body="WAL is appropriate for a local cache.\n",
    )
    return WikiCandidate(
        summary="Record cache mode",
        pages=[PageChange(page=page, expected_revision=expected_revision)],
        sources=sources,
        value="high",
    )


# ---------------------------------------------------------------------------
# C1304: ingest sources are read with a size cap and OSError tolerance
# ---------------------------------------------------------------------------


def test_ingest_source_larger_than_the_cap_is_discarded(
    manager, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kimo_cli.wiki import manager as manager_module

    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "big.md").write_text("x" * 64, encoding="utf-8")
    workspace_id = manager.registry.register(workspace)
    monkeypatch.setattr(manager_module, "_MAX_INGEST_SOURCE_BYTES", 16)

    source = CurrentSource(
        kind="workspace-file",
        workspace_id=workspace_id,
        relative_path="big.md",
    )
    result = manager.ingest(source, _candidate([]), _context())

    assert isinstance(result, DiscardedCandidate)
    assert result.reason == "ungrounded"
    assert result.detail is not None
    assert "too large" in result.detail


def test_ingest_source_vanishing_is_discarded_as_retryable(
    manager, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "notes.md").write_text("content", encoding="utf-8")
    workspace_id = manager.registry.register(workspace)
    monkeypatch.setattr(manager.registry, "resolve", lambda source: workspace / "gone.md")

    source = CurrentSource(
        kind="workspace-file",
        workspace_id=workspace_id,
        relative_path="notes.md",
    )
    result = manager.ingest(source, _candidate([]), _context())

    assert isinstance(result, DiscardedCandidate)
    assert result.reason == "ungrounded"
    assert result.retryable is True


# ---------------------------------------------------------------------------
# C1305: non-page entries are not listed as unparseable pages
# ---------------------------------------------------------------------------


def test_symlink_and_directory_named_like_pages_are_not_reported_as_errors(
    manager, tmp_path: Path
) -> None:
    categories = manager.layout.root / "concepts"
    categories.mkdir(parents=True, exist_ok=True)
    (categories / "cache-mode.md").write_text(
        "---\n"
        "title: Cache mode\n"
        "created: 2026-07-24T12:00:00+00:00\n"
        "updated: 2026-07-24T12:00:00+00:00\n"
        "tags:\n"
        "- sqlite\n"
        "revision: 1\n"
        "sources: []\n"
        "---\n\nWAL is appropriate.\n",
        encoding="utf-8",
    )
    (categories / "dir.md").mkdir()
    outside = tmp_path / "outside.md"
    outside.write_text("secret", encoding="utf-8")
    os.symlink(outside, categories / "linked.md")

    listing = manager.list_pages()

    paths = [summary.logical_path for summary in listing.pages]
    assert paths == ["concepts/cache-mode.md"]
    assert listing.pages[0].error is None


# ---------------------------------------------------------------------------
# C1306: re-citing an edited file refreshes its hash instead of accumulating
# ---------------------------------------------------------------------------


def test_re_citing_a_changed_workspace_source_replaces_the_stale_hash(
    manager, tmp_path: Path
) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "notes.md").write_text("v1", encoding="utf-8")
    workspace_id = manager.registry.register(workspace)

    first = _workspace_source(workspace_id, "notes.md", "v1")
    prepared = manager.prepare(_candidate([first]), _context())
    manager.commit(prepared)

    second = _workspace_source(workspace_id, "notes.md", "v2")
    prepared = manager.prepare(_candidate([second], expected_revision=1), _context())
    manager.commit(prepared)

    stored = manager.read("concepts/cache-mode.md").page
    assert stored.sources == [second]
