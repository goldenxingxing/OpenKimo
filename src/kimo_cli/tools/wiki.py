"""The sole model-facing interface for the shared, managed Wiki."""

import asyncio
import json
import re
from contextvars import ContextVar, Token
from dataclasses import dataclass, replace
from pathlib import PurePosixPath
from typing import Literal, cast, override
from uuid import UUID

from kosong.tooling import BriefDisplayBlock, CallableTool2, ToolError, ToolReturnValue
from pydantic import BaseModel, Field, field_validator

from kimo_cli.soul.agent import Runtime
from kimo_cli.tools.display import WikiApprovalBlock
from kimo_cli.utils.logging import logger
from kimo_cli.wiki.locking import WikiBusyError
from kimo_cli.wiki.manager import PreparedWikiChange, WikiManager, WikiRevisionMismatch
from kimo_cli.wiki.models import (
    CurrentSource,
    SourceRef,
    UnsafeWikiPath,
    UnsafeWikiPathEscape,
    WikiCandidate,
    has_url_credentials,
)
from kimo_cli.wiki.schema import content_hash
from kimo_cli.wiki.telemetry import track_wiki_event
from kimo_cli.wiki.transaction import WikiConflictError, WikiRecoveryRequired
from kimo_cli.wiki.triggers import (
    CheckpointDiscardReason,
    GrantRefusalReason,
    GrantReservation,
    WikiAdmissionGrant,
    WikiCheckpoint,
)
from kimo_cli.wiki.trusted_paths import UserTrustedPaths
from kimo_cli.wiki.value_gate import DiscardedCandidate, WikiContext

_ARCHIVE_SUFFIXES = frozenset({".7z", ".bz2", ".gz", ".rar", ".tar", ".tgz", ".xz", ".zip"})
_EXPLICIT_REMEMBER_INTENT = re.compile(
    r"(?is)(?:"
    # English: only the narrow "remember this ..." phrasing, or a write verb
    # whose object is explicitly the wiki/memory/knowledge store. A bare
    # "save the output, then check the wiki" is an ordinary instruction.
    r"\bremember\s+(?:this|that|the\s+following)\b|"
    r"\b(?:record|save|store|add)\s+(?:(?:this|that|it|the\s+following)\s+)?"
    r"(?:to|into|in)\s+(?:the\s+)?(?:wiki|memory|knowledge\s*base)\b|"
    # Chinese: "记住" is a memory verb and may take "这个/这些"; the generic
    # write verbs (记录/保存/写入/添加) must name wiki/知识库/记忆 explicitly, so
    # "保存这个文件" or "记录这个问题" are not consent to persist anything.
    r"记住.{0,32}(?:wiki|知识库|记忆|这(?:个|些)?|此)|"
    r"(?:wiki|知识库|记忆).{0,32}(?:记录|保存|写入|添加|记住)|"
    r"(?:记录|保存|写入|添加).{0,32}(?:wiki|知识库|记忆)"
    r")"
)
_EXPLICIT_REMEMBER_NEGATION = re.compile(
    r"(?is)(?:"
    r"\b(?:do\s+not|don't|never)\b.{0,16}\b(?:remember|record|save|store|add)\b|"
    r"(?:不要|别|无需|不必|不用).{0,8}(?:记住|记录|保存|写入|添加)"
    r")"
)
# A clause names what a revocation is about; a negation aimed at something else
# ("don't save the password") must not veto (or retract) consent to remember.
_REMEMBER_OBJECT = re.compile(
    r"(?is)(?:\b(?:this|that|it|the\s+following)\b|wiki|knowledge|知识库|记忆|这(?:个|些)|此|它)"
)
_CLAUSE_SPLIT = re.compile(r"[,，.。!！?？;；\n]+")


WikiDiscardReason = Literal[
    "low_value",
    "unstable",
    "ungrounded",
    "duplicate",
    "not_reusable",
]

_DISCARD_REASON_TO_TERMINAL: dict[WikiDiscardReason, CheckpointDiscardReason] = {
    "low_value": "not_useful",
    "unstable": "not_useful",
    "ungrounded": "not_useful",
    "duplicate": "superseded",
    "not_reusable": "not_useful",
}


class Params(BaseModel):
    """One controlled Wiki operation.

    ``source`` intentionally has no raw-path or URL variant: ingest is limited to
    current-turn inline content or a portable, registry-resolved workspace file.
    """

    operation: Literal["search", "read", "remember", "ingest", "lint", "discard"]
    checkpoint_id: str | None = Field(
        default=None,
        description=(
            "The runtime-issued checkpoint this call resolves. Required for remember, "
            "ingest, and discard. It must be copied from a checkpoint block; it cannot "
            "be invented."
        ),
    )
    discard_reason: WikiDiscardReason | None = Field(
        default=None,
        description="Why the checkpoint is not worth persisting. Required for discard.",
    )
    query: str | None = Field(default=None, description="Search query for the Knowledge Base.")
    page: str | None = Field(
        default=None,
        description=(
            "Logical Wiki page path in `category/slug.md` form: category is one of "
            "entities|concepts|comparisons|sources|queries|lint, and the slug matches "
            "`[\\w][\\w-]*` (Unicode word characters — uppercase and CJK are allowed). "
            "A two-part path without the `.md` suffix is accepted and completed. "
            "For lint, a declared category alone is also accepted."
        ),
    )

    @field_validator("page", mode="before")
    @classmethod
    def complete_missing_suffix(cls, value: object) -> object:
        """Accept `category/slug` and complete it to `category/slug.md`.

        Only a two-part path with no suffix at all is completed; a bare
        category (used when linting one category) is passed through unchanged.
        """
        if isinstance(value, str):
            path = PurePosixPath(value)
            if len(path.parts) == 2 and not path.suffix:
                return f"{value}.md"
        return value

    candidate: WikiCandidate | None = Field(
        default=None,
        description="Structured, sourced high-value change proposal for remember or ingest.",
    )
    source: CurrentSource | None = Field(
        default=None,
        description="Current-turn inline content or a registered workspace-relative file only.",
    )
    limit: int = Field(default=5, ge=1, le=20, description="Maximum number of search results.")


