"""Phase 2 batch 1b regressions: ingest source authorization and trust scope.

C2052: `params.source` must be resolved and admitted before a grant is reserved,
and the manager must write exactly the SourceRef that was authorized.
C2123: a single file the user named is trusted as that file only; its sibling in
the same parent folder must not inherit the trust.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from kimo_cli.soul.agent import Runtime
from kimo_cli.tools.wiki import (
    Params,
    Wiki,
    WikiToolContext,
    reset_wiki_turn_context,
    set_wiki_turn_context,
)
from kimo_cli.wiki.evidence import WikiEvidenceReporter
from kimo_cli.wiki.intent import detect_durable_intent
from kimo_cli.wiki.manager import WikiManager
from kimo_cli.wiki.models import CurrentSource, PageChange, SourceRef, WikiCandidate, WikiPage
from kimo_cli.wiki.schema import content_hash
from kimo_cli.wiki.triggers import EvidenceObservation, WikiTriggerRejected, WikiTurnCoordinator
from kimo_cli.wiki.trusted_paths import UserTrustedPaths, trust_user_mentioned_paths
from kimo_cli.wiki.value_gate import DiscardedCandidate, WikiContext

_NOW = datetime(2026, 8, 3, tzinfo=UTC)
_SESSION_ID = UUID("723e4567-e89b-12d3-a456-426614174000")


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
    runtime.wiki_evidence_reporter = WikiEvidenceReporter(coordinator, runtime)
    runtime.wiki_tool_context = WikiToolContext(
        provenance_session_id=coordinator.provenance_session_id,
        conversation_hashes=frozenset(),
        allowed_workspace_ids=frozenset({workspace_id}),
        candidate_high_value=False,
        stable=False,
        user_confirmed=False,
        reliable_source=False,
    )
    runtime.wiki_trusted_paths = None
    try:
        yield runtime
    finally:
        manager.close()


def _source(session_id: UUID | None = None, *, digest: str = "a") -> SourceRef:
    return SourceRef(
        kind="conversation",
        session_id=session_id or _SESSION_ID,
        content_hash="sha256:" + digest * 64,
    )


def _candidate(source: SourceRef, *, body: str = "Signed tags only for every release.\n"):
    page = WikiPage(
        logical_path="concepts/release-rule.md",
        title="Release rule",
        created=_NOW,
        updated=_NOW,
        tags=["release"],
        sources=[source],
        revision=1,
        body=body,
    )
    return WikiCandidate(
        summary="Record the signed-tag release rule",
        pages=[PageChange(page=page, expected_revision=None)],
        sources=[source],
        value="high",
    )


def _unsourced() -> WikiCandidate:
    page = WikiPage(
        logical_path="concepts/release-rule.md",
        title="Release rule",
        created=_NOW,
        updated=_NOW,
        tags=["release"],
        sources=[],
        revision=1,
        body="Signed tags only for every release.\n",
    )
    return WikiCandidate(
        summary="Record the signed-tag release rule",
        pages=[PageChange(page=page, expected_revision=None)],
        sources=[],
        value="high",
    )


def _revision(runtime: Runtime) -> str:
    return runtime.wiki.layout.revision.read_text(encoding="utf-8")


async def _file_checkpoint(runtime: Runtime, path: Path, *, workspace_id: UUID | None = None):
    """Open a root_evidence checkpoint grounded in one workspace file."""
    coordinator = runtime.wiki_coordinator
    workspace_id = workspace_id or runtime.workspace_id
    if not path.exists():
        path.write_text("durable decision", encoding="utf-8")
    await coordinator.begin_turn("where is the rule", "where is the rule")
    source = runtime.wiki.registry.relative_source(workspace_id, path)
    evidence = await coordinator.record_evidence(
        EvidenceObservation(
            root_turn_id=coordinator.active_turn_id,
            workspace_id=workspace_id,
            producer_role="root",
            producer_id=None,
            run_generation=None,
            tool_call_id="call-read",
            source_class="workspace-file",
            request_hash=content_hash(b"read"),
            result_hash=source.content_hash,
            logical_paths=(source.path,),
            source_refs=(source,),
            reliable=True,
            stable_snapshot=True,
            triggering=True,
        )
    )
    assert evidence is not None
    checkpoint = await coordinator.create_checkpoint(
        "root_evidence",
        evidence_ids=(evidence.evidence_id,),
        summary_hash=content_hash(b"the rule lives in decision.md"),
    )
    assert checkpoint is not None
    return checkpoint, source


def _trusted_named_file(runtime: Runtime, tmp_path: Path):
    folder = (tmp_path / "downloads").resolve()
    folder.mkdir(exist_ok=True)
    named = folder / "report.md"
    named.write_text("named report\n", encoding="utf-8")
    sibling = folder / "other.md"
    sibling.write_text("other report\n", encoding="utf-8")
    trust_user_mentioned_paths(runtime, f"look at `{named}`")
    trusted = runtime.wiki_trusted_paths
    assert isinstance(trusted, UserTrustedPaths)
    workspace_id = next(root.workspace_id for root in trusted.roots if root.root == folder)
    return workspace_id, named, sibling


# ---------------------------------------------------------------------------
# C2052: ingest source is authorized before the grant, and written as authorized
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ingest_inline_content_the_turn_never_said_is_refused(wiki_runtime) -> None:
    path = Path(str(wiki_runtime.session.work_dir)) / "decision.md"
    checkpoint, observed = await _file_checkpoint(wiki_runtime, path)
    before = _revision(wiki_runtime)

    result = await Wiki(wiki_runtime)(
        Params(
            operation="ingest",
            checkpoint_id=checkpoint.checkpoint_id,
            source=CurrentSource(kind="inline", content="content the user never wrote"),
            candidate=_candidate(observed),
        )
    )

    assert result.is_error
    assert "not a trusted message" in result.message
    assert _revision(wiki_runtime) == before
    assert wiki_runtime.wiki_coordinator.unconsumed_grant_count == 0
    assert await wiki_runtime.wiki_coordinator.resolvable_checkpoint(checkpoint.checkpoint_id)


@pytest.mark.asyncio
async def test_ingest_workspace_source_the_checkpoint_never_observed_is_refused(
    wiki_runtime,
) -> None:
    workspace = Path(str(wiki_runtime.session.work_dir))
    checkpoint, observed = await _file_checkpoint(wiki_runtime, workspace / "decision.md")
    (workspace / "other.md").write_text("never opened\n", encoding="utf-8")
    before = _revision(wiki_runtime)

    result = await Wiki(wiki_runtime)(
        Params(
            operation="ingest",
            checkpoint_id=checkpoint.checkpoint_id,
            source=CurrentSource(
                kind="workspace-file",
                workspace_id=wiki_runtime.workspace_id,
                relative_path="other.md",
            ),
            candidate=_candidate(observed),
        )
    )

    assert result.is_error
    assert "did not observe" in result.message
    assert _revision(wiki_runtime) == before
    assert wiki_runtime.wiki_coordinator.unconsumed_grant_count == 0


@pytest.mark.asyncio
async def test_ingest_observed_workspace_source_is_admitted_and_written(wiki_runtime) -> None:
    path = Path(str(wiki_runtime.session.work_dir)) / "decision.md"
    checkpoint, observed = await _file_checkpoint(wiki_runtime, path)

    result = await Wiki(wiki_runtime)(
        Params(
            operation="ingest",
            checkpoint_id=checkpoint.checkpoint_id,
            source=CurrentSource(
                kind="workspace-file",
                workspace_id=wiki_runtime.workspace_id,
                relative_path=observed.path,
            ),
            candidate=_candidate(observed),
        )
    )

    assert not result.is_error, result.message
    assert observed in wiki_runtime.wiki.read("concepts/release-rule.md").page.sources


@pytest.mark.asyncio
async def test_ingest_inline_content_matching_the_users_turn_is_admitted(wiki_runtime) -> None:
    text = "Remember this release rule"
    coordinator = wiki_runtime.wiki_coordinator
    await coordinator.begin_turn(text, text)
    intent = detect_durable_intent(text)
    assert intent is not None
    checkpoint = await coordinator.record_durable_intent(intent)
    assert checkpoint is not None
    token = set_wiki_turn_context(wiki_runtime, text, trusted_user_input=True)
    try:
        result = await Wiki(wiki_runtime)(
            Params(
                operation="ingest",
                checkpoint_id=checkpoint.checkpoint_id,
                source=CurrentSource(kind="inline", content=text),
                candidate=_unsourced(),
            )
        )
    finally:
        reset_wiki_turn_context(token)

    assert not result.is_error, result.message
    page = wiki_runtime.wiki.read("concepts/release-rule.md").page
    assert (
        SourceRef(
            kind="conversation",
            session_id=coordinator.provenance_session_id,
            content_hash=content_hash(text.encode("utf-8")),
        )
        in page.sources
    )


@pytest.mark.asyncio
async def test_candidate_naming_another_source_than_the_ingest_is_refused(wiki_runtime) -> None:
    workspace = Path(str(wiki_runtime.session.work_dir))
    checkpoint, observed = await _file_checkpoint(wiki_runtime, workspace / "decision.md")
    extra = workspace / "extra.md"
    extra.write_text("also never opened\n", encoding="utf-8")
    unobserved = wiki_runtime.wiki.registry.relative_source(wiki_runtime.workspace_id, extra)
    before = _revision(wiki_runtime)

    result = await Wiki(wiki_runtime)(
        Params(
            operation="ingest",
            checkpoint_id=checkpoint.checkpoint_id,
            source=CurrentSource(
                kind="workspace-file",
                workspace_id=wiki_runtime.workspace_id,
                relative_path=observed.path,
            ),
            candidate=_candidate(unobserved),
        )
    )

    assert result.is_error
    assert _revision(wiki_runtime) == before


def test_manager_ingest_refuses_a_source_that_changed_after_authorization(
    tmp_path: Path,
) -> None:
    """The authorized SourceRef is binding: the bytes written must still match it."""
    manager = WikiManager(tmp_path / "wiki", wal=False)
    try:
        workspace = tmp_path / "ws"
        workspace.mkdir()
        path = workspace / "notes.md"
        path.write_text("authorized bytes", encoding="utf-8")
        workspace_id = manager.registry.register(workspace)
        source = CurrentSource(
            kind="workspace-file",
            workspace_id=workspace_id,
            relative_path="notes.md",
        )
        authorized = manager.ingest_source_ref(source, session_id=_SESSION_ID)
        assert isinstance(authorized, SourceRef)
        path.write_text("bytes changed after the grant", encoding="utf-8")

        result = manager.ingest(
            source,
            _candidate(authorized),
            WikiContext(
                session_id=_SESSION_ID,
                cross_turn_utility=True,
                stable=True,
                user_confirmed=True,
                reliable_source=True,
                operation="ingest",
            ),
            expected_source=authorized,
        )

        assert isinstance(result, DiscardedCandidate)
        assert result.reason == "ungrounded"
        assert result.retryable is True
        assert result.detail is not None and "no longer matches" in result.detail
    finally:
        manager.close()


# ---------------------------------------------------------------------------
# C2123: a named file is trusted as that file only, not its whole parent folder
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_single_file_trust_refuses_evidence_from_a_sibling(
    wiki_runtime, tmp_path: Path
) -> None:
    workspace_id, named, sibling = _trusted_named_file(wiki_runtime, tmp_path)
    coordinator = wiki_runtime.wiki_coordinator
    await coordinator.begin_turn("file", "file")

    def observe(path: Path) -> EvidenceObservation:
        source = wiki_runtime.wiki.registry.relative_source(workspace_id, path)
        return EvidenceObservation(
            root_turn_id=coordinator.active_turn_id,
            workspace_id=wiki_runtime.workspace_id,
            producer_role="root",
            producer_id=None,
            run_generation=None,
            tool_call_id=f"read-{source.path}",
            source_class="workspace-file",
            request_hash=content_hash(b"read"),
            result_hash=source.content_hash,
            logical_paths=(source.path,),
            source_refs=(source,),
            reliable=True,
            stable_snapshot=True,
            triggering=True,
        )

    with pytest.raises(WikiTriggerRejected):
        await coordinator.record_evidence(observe(sibling))

    assert await coordinator.record_evidence(observe(named)) is not None


async def _evidence_checkpoint(
    runtime: Runtime, path: Path, *, workspace_id: UUID, tool_call_id: str
):
    """Record one file observation and open a checkpoint on it, without triggering."""
    coordinator = runtime.wiki_coordinator
    await coordinator.begin_turn("file", "file")
    source = runtime.wiki.registry.relative_source(workspace_id, path)
    evidence = await coordinator.record_evidence(
        EvidenceObservation(
            root_turn_id=coordinator.active_turn_id,
            workspace_id=runtime.workspace_id,
            producer_role="root",
            producer_id=None,
            run_generation=None,
            tool_call_id=tool_call_id,
            source_class="workspace-file",
            request_hash=content_hash(b"read"),
            result_hash=source.content_hash,
            logical_paths=(source.path,),
            source_refs=(source,),
            reliable=True,
            stable_snapshot=True,
            triggering=False,
        )
    )
    assert evidence is not None
    checkpoint = await coordinator.create_checkpoint(
        "root_evidence",
        evidence_ids=(evidence.evidence_id,),
        summary_hash=content_hash(b"the rule lives in the named file"),
    )
    assert checkpoint is not None
    return checkpoint, source


@pytest.mark.asyncio
async def test_single_file_trust_admits_the_named_file_only(wiki_runtime, tmp_path: Path) -> None:
    workspace_id, named, sibling = _trusted_named_file(wiki_runtime, tmp_path)
    checkpoint, named_ref = await _evidence_checkpoint(
        wiki_runtime, named, workspace_id=workspace_id, tool_call_id="read-named"
    )

    def ingest(relative_path: str) -> Params:
        return Params(
            operation="ingest",
            checkpoint_id=checkpoint.checkpoint_id,
            source=CurrentSource(
                kind="workspace-file",
                workspace_id=workspace_id,
                relative_path=relative_path,
            ),
            candidate=_candidate(named_ref),
        )

    sibling_result = await Wiki(wiki_runtime)(ingest(sibling.name))
    assert sibling_result.is_error
    assert "allowed workspace" in sibling_result.message.lower()
    assert await wiki_runtime.wiki_coordinator.resolvable_checkpoint(checkpoint.checkpoint_id)

    named_result = await Wiki(wiki_runtime)(ingest(named.name))
    assert not named_result.is_error, named_result.message
    assert named_ref in wiki_runtime.wiki.read("concepts/release-rule.md").page.sources


@pytest.mark.asyncio
async def test_folder_trust_still_admits_other_files_in_the_folder(
    wiki_runtime, tmp_path: Path
) -> None:
    folder = (tmp_path / "notes").resolve()
    folder.mkdir()
    first = folder / "first.md"
    first.write_text("first\n", encoding="utf-8")
    sibling = folder / "second.md"
    sibling.write_text("second\n", encoding="utf-8")
    trust_user_mentioned_paths(wiki_runtime, f"look in `{folder}`")
    trusted = wiki_runtime.wiki_trusted_paths
    assert isinstance(trusted, UserTrustedPaths)
    workspace_id = trusted.roots[-1].workspace_id
    assert trusted.roots[-1].only_file is None

    checkpoint, source = await _evidence_checkpoint(
        wiki_runtime, sibling, workspace_id=workspace_id, tool_call_id="read-second"
    )
    result = await Wiki(wiki_runtime)(
        Params(
            operation="ingest",
            checkpoint_id=checkpoint.checkpoint_id,
            source=CurrentSource(
                kind="workspace-file",
                workspace_id=workspace_id,
                relative_path="second.md",
            ),
            candidate=_candidate(source),
        )
    )
    assert not result.is_error, result.message
    assert source in wiki_runtime.wiki.read("concepts/release-rule.md").page.sources
