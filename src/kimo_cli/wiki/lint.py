"""Read-only health checks for authoritative Wiki Markdown."""

from __future__ import annotations

import hashlib
import re
from collections import defaultdict
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from kimo_cli.wiki.models import SourceRef, WikiPage
from kimo_cli.wiki.schema import content_hash, parse_page

LintCode = Literal[
    "malformed_page",
    "dead_link",
    "orphan",
    "duplicate_hash",
    "duplicate_claim",
    "conflict_marker",
    "missing_provenance",
    "stale_provenance",
]
_WIKILINK = re.compile(r"\[\[([^\[\]]+)\]\]")
_CONFLICT = re.compile(r"(?im)^##+\s+Conflict\s*$|^<{7}")
_CLAIM = re.compile(r"(?m)^(?!\s*#)(?:\s*[-*]\s+)?(.{24,})$")
_MAX_RELATED_PATHS = 8
_CLAIM_EXCERPT_LEN = 60


@dataclass(frozen=True, slots=True)
class LintIssue:
    code: LintCode
    logical_path: str
    detail: str
    related_paths: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class LintReport:
    scope: str | None
    scanned_pages: int
    modified_pages: int
    issues: tuple[LintIssue, ...]


def lint_snapshot(
    raw_pages: Mapping[str, str],
    *,
    scope: str | None,
    resolve_source: Callable[[SourceRef], Path | None] | None = None,
    hand_written: frozenset[str] = frozenset(),
) -> LintReport:
    """Inspect one committed raw Markdown snapshot without mutating it.

    ``hand_written`` names pages a person last wrote through the admin panel.
    A person is their own source, so such a page is not missing provenance
    for having none recorded.
    """
    selected = {
        path: text
        for path, text in raw_pages.items()
        if scope is None or path.startswith(f"{scope}/")
    }
    issues: list[LintIssue] = []
    all_pages: dict[str, WikiPage] = {}
    parse_errors: dict[str, str] = {}
    for logical_path, text in sorted(raw_pages.items()):
        try:
            all_pages[logical_path] = parse_page(text, logical_path)
        except (ValueError, UnicodeError) as exc:
            parse_errors[logical_path] = str(exc)
    pages = {path: all_pages[path] for path in selected if path in all_pages}
    for logical_path in sorted(set(selected) - set(pages)):
        detail = parse_errors.get(logical_path, "page cannot be parsed")
        issues.append(
            LintIssue(
                code="malformed_page",
                logical_path=logical_path,
                detail=detail,
            )
        )

    valid_paths = set(all_pages)
    inbound: dict[str, set[str]] = defaultdict(set)
    for source_path, page in all_pages.items():
        for target in _WIKILINK.findall(page.body):
            target_path = f"{target}.md"
            # A self-link does not connect the page to the rest of the Wiki.
            if target_path in valid_paths and target_path != source_path:
                inbound[target_path].add(source_path)

    body_hashes: dict[str, list[str]] = defaultdict(list)
    claims: dict[str, list[str]] = defaultdict(list)
    for logical_path, page in sorted(pages.items()):
        # Report each missing target once per page; repeated mentions carry no
        # extra information (issues have no line numbers).
        for target in sorted(set(_WIKILINK.findall(page.body))):
            target_path = f"{target}.md"
            if target_path not in valid_paths:
                issues.append(
                    LintIssue(
                        code="dead_link",
                        logical_path=logical_path,
                        detail=f"missing target: {target_path}",
                        related_paths=(target_path,),
                    )
                )
        if not page.sources:
            if logical_path not in hand_written:
                issues.append(
                    LintIssue(
                        code="missing_provenance",
                        logical_path=logical_path,
                        detail="page has no source provenance",
                    )
                )
        elif resolve_source is not None:
            _append_provenance_issues(
                issues,
                logical_path,
                page.sources,
                resolve_source,
            )
        if _CONFLICT.search(page.body):
            issues.append(
                LintIssue(
                    code="conflict_marker",
                    logical_path=logical_path,
                    detail="page contains an explicit unresolved conflict",
                )
            )
        body_hashes[content_hash(page.body.strip().encode("utf-8"))].append(logical_path)
        for claim in _CLAIM.findall(page.body):
            normalized = " ".join(claim.casefold().split())
            if normalized:
                claims[normalized].append(logical_path)

    for logical_path in sorted(pages):
        if not inbound.get(logical_path):
            issues.append(
                LintIssue(
                    code="orphan",
                    logical_path=logical_path,
                    detail="page has no inbound Wiki links",
                )
            )
    _append_duplicates(issues, body_hashes, code="duplicate_hash")
    _append_duplicates(issues, claims, code="duplicate_claim")
    return LintReport(
        scope=scope,
        scanned_pages=len(selected),
        modified_pages=0,
        issues=tuple(
            sorted(issues, key=lambda issue: (issue.logical_path, issue.code, issue.detail))
        ),
    )


def _append_duplicates(
    issues: list[LintIssue],
    groups: Mapping[str, list[str]],
    *,
    code: Literal["duplicate_hash", "duplicate_claim"],
) -> None:
    for group_key, paths in groups.items():
        unique = tuple(sorted(set(paths)))
        if len(unique) < 2:
            continue
        # Name the shared content so findings from different duplicate groups
        # on the same page stay distinguishable, and cap related_paths so a
        # large group cannot blow up the serialized report.
        if code == "duplicate_claim":
            fingerprint = hashlib.sha256(group_key.encode("utf-8")).hexdigest()[:8]
            match_hint = f"{fingerprint}: {_excerpt(group_key)}"
        else:
            match_hint = group_key[:19]
        for logical_path in unique:
            others = tuple(path for path in unique if path != logical_path)
            issues.append(
                LintIssue(
                    code=code,
                    logical_path=logical_path,
                    detail=(
                        f"duplicate content also appears in {len(unique) - 1} page(s)"
                        f" (group {match_hint})"
                    ),
                    related_paths=others[:_MAX_RELATED_PATHS],
                )
            )


def _excerpt(text: str, limit: int = _CLAIM_EXCERPT_LEN) -> str:
    collapsed = " ".join(text.split())
    if len(collapsed) <= limit:
        return collapsed
    return collapsed[: limit - 1] + "\u2026"


def _append_provenance_issues(
    issues: list[LintIssue],
    logical_path: str,
    sources: list[SourceRef],
    resolve_source: Callable[[SourceRef], Path | None],
) -> None:
    seen: set[tuple[str, str, str]] = set()
    for source in sources:
        if source.kind != "workspace-file":
            continue
        key = (str(source.workspace_id), source.path or "", source.content_hash)
        if key in seen:
            continue
        seen.add(key)
        label = f"{source.workspace_id}:{source.path}"
        try:
            resolved = resolve_source(source)
        except (OSError, ValueError):
            resolved = None
        if resolved is None:
            issues.append(
                LintIssue(
                    code="missing_provenance",
                    logical_path=logical_path,
                    detail=f"workspace source is unavailable: {label}",
                )
            )
            continue
        try:
            actual_hash = content_hash(resolved.read_bytes())
        except OSError:
            issues.append(
                LintIssue(
                    code="missing_provenance",
                    logical_path=logical_path,
                    detail=f"workspace source cannot be read: {label}",
                )
            )
            continue
        if actual_hash != source.content_hash:
            issues.append(
                LintIssue(
                    code="stale_provenance",
                    logical_path=logical_path,
                    detail=f"workspace source hash changed: {label}",
                )
            )