@dataclass(frozen=True, slots=True)
class WikiToolContext:
    """Trusted per-turn admission facts supplied by runtime wiring in Task 9.

    The model never provides this object.  It separates stable provenance and
    source permissions from the untrusted structured candidate payload.
    """

    provenance_session_id: UUID
    conversation_hashes: frozenset[str]
    allowed_workspace_ids: frozenset[UUID]
    candidate_high_value: bool
    stable: bool
    user_confirmed: bool
    reliable_source: bool
    explicit_remember_intent: bool = False
    # True when `user_confirmed` exists only because of explicit remember intent,
    # so a later steer can retract both together.
    user_confirmed_by_intent: bool = False


_current_wiki_turn_context = ContextVar[WikiToolContext | None](
    "current_wiki_turn_context",
    default=None,
)


def set_wiki_turn_context(
    runtime: Runtime,
    user_text: str,
    *,
    trusted_user_input: bool,
) -> Token[WikiToolContext | None]:
    """Install ephemeral write evidence for one real user turn.

    Synthetic/internal prompts keep the fail-closed base context. Only hashes
    of current-turn text are retained; raw conversation content is never added
    to runtime state or Wiki metadata.
    """
    base = getattr(runtime, "wiki_tool_context", None)
    if not trusted_user_input or not isinstance(base, WikiToolContext):
        return _current_wiki_turn_context.set(None)
    normalized = user_text.strip()
    explicit_remember_intent = _has_explicit_remember_intent(normalized)
    hashes = set(base.conversation_hashes)
    if user_text:
        hashes.add(content_hash(user_text.encode("utf-8")))
    if normalized:
        hashes.add(content_hash(normalized.encode("utf-8")))
    return _current_wiki_turn_context.set(
        WikiToolContext(
            provenance_session_id=base.provenance_session_id,
            conversation_hashes=frozenset(hashes),
            allowed_workspace_ids=base.allowed_workspace_ids,
            candidate_high_value=base.candidate_high_value,
            stable=base.stable,
            user_confirmed=base.user_confirmed or explicit_remember_intent,
            reliable_source=base.reliable_source,
            explicit_remember_intent=(base.explicit_remember_intent or explicit_remember_intent),
            user_confirmed_by_intent=(
                base.user_confirmed_by_intent
                or (explicit_remember_intent and not base.user_confirmed)
            ),
        )
    )


def reset_wiki_turn_context(token: Token[WikiToolContext | None]) -> None:
    _current_wiki_turn_context.reset(token)


def extend_wiki_turn_context(user_text: str) -> None:
    """Add trusted steer text hashes to an already active real user turn."""
    active = _current_wiki_turn_context.get()
    if active is None:
        return
    hashes = set(active.conversation_hashes)
    normalized = user_text.strip()
    explicit_remember_intent = _has_explicit_remember_intent(normalized)
    if user_text:
        hashes.add(content_hash(user_text.encode("utf-8")))
    if normalized:
        hashes.add(content_hash(normalized.encode("utf-8")))
    if _is_remember_revocation(normalized):
        # Consent is retractable within a turn: "actually, don't remember that"
        # clears the intent (and the confirmation it alone granted) instead of
        # being OR-ed into the flags for the rest of the turn.
        _current_wiki_turn_context.set(
            replace(
                active,
                conversation_hashes=frozenset(hashes),
                user_confirmed=(
                    False if active.user_confirmed_by_intent else active.user_confirmed
                ),
                explicit_remember_intent=False,
                user_confirmed_by_intent=False,
            )
        )
        return
    _current_wiki_turn_context.set(
        replace(
            active,
            conversation_hashes=frozenset(hashes),
            user_confirmed=active.user_confirmed or explicit_remember_intent,
            explicit_remember_intent=(active.explicit_remember_intent or explicit_remember_intent),
            user_confirmed_by_intent=(
                active.user_confirmed_by_intent
                or (explicit_remember_intent and not active.user_confirmed)
            ),
        )
    )


class Wiki(CallableTool2[Params]):
    """Search/read global knowledge and gate every managed write."""

    name = "Wiki"
    description = (
        "Search and read the global user Wiki, or prepare a sourced durable knowledge "
        "proposal. Use this tool instead of normal file mutation tools for Wiki content. "
        "Ingest accepts only current-turn inline content or a registered workspace-relative file. "
        "Pages are refused if their body or title contains machine-specific absolute paths "
        "(write repo-relative paths or names instead), credentials, file URIs, or URLs "
        "with embedded credentials — check the candidate for these before submitting."
    )
    params = Params

    def __init__(self, runtime: Runtime) -> None:
        trusted = getattr(runtime, "wiki_tool_context", None)
        provenance_help = ""
        if isinstance(trusted, WikiToolContext):
            # Provenance is the runtime's job. Asking the model for it means
            # asking it to reproduce a content hash byte for byte, which it
            # cannot do -- and a source it writes itself grants nothing anyway.
            provenance_help = (
                " When resolving a checkpoint, omit `sources` from the candidate and "
                "from each page: the runtime attaches the provenance it observed for "
                "that checkpoint."
            )
            if runtime.workspace_id is not None:
                # An ingest source still has to name its workspace, and unlike a
                # content hash this is something the model can copy verbatim.
                provenance_help += f" The current portable workspace_id is {runtime.workspace_id}."
        super().__init__(description=self.description + provenance_help)
        self._runtime = runtime

    @staticmethod
    def current_context(runtime: Runtime) -> WikiToolContext | None:
        base = getattr(runtime, "wiki_tool_context", None)
        active = _current_wiki_turn_context.get()
        if not isinstance(base, WikiToolContext):
            return None
        if (
            isinstance(active, WikiToolContext)
            and active.provenance_session_id == base.provenance_session_id
        ):
            return active
        return base

    @override
    async def __call__(self, params: Params) -> ToolReturnValue:
        if getattr(self._runtime, "role", "root") != "root":
            # Defence in depth: a custom agent spec may still list Wiki.
            return ToolError(
                message="The Knowledge Base is available to the root agent only.",
                brief="Wiki is root-only",
            )
        manager = getattr(self._runtime, "wiki", None)
        if manager is None:
            return ToolError(
                message="The Knowledge Base is unavailable for this session.",
                brief="Wiki unavailable",
            )
        try:
            if params.operation == "search":
                return await self._search(manager, params)
            if params.operation == "read":
                return await self._read(manager, params)
            if params.operation == "lint":
                return await self._lint(manager, params)
            if params.operation == "discard":
                return await self._discard(params)
            return await self._write(manager, params)
        except UnsafeWikiPathEscape as exc:
            logger.warning("Wiki path escape: {error}", error=exc)
            return ToolError(
                message=f"Wiki path resolves outside the Wiki: {exc}",
                brief="Wiki path escape",
            )
        except UnsafeWikiPath as exc:
            logger.warning("Invalid Wiki page path: {error}", error=exc)
            return ToolError(
                message=f"Invalid Wiki page path: {exc}",
                brief="Invalid Wiki page path",
            )
        except (ValueError, UnicodeError) as exc:
            # What was wrong with the request, so it can be fixed rather than
            # guessed at: "check the request" alone sent the model into retries
            # that repeated the same mistake. Filesystem errors stay generic
            # below, since they can name paths on this machine.
            logger.warning("Wiki operation failed: {error}", error=exc)
            return ToolError(
                message=f"Wiki operation failed: {_one_line(exc)}",
                brief="Wiki operation failed",
            )
        except (WikiBusyError, WikiConflictError, WikiRecoveryRequired) as exc:
            logger.warning("Wiki operation requires retry: {error}", error=exc)
            return ToolError(
                message="Wiki changed or is busy. Refresh the Wiki state and retry.",
                brief="Wiki retry required",
            )
        except OSError as exc:
            logger.warning("Wiki operation failed: {error}", error=exc)
            return ToolError(
                message="Wiki operation failed. Check the request and try again.",
                brief="Wiki operation failed",
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("Unexpected Wiki operation failure")
            track_wiki_event(
                "wiki_trigger_failed",
                stage=f"wiki_{params.operation}",
                error_class=type(exc).__name__,
            )
            return ToolError(
                message="Wiki operation failed. Check the request and try again.",
                brief="Wiki operation failed",
            )

    async def _search(self, manager: WikiManager, params: Params) -> ToolReturnValue:
        query = (params.query or "").strip()
        if not query:
            return ToolError(message="Wiki search requires a query.", brief="Missing Wiki query")
        results = await asyncio.to_thread(manager.search, query, params.limit)
        return _ok(
            {
                "results": [
                    {
                        "path": item.logical_path,
                        "title": item.title,
                        "summary": item.summary,
                        "snippet": item.snippet,
                        "score": item.score,
                        "revision": item.revision,
                    }
                    for item in results
                ]
            },
            brief=f"Wiki search: {len(results)} result(s)",
        )

    async def _read(self, manager: WikiManager, params: Params) -> ToolReturnValue:
        if not params.page:
            return ToolError(
                message="Wiki read requires a logical page path.",
                brief="Missing Wiki page",
            )
        result = await asyncio.to_thread(manager.read, params.page)
        return _ok(
            {
                "page": result.page.logical_path,
                "title": result.page.title,
                "revision": result.page.revision,
                "global_revision": result.global_revision,
                "content": result.content,
            },
            brief=f"Read Wiki page: {result.page.logical_path}",
        )

    async def _lint(self, manager: WikiManager, params: Params) -> ToolReturnValue:
        report = await asyncio.to_thread(manager.lint, params.page)
        return _ok(
            {
                "scope": report.scope,
                "scanned_pages": report.scanned_pages,
                "issues": [
                    {
                        "code": issue.code,
                        "page": issue.logical_path,
                        "detail": issue.detail,
                        "related_pages": list(issue.related_paths),
                    }
                    for issue in report.issues
                ],
            },
            brief=f"Wiki lint: {len(report.issues)} issue(s)",
        )

    async def _discard(self, params: Params) -> ToolReturnValue:
        """Close a checkpoint the root judged not worth persisting.

        Nothing is written, prepared, or queued: a discard is purely the root
        declining an opportunity, and it is the only alternative to persisting.
        """
        coordinator = getattr(self._runtime, "wiki_coordinator", None)
        if coordinator is None:
            return ToolError(
                message="There is no open checkpoint to discard.",
                brief="No Wiki checkpoint",
            )
        if params.discard_reason is None:
            return ToolError(
                message="Wiki discard requires a discard_reason.",
                brief="Missing discard reason",
            )
        checkpoint_id = (params.checkpoint_id or "").strip()
        checkpoint = await coordinator.resolvable_checkpoint(checkpoint_id)
        if checkpoint is None:
            return ToolError(
                message=(
                    "That checkpoint is not open for resolution. Use a checkpoint_id from "
                    "the current checkpoint block."
                ),
                brief="Unknown Wiki checkpoint",
            )
        await coordinator.discard(
            checkpoint.checkpoint_id,
            _DISCARD_REASON_TO_TERMINAL[params.discard_reason],
        )
        return _ok(
            {"checkpoint_id": checkpoint.checkpoint_id, "resolution": "discarded"},
            brief="Wiki checkpoint discarded",
        )

    async def _resolvable_checkpoint_or_error(self, params: Params) -> object:
        """Require a real, open checkpoint before any write is even prepared."""
        coordinator = getattr(self._runtime, "wiki_coordinator", None)
        if coordinator is None:
            return None
        checkpoint_id = (params.checkpoint_id or "").strip()
        if not checkpoint_id:
            return ToolError(
                message=(
                    f"Wiki {params.operation} requires the checkpoint_id it resolves. "
                    "Copy it from the current checkpoint block, or call "
                    'Wiki(operation="discard") instead.'
                ),
                brief="Missing Wiki checkpoint",
            )
        checkpoint = await coordinator.resolvable_checkpoint(checkpoint_id)
        if checkpoint is None:
            return ToolError(
                message=(
                    "That checkpoint is not open for resolution. Use a checkpoint_id from "
                    "the current checkpoint block."
                ),
                brief="Unknown Wiki checkpoint",
            )
        return checkpoint

    async def _close_checkpoint(
        self,
        checkpoint: object,
        reason: CheckpointDiscardReason,
    ) -> None:
        coordinator = getattr(self._runtime, "wiki_coordinator", None)
        if coordinator is None or not isinstance(checkpoint, WikiCheckpoint):
            return
        await coordinator.discard(checkpoint.checkpoint_id, reason)

    async def _consume_checkpoint(self, checkpoint: object) -> None:
        coordinator = getattr(self._runtime, "wiki_coordinator", None)
        if coordinator is None or not isinstance(checkpoint, WikiCheckpoint):
            return
        await coordinator.consume_checkpoint(checkpoint.checkpoint_id)

    async def _fill_sources_from_checkpoint(
        self,
        checkpoint: WikiCheckpoint,
        candidate: WikiCandidate,
    ) -> WikiCandidate:
        """Supply provenance the runtime observed, when the model supplied none.

        Task 6 established that a model-supplied source hash contributes
        nothing to authorization — only the runtime's own evidence does. So
        demanding that the model restate those hashes was pure friction: it
        would have to guess the workspace id and reproduce a hash byte for
        byte, which is not something it can do. The model supplies the
        content; the runtime supplies the provenance.

        A candidate that does name its own sources is left exactly as it is,
        and still faces the full check.
        """
        coordinator = getattr(self._runtime, "wiki_coordinator", None)
        if coordinator is None:
            return candidate
        needs_fill = not candidate.sources or any(
            not change.page.sources for change in candidate.pages
        )
        if not needs_fill:
            return candidate
        sources = await coordinator.checkpoint_sources(checkpoint.checkpoint_id)
        if not sources:
            return candidate
        # Fill empty pages only from what the candidate itself names when it
        # names anything. Filling them with the checkpoint's full list while
        # leaving `candidate.sources` narrower made page sources a non-subset of
        # candidate sources, which `_is_grounded` then rejects as ungrounded.
        fill = list(candidate.sources) or list(sources)
        pages = [
            change.model_copy(
                update={"page": change.page.model_copy(update={"sources": list(fill)})}
            )
            if not change.page.sources
            else change
            for change in candidate.pages
        ]
        return candidate.model_copy(
            update={
                "sources": list(fill),
                "pages": pages,
            }
        )

    async def _verified_ingest_source(
        self,
        manager: WikiManager,
        source: CurrentSource,
        checkpoint: WikiCheckpoint | None,
    ) -> SourceRef | ToolError:
        """Derive an ingest source's SourceRef and admit it by kind before any grant.

        The grant hashes only the candidate, so a source that was never verified
        could ride along after it. Inline content must be text this session's
        trusted turn produced (or a conversation source the checkpoint observed);
        a workspace file must resolve inside a workspace this session is allowed
        to read, or a folder or single file the user named.
        """
        trusted = self.current_context(self._runtime)
        if trusted is None:
            return ToolError(
                message=(
                    "Wiki write proposal is unavailable until trusted session context is ready."
                ),
                brief="Wiki context unavailable",
            )
        derived = await asyncio.to_thread(
            manager.ingest_source_ref, source, session_id=trusted.provenance_session_id
        )
        if isinstance(derived, DiscardedCandidate):
            detail = f" ({derived.detail})" if derived.detail else ""
            return ToolError(
                message=f"Wiki candidate discarded: {derived.reason}{detail}.",
                brief="Wiki candidate discarded",
            )
        if derived.kind == "conversation":
            observed_keys: frozenset[str] = frozenset()
            coordinator = getattr(self._runtime, "wiki_coordinator", None)
            if checkpoint is not None and coordinator is not None:
                observed = await coordinator.checkpoint_sources(
                    checkpoint.checkpoint_id, evidence_only=True
                )
                observed_keys = frozenset(
                    _canonical_source_key(item) for item in observed if item.kind == "conversation"
                )
            if (
                derived.content_hash not in trusted.conversation_hashes
                and _canonical_source_key(derived) not in observed_keys
            ):
                return ToolError(
                    message=(
                        "Wiki ingest inline content is not a trusted message or an observed "
                        "source in this session. The checkpoint is still open: send content "
                        "the user wrote this turn, or use a workspace-file source."
                    ),
                    brief="Wiki ingest source not verified",
                )
        elif derived.kind == "workspace-file" and not _workspace_file_is_allowed(
            self._runtime,
            derived.workspace_id,
            derived.path,
            trusted.allowed_workspace_ids | _user_trusted_workspace_ids(self._runtime),
        ):
            return ToolError(
                message="Wiki ingest source is outside the trusted allowed workspace.",
                brief="Wiki candidate discarded",
            )
        return derived

    async def _reserve_grant(
        self,
        manager: WikiManager,
        checkpoint: WikiCheckpoint,
        params: Params,
        candidate_hash: str,
        *,
        ingest_source: SourceRef | None = None,
    ) -> GrantReservation:
        coordinator = getattr(self._runtime, "wiki_coordinator", None)
        assert params.candidate is not None
        if coordinator is None:
            return GrantReservation(reason="not_open")
        trusted = self.current_context(self._runtime)
        allowed_workspaces = (
            trusted.allowed_workspace_ids if trusted is not None else frozenset()
        ) | _user_trusted_workspace_ids(self._runtime)
        if (
            params.source is not None
            and params.source.kind == "workspace-file"
            and not _workspace_file_is_allowed(
                self._runtime,
                params.source.workspace_id,
                params.source.relative_path,
                allowed_workspaces,
            )
        ):
            return GrantReservation(reason="unobserved_source")
        conversation_hashes: frozenset[str] = (
            trusted.conversation_hashes if trusted is not None else frozenset[str]()
        )
        session_id = (
            trusted.provenance_session_id
            if trusted is not None
            else coordinator.provenance_session_id
        )
        observed = await coordinator.checkpoint_sources(
            checkpoint.checkpoint_id, evidence_only=True
        )
        observed_keys = frozenset(
            _canonical_source_key(source) for source in observed if source.kind == "conversation"
        )
        trusted_paths = _runtime_trusted_paths(self._runtime)
        verified = await asyncio.to_thread(
            _verified_source_keys,
            manager,
            params.candidate,
            conversation_hashes,
            session_id,
            observed_conversation_keys=observed_keys,
            trusted_paths=trusted_paths,
        )
        source_keys = _candidate_source_keys(params.candidate)
        if ingest_source is not None:
            # The source the manager will attach is part of what this grant
            # authorizes: it must be verified and observed, like any candidate
            # source, or the write it backs would not be grounded in evidence.
            key = _canonical_source_key(ingest_source)
            source_keys = source_keys | {key}
            if _source_is_verified(
                manager,
                ingest_source,
                conversation_hashes,
                session_id,
                observed_keys,
                trusted_paths,
            ):
                verified = verified | {key}
        return await coordinator.reserve_grant_detailed(
            checkpoint.checkpoint_id,
            candidate_hash=candidate_hash,
            source_keys=source_keys,
            verified_source_keys=verified,
        )

    async def _finish_grant(
        self,
        grant: WikiAdmissionGrant | None,
        outcome: Literal["persisted", "declined", "discarded", "failed"],
    ) -> None:
        coordinator = getattr(self._runtime, "wiki_coordinator", None)
        if coordinator is None or grant is None:
            return
        await coordinator.finish_grant(
            grant.checkpoint_id,
            outcome=outcome,
            candidate_hash=grant.candidate_hash,
        )

    async def _write(self, manager: WikiManager, params: Params) -> ToolReturnValue:
        resolvable = await self._resolvable_checkpoint_or_error(params)
        if isinstance(resolvable, ToolError):
            return resolvable
        if params.candidate is None:
            return ToolError(
                message=f"Wiki {params.operation} requires a structured candidate.",
                brief="Missing Wiki candidate",
            )
        # Checked before a grant is reserved: a missing or unsupported source is
        # a mistake in the request, and spending the checkpoint on it left the
        # model's corrected retry refused as a checkpoint that is not open.
        source_error = _ingest_source_error(params)
        if source_error is not None:
            return source_error
        operation = cast(Literal["remember", "ingest"], params.operation)
        grant: WikiAdmissionGrant | None = None
        ingest_source_ref: SourceRef | None = None
        if isinstance(resolvable, WikiCheckpoint):
            if params.operation == "ingest":
                assert params.source is not None
                # Authorize the source the same way the candidate is: resolved
                # and verified before a grant exists, so the grant covers what
                # the manager will actually attach to the pages.
                checked = await self._verified_ingest_source(manager, params.source, resolvable)
                if isinstance(checked, ToolError):
                    return checked
                ingest_source_ref = checked
            params = params.model_copy(
                update={
                    "candidate": await self._fill_sources_from_checkpoint(
                        resolvable, params.candidate
                    )
                }
            )
            assert params.candidate is not None
            reservation = await self._reserve_grant(
                manager,
                resolvable,
                params,
                _candidate_hash(params.candidate),
                ingest_source=ingest_source_ref,
            )
            grant = reservation.grant
            if grant is None:
                return ToolError(
                    message=_refusal_message(reservation.reason),
                    brief="Wiki candidate not admitted",
                )
            context = WikiContext.from_grant(grant, operation)
        else:
            if params.operation == "ingest":
                assert params.source is not None
                checked = await self._verified_ingest_source(manager, params.source, None)
                if isinstance(checked, ToolError):
                    return checked
                ingest_source_ref = checked
            legacy = self._context(operation, params.candidate, params.source)
            if isinstance(legacy, ToolError):
                return legacy
            context = legacy
        try:
            return await self._prepare_and_commit(
                manager,
                params,
                context,
                resolvable=resolvable,
                grant=grant,
                ingest_source=ingest_source_ref,
            )
        except (WikiBusyError, WikiConflictError, WikiRecoveryRequired):
            # The Wiki moved under us. Hand the checkpoint back so the identical
            # candidate may retry after a fresh read; changed content must earn
            # a new grant.
            await self._release_or_finish(grant)
            raise
        except WikiRevisionMismatch as exc:
            # Updating a page without its current revision is a mistake in the
            # request, and the knowledge is no less worth keeping for it.
            # Spending the checkpoint here left the model holding a corrected
            # candidate and no checkpoint to send it with.
            released = await self._release_or_finish(grant)
            if released:
                reopened = (
                    " The checkpoint is still open: send the corrected candidate with"
                    " the same checkpoint_id."
                )
            elif grant is not None:
                reopened = (
                    " The checkpoint is now closed; do not retry with the same"
                    " checkpoint_id. Start a new checkpoint instead."
                )
            else:
                reopened = ""
            return ToolError(message=f"{exc}{reopened}", brief="Wiki page revision mismatch")
        except BaseException:
            # No path may leave write authority outstanding, including a
            # cancellation or an unexpected failure inside Approval.
            await self._finish_grant(grant, "failed")
            raise

    async def _release_or_finish(self, grant: WikiAdmissionGrant | None) -> bool:
        """Release a grant for one retry, or spend it if it cannot be released.

        Returns True only when the checkpoint was returned to ``pending``.
        """
        coordinator = getattr(self._runtime, "wiki_coordinator", None)
        if coordinator is None or grant is None:
            return False
        if await coordinator.release_retry(grant.checkpoint_id, grant.candidate_hash):
            return True
        await self._finish_grant(grant, "failed")
        return False

    async def _prepare_and_commit(
        self,
        manager: WikiManager,
        params: Params,
        context: WikiContext,
        *,
        resolvable: object,
        grant: WikiAdmissionGrant | None,
        ingest_source: SourceRef | None = None,
    ) -> ToolReturnValue:
        assert params.candidate is not None
        prepared: PreparedWikiChange | DiscardedCandidate
        if params.operation == "remember":
            prepared = await asyncio.to_thread(manager.prepare, params.candidate, context)
        else:
            assert params.source is not None
            prepared = await asyncio.to_thread(
                manager.ingest,
                params.source,
                params.candidate,
                context,
                expected_source=ingest_source,
            )
        if isinstance(prepared, DiscardedCandidate):
            track_wiki_event(
                "wiki_candidate_discarded",
                reason=prepared.reason,
                checkpoint_id=_checkpoint_id_of(resolvable),
                page_count=len(params.candidate.pages),
            )
            detail = f" ({prepared.detail})" if prepared.detail else ""
            if prepared.retryable:
                # Unlike the value judgements, this one is about how the page is
                # written, not whether it is worth keeping. Spending the
                # checkpoint on a fixable phrasing would lose real knowledge, so
                # the same candidate may come back corrected.
                released = await self._release_or_finish(grant)
                hint = (
                    " and send it again, or discard the checkpoint."
                    if released
                    else ". The checkpoint is now closed; do not retry with the same"
                    " checkpoint_id. Start a new checkpoint instead."
                )
                return ToolError(
                    message=(
                        f"This page cannot be stored as written{detail}. Rewrite the "
                        "affected text — absolute paths, credentials, and raw URLs do not "
                        f"belong in a Wiki page{hint}"
                    ),
                    brief="Wiki candidate discarded",
                )
            # Every other gate reason is a judgement on the knowledge itself, so
            # the opportunity is spent either way.
            await self._finish_grant(grant, "discarded")
            await self._close_checkpoint(resolvable, "not_useful")
            return ToolError(
                message=(
                    f"Wiki candidate discarded: {prepared.reason}{detail}. The checkpoint "
                    "is now resolved; do not retry it."
                ),
                brief="Wiki candidate discarded",
            )
        approval = self._runtime.approval
        if not approval.is_yolo():
            trusted = self.current_context(self._runtime)
            assert trusted is not None
            track_wiki_event(
                "wiki_approval_requested",
                mode="afk" if approval.is_afk() else "normal",
                page_count=len(prepared.pages),
                checkpoint_id=_checkpoint_id_of(resolvable),
            )
            result = await approval.request(
                self.name,
                "wiki.write",
                f"Record: {prepared.summary}\nChanges: {len(prepared.pages)} pages",
                display=[
                    WikiApprovalBlock.from_prepared(
                        prepared,
                        workspace_id=(
                            str(self._runtime.workspace_id)
                            if self._runtime.workspace_id is not None
                            else None
                        ),
                        session_id=str(trusted.provenance_session_id),
                    )
                ],
                request_policy="session_only",
            )
            if not result:
                await self._finish_grant(grant, "declined")
                await self._close_checkpoint(resolvable, "user_declined")
                # Same as memory: recording a page is incidental to whatever
                # the agent was actually asked to do, so declining it must not
                # end the turn.
                return result.rejection_error(stops_turn=False)
        # Cancelling the await does not stop the worker thread, which can still
        # commit pages and bump the revision. Shield it, and on cancellation
        # wait for the real outcome before resolving the grant/checkpoint, so a
        # committed write is reported as persisted rather than failed.
        commit_task = asyncio.create_task(asyncio.to_thread(manager.commit, prepared))
        try:
            committed = await asyncio.shield(commit_task)
        except asyncio.CancelledError:
            committed: PreparedWikiChange | None
            try:
                committed = await commit_task
            except Exception:
                committed = None
            if committed is not None:
                track_wiki_event(
                    "wiki_committed",
                    page_count=len(committed.pages),
                    global_revision=committed.global_revision,
                    checkpoint_id=_checkpoint_id_of(resolvable),
                )
                await self._finish_grant(grant, "persisted")
                await self._consume_checkpoint(resolvable)
            raise
        track_wiki_event(
            "wiki_committed",
            page_count=len(committed.pages),
            global_revision=committed.global_revision,
            checkpoint_id=_checkpoint_id_of(resolvable),
        )
        await self._finish_grant(grant, "persisted")
        await self._consume_checkpoint(resolvable)
        return _ok(
            {
                "status": "committed",
                "summary": prepared.summary,
                "pages": list(committed.pages),
                "global_revision": committed.global_revision,
                "search_index_current": committed.search_index_current,
            },
            brief=f"Wiki updated: {len(committed.pages)} page(s)",
        )

    def _context(
        self,
        operation: Literal["remember", "ingest"],
        candidate: WikiCandidate,
        source: CurrentSource | None,
    ) -> WikiContext | ToolError:
        trusted = self.current_context(self._runtime)
        if not isinstance(trusted, WikiToolContext):
            return ToolError(
                message=(
                    "Wiki write proposal is unavailable until trusted session context is ready."
                ),
                brief="Wiki context unavailable",
            )
        trusted = replace(
            trusted,
            allowed_workspace_ids=(
                trusted.allowed_workspace_ids | _user_trusted_workspace_ids(self._runtime)
            ),
        )
        if (
            source is not None
            and source.kind == "workspace-file"
            and not _workspace_file_is_allowed(
                self._runtime,
                source.workspace_id,
                source.relative_path,
                trusted.allowed_workspace_ids,
            )
        ):
            return ToolError(
                message="Wiki ingest source is outside the trusted allowed workspace.",
                brief="Wiki candidate discarded",
            )
        if not _sources_are_trusted(candidate, source, trusted, self._runtime):
            return ToolError(
                message="Wiki candidate is not grounded in this session's trusted sources.",
                brief="Wiki candidate discarded",
            )
        source_evidence = _has_independent_source_evidence(candidate, trusted, self._runtime)
        cross_turn_utility = (
            trusted.candidate_high_value or trusted.explicit_remember_intent or source_evidence
        )
        stable = trusted.stable or trusted.explicit_remember_intent or source_evidence
        if not cross_turn_utility or not stable:
            return ToolError(
                message="Wiki candidate lacks trusted high-value or stability evidence.",
                brief="Wiki candidate discarded",
            )
        return WikiContext(
            session_id=trusted.provenance_session_id,
            cross_turn_utility=cross_turn_utility,
            stable=stable,
            user_confirmed=trusted.user_confirmed,
            reliable_source=trusted.reliable_source,
            operation=operation,
        )


_REFUSAL_MESSAGES: dict[GrantRefusalReason, str] = {
    "not_open": (
        "That checkpoint is no longer open for resolution, so it cannot be persisted. "
        "Do not retry this write."
    ),
    "already_granted": (
        "A write for that checkpoint is already in flight. Do not retry this write."
    ),
    "no_source": (
        "That checkpoint has no source the runtime observed, so nothing can be grounded "
        'in it. Discard it with Wiki(operation="discard").'
    ),
    "unverified_source": (
        "A source behind that checkpoint can no longer be resolved — the file is gone, "
        "or it now sits outside the workspace it was read from. Read what you need "
        'again to open a fresh checkpoint, or discard this one with Wiki(operation="discard").'
    ),
    "unobserved_source": (
        "This candidate names sources the runtime did not observe for that checkpoint. "
        "Omit `sources` from the candidate and from each page and send it again: the "
        "runtime attaches the provenance it observed. Writing sources yourself cannot "
        "work, because they must match captured bytes exactly."
    ),
}
_DEFAULT_REFUSAL_MESSAGE = (
    "This candidate is not admissible for that checkpoint. Omit `sources` from the "
    "candidate and from each page and send it again, or discard the checkpoint."
)


def _refusal_message(reason: GrantRefusalReason | None) -> str:
    """Say what to do next, since a bare refusal only invites the same retry."""
    if reason is None:
        return _DEFAULT_REFUSAL_MESSAGE
    return _REFUSAL_MESSAGES.get(reason, _DEFAULT_REFUSAL_MESSAGE)


def _checkpoint_id_of(checkpoint: object) -> str | None:
    return checkpoint.checkpoint_id if isinstance(checkpoint, WikiCheckpoint) else None


def _one_line(error: BaseException, limit: int = 400) -> str:
    """An error's message on one line, bounded, for a model to act on."""
    text = " ".join(str(error).split()) or type(error).__name__
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _candidate_hash(candidate: WikiCandidate) -> str:
    """Identify the exact proposal a grant authorizes, content and all."""
    return content_hash(
        candidate.model_dump_json(exclude_none=True, round_trip=True).encode("utf-8")
    )


def _candidate_source_keys(candidate: WikiCandidate) -> frozenset[str]:
    """Every source the candidate and its pages claim, as canonical keys."""
    return frozenset(
        _canonical_source_key(source)
        for source in (
            *candidate.sources,
            *(source for change in candidate.pages for source in change.page.sources),
        )
    )


def _canonical_source_key(source: SourceRef) -> str:
    return source.model_dump_json(exclude_none=True)


def _verified_source_keys(
    manager: WikiManager,
    candidate: WikiCandidate,
    conversation_hashes: frozenset[str],
    session_id: UUID,
    *,
    observed_conversation_keys: frozenset[str] = frozenset(),
    trusted_paths: UserTrustedPaths | None = None,
) -> frozenset[str]:
    """Re-derive each claimed source and keep only those still resolvable.

    A source hash the model repeats back proves nothing, so each one is
    re-derived here: a workspace file must still resolve inside a registered
    workspace, a web source must be credential-free, and a conversation source
    must name this session and text the runtime actually accepted — either the
    user's own turn, or a result the runtime itself recorded as evidence for the
    checkpoint being resolved (``observed_conversation_keys``). The latter is
    what a Shell result becomes; without it every checkpoint grounded in one,
    including every subagent result that ran a command, was refused its own
    runtime-attached provenance, which the model has no way to correct.

    What this deliberately does *not* require is that a workspace file still
    hold the bytes the runtime captured. The agent edits the files it reads —
    that is most of what a session does — so demanding otherwise refused every
    `remember` that came after any write, including the provenance the runtime
    attached itself, which the model has no way to correct. Authorization does
    not rest on it either: `reserve_grant` still requires every source to be
    one the runtime's own evidence observed, hash included, so a fabricated
    ref cannot get through. Drift is a property of the stored page, and
    `wiki.lint` already reports it as `stale_provenance`.

    When ``trusted_paths`` is given, a source in a workspace the user trusted
    only as a single file must name that exact path: resolving a sibling would
    otherwise lend it the named file's trust.
    """
    verified: set[str] = set()
    for source in (
        *candidate.sources,
        *(source for change in candidate.pages for source in change.page.sources),
    ):
        if _source_is_verified(
            manager,
            source,
            conversation_hashes,
            session_id,
            observed_conversation_keys,
            trusted_paths,
        ):
            verified.add(_canonical_source_key(source))
    return frozenset(verified)


def _source_is_verified(
    manager: WikiManager,
    source: SourceRef,
    conversation_hashes: frozenset[str],
    session_id: UUID,
    observed_conversation_keys: frozenset[str],
    trusted_paths: UserTrustedPaths | None,
) -> bool:
    """Whether one source still resolves and is covered by this session's trust."""
    if source.kind == "workspace-file":
        if (
            trusted_paths is not None
            and source.workspace_id is not None
            and source.path is not None
            and trusted_paths.covers_workspace(source.workspace_id)
            and not trusted_paths.workspace_allows(source.workspace_id, source.path)
        ):
            return False
        try:
            resolved = manager.registry.resolve(source)
        except (OSError, ValueError):
            return False
        # `resolve` returns a path only when it is still contained in a
        # registered workspace and still a readable file.
        return resolved is not None
    if source.kind == "web":
        return source.url is not None and not has_url_credentials(str(source.url))
    if source.kind == "conversation":
        return source.session_id == session_id and (
            source.content_hash in conversation_hashes
            or _canonical_source_key(source) in observed_conversation_keys
        )
    return False


def _ok(payload: object, *, brief: str) -> ToolReturnValue:
    return ToolReturnValue(
        is_error=False,
        output=json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
        message="",
        display=[BriefDisplayBlock(text=brief)],
    )


def _ingest_source_error(params: Params) -> ToolError | None:
    if params.operation != "ingest":
        return None
    if params.source is None:
        return ToolError(
            message=(
                "Wiki ingest requires a source: the workspace file "
                '(kind="workspace-file", workspace_id, relative_path) or inline content '
                '(kind="inline", content) the pages are drawn from. The checkpoint is '
                "still open: add the source and send it again with the same "
                'checkpoint_id, or use operation="remember" for knowledge from the '
                "conversation itself."
            ),
            brief="Missing Wiki source",
        )
    if _is_archive_source(params.source):
        return ToolError(
            message=(
                "Wiki ingest does not accept archive sources. The checkpoint is still "
                "open: point the source at an extracted file, or send inline content."
            ),
            brief="Unsupported Wiki source",
        )
    return None


def _is_archive_source(source: CurrentSource) -> bool:
    if source.kind != "workspace-file" or source.relative_path is None:
        return False
    return any(source.relative_path.casefold().endswith(suffix) for suffix in _ARCHIVE_SUFFIXES)


def _has_explicit_remember_intent(user_text: str) -> bool:
    """Recognize a narrow user-authored request to persist durable knowledge.

    Negation is scoped to the clause it appears in: "Don't save the password,
    but remember this release rule" is consent, while "don't remember this" is
    not.
    """
    if not user_text:
        return False
    for clause in _CLAUSE_SPLIT.split(user_text):
        if _EXPLICIT_REMEMBER_INTENT.search(clause) and not _EXPLICIT_REMEMBER_NEGATION.search(
            clause
        ):
            return True
    return False


def _is_remember_revocation(user_text: str) -> bool:
    """True when a steer explicitly retracts consent to remember."""
    for clause in _CLAUSE_SPLIT.split(user_text):
        if _EXPLICIT_REMEMBER_NEGATION.search(clause) and _REMEMBER_OBJECT.search(clause):
            return True
    return False


def _runtime_trusted_paths(runtime: Runtime) -> UserTrustedPaths | None:
    trusted = getattr(runtime, "wiki_trusted_paths", None)
    return trusted if isinstance(trusted, UserTrustedPaths) else None


def _user_trusted_workspace_ids(runtime: Runtime) -> frozenset[UUID]:
    """Workspaces the user named as folders this session, trusted as a whole.

    A single file the user named shares its parent folder's registered workspace
    id; it is admitted only by exact path (`_workspace_file_is_allowed`), never
    by workspace id alone.
    """
    trusted = _runtime_trusted_paths(runtime)
    if trusted is None:
        return frozenset()
    return frozenset(root.workspace_id for root in trusted.roots if root.only_file is None)


def _workspace_file_is_allowed(
    runtime: Runtime,
    workspace_id: UUID | None,
    relative_path: str | None,
    allowed_workspace_ids: frozenset[UUID],
) -> bool:
    """Whether a workspace-file source is covered by this session's trust.

    A workspace the session is allowed or the user trusted as a folder admits
    every file in it. A single file the user named admits only that exact path,
    so a sibling in the same parent folder is refused.
    """
    if workspace_id is None or relative_path is None:
        return False
    if workspace_id in allowed_workspace_ids:
        return True
    trusted = _runtime_trusted_paths(runtime)
    return trusted is not None and trusted.workspace_allows(workspace_id, relative_path)


def _sources_are_trusted(
    candidate: WikiCandidate,
    current_source: CurrentSource | None,
    context: WikiToolContext,
    runtime: Runtime,
) -> bool:
    """Verify all supplied provenance against the trusted current-turn context."""
    if (
        current_source is not None
        and current_source.kind == "workspace-file"
        and not _workspace_file_is_allowed(
            runtime,
            current_source.workspace_id,
            current_source.relative_path,
            context.allowed_workspace_ids,
        )
    ):
        return False
    sources = (
        *candidate.sources,
        *(source for page in candidate.pages for source in page.page.sources),
    )
    for source in sources:
        if source.kind == "conversation":
            if (
                source.session_id != context.provenance_session_id
                or source.content_hash not in context.conversation_hashes
            ):
                return False
        elif source.kind == "workspace-file":
            if not _workspace_file_is_allowed(
                runtime, source.workspace_id, source.path, context.allowed_workspace_ids
            ):
                return False
        elif not context.reliable_source:
            return False
    return True


def _has_independent_source_evidence(
    candidate: WikiCandidate,
    context: WikiToolContext,
    runtime: Runtime,
) -> bool:
    """Derive durable-source evidence without trusting candidate value labels."""
    sources = (
        *candidate.sources,
        *(source for page in candidate.pages for source in page.page.sources),
    )
    return bool(sources) and all(
        (
            source.kind == "workspace-file"
            and _workspace_file_is_allowed(
                runtime, source.workspace_id, source.path, context.allowed_workspace_ids
            )
        )
        or (source.kind == "web" and context.reliable_source)
        for source in sources
    )
