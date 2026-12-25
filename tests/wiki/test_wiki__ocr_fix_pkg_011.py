"""Regression tests for OCR fix package pkg_011 (wiki schema + transaction)."""

from __future__ import annotations

import json
import unicodedata
from datetime import UTC, datetime
from pathlib import Path

import pytest

import kimo_cli.wiki.transaction as transaction_module
from kimo_cli.wiki.initialize import ensure_wiki
from kimo_cli.wiki.models import (
    PageChange,
    PageDeletion,
    UnsafeWikiPage,
    UnsafeWikiPath,
    WikiPage,
)
from kimo_cli.wiki.schema import parse_page, render_page, validate_logical_page
from kimo_cli.wiki.transaction import (
    WikiConflictError,
    WikiTransaction,
    recover_transactions,
)

_INDEX = b"# Wiki Index\n\n- [[concepts/demo]]\n"
_LOG = b"# Wiki Log\n\n## [2026-07-24] remember | demo\n"


def _page(path: str, *, revision: int, body: str) -> WikiPage:
    now = datetime(2026, 7, 24, tzinfo=UTC)
    return WikiPage(
        logical_path=path,
        title="Atomic writes",
        created=now,
        updated=now,
        tags=["wiki"],
        sources=[],
        revision=revision,
        body=body,
    )


# --- C1309: PyYAML constructor ValueError becomes UnsafeWikiPage ------------


def test_invalid_yaml_scalar_is_reported_as_unsafe_page() -> None:
    text = (
        "---\n"
        "title: X\n"
        "created: 2026-02-30\n"
        "updated: 2026-07-24\n"
        "tags: []\n"
        "sources: []\n"
        "revision: 1\n"
        "---\n"
        "Body.\n"
    )
    with pytest.raises(UnsafeWikiPage, match="invalid Wiki YAML frontmatter"):
        parse_page(text, "concepts/demo.md")


# --- C1310: NFC canonical paths and case-fold unique targets ---------------


def test_non_nfc_logical_page_is_rejected() -> None:
    nfd_path = unicodedata.normalize("NFD", "concepts/Ångström.md")
    assert not unicodedata.is_normalized("NFC", nfd_path)
    with pytest.raises(UnsafeWikiPath):
        validate_logical_page(nfd_path)


def test_prepare_rejects_case_colliding_pages(tmp_path: Path) -> None:
    layout = ensure_wiki(tmp_path)
    with pytest.raises(ValueError, match="case-colliding"):
        WikiTransaction.prepare(
            layout=layout,
            changes=[
                PageChange(
                    page=_page("concepts/Foo.md", revision=1, body="Upper.\n"),
                    expected_revision=None,
                ),
                PageChange(
                    page=_page("concepts/foo.md", revision=1, body="Lower.\n"),
                    expected_revision=None,
                ),
            ],
            expected_global_revision=0,
            index_bytes=_INDEX,
            log_bytes=_LOG,
        )


# --- C1311: root-relative links with title or angle brackets ---------------


@pytest.mark.parametrize(
    "link",
    [
        '[文档](/docs/intro "说明")',
        "[文档](/docs/intro '说明')",
        "[文档](/docs/intro (说明))",
        "[文档](</docs/intro>)",
        "[文档](</docs/intro> '说明')",
    ],
)
def test_root_relative_markdown_link_with_title_is_allowed(link: str) -> None:
    body = f"See {link} here.\n"
    rendered = render_page(_page("concepts/demo.md", revision=1, body=body))
    assert link in parse_page(rendered, "concepts/demo.md").body


def test_plain_root_relative_link_stays_allowed() -> None:
    assert "[文档](/docs/intro)" in render_page(
        _page("concepts/demo.md", revision=1, body="See [文档](/docs/intro) here.\n")
    )


# --- C2119: URL credentials after ')' ------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "https://user:p)ass@example.com/path",
        "https://example.com/?a=1)&api_key=supersecret123456",
        "[docs](https://example.com/?a=1)&api_key=supersecret123456)",
    ],
)
def test_credentials_after_parenthesis_are_rejected(url: str) -> None:
    body = f"Visit {url} for details.\n"
    with pytest.raises(UnsafeWikiPage):
        render_page(_page("concepts/demo.md", revision=1, body=body))


def test_plain_url_without_credentials_is_still_allowed() -> None:
    body = "Visit (https://example.com/docs) for details.\n"
    assert render_page(_page("concepts/demo.md", revision=1, body=body))


# --- C1316: unjournalable special-file bases fail before a journal exists --


def test_prepare_rejects_loose_revision_bytes_before_journal(tmp_path: Path) -> None:
    layout = ensure_wiki(tmp_path)
    layout.revision.write_bytes(b"0\n\n")

    with pytest.raises(WikiConflictError, match="revision"):
        WikiTransaction.prepare(
            layout=layout,
            changes=[
                PageChange(
                    page=_page("concepts/demo.md", revision=1, body="Body.\n"),
                    expected_revision=None,
                )
            ],
            expected_global_revision=0,
            index_bytes=_INDEX,
            log_bytes=_LOG,
        )
    assert list((layout.metadata / "journal").iterdir()) == []


def test_prepare_rejects_non_utf8_index_before_journal(tmp_path: Path) -> None:
    layout = ensure_wiki(tmp_path)
    layout.index.write_bytes(b"\xff\xfe not utf-8")

    with pytest.raises(WikiConflictError, match="index.md"):
        WikiTransaction.prepare(
            layout=layout,
            changes=[
                PageChange(
                    page=_page("concepts/demo.md", revision=1, body="Body.\n"),
                    expected_revision=None,
                )
            ],
            expected_global_revision=0,
            index_bytes=_INDEX,
            log_bytes=_LOG,
        )
    assert list((layout.metadata / "journal").iterdir()) == []


# --- C1317: recovery keeps the highest required reindex revision -----------


def test_recovery_keeps_higher_accumulated_reindex_revision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    layout = ensure_wiki(tmp_path)
    first = WikiTransaction.prepare(
        layout=layout,
        changes=[
            PageChange(
                page=_page("concepts/demo.md", revision=1, body="First.\n"),
                expected_revision=None,
            )
        ],
        expected_global_revision=0,
        index_bytes=_INDEX,
        log_bytes=_LOG,
    )
    assert first.commit() == 1
    marker = layout.metadata / "search.invalid"
    assert json.loads(marker.read_text(encoding="utf-8"))["revision"] == 1

    def fail_mark(_journal: object) -> None:
        raise OSError("marker temporarily unavailable")

    monkeypatch.setattr(transaction_module, "_mark_reindex_required", fail_mark)
    second = WikiTransaction.prepare(
        layout=layout,
        changes=[
            PageChange(
                page=_page("concepts/second.md", revision=1, body="Second.\n"),
                expected_revision=None,
            )
        ],
        expected_global_revision=1,
        index_bytes=_INDEX,
        log_bytes=_LOG,
    )
    assert second.commit() == 2
    assert json.loads(marker.read_text(encoding="utf-8"))["revision"] == 1

    recovered = recover_transactions(layout)
    assert recovered.needs_reindex is True
    assert recovered.required_reindex_revision == 2
    assert recovered.post_commit_cleanup_pending == 1


# --- C2120: symlinked category directory cannot escape the Wiki root -------


def test_symlinked_category_cannot_reach_outside_file(tmp_path: Path) -> None:
    layout = ensure_wiki(tmp_path / "wiki")
    outside = tmp_path / "outside"
    outside.mkdir()
    victim = outside / "victim.md"
    victim.write_text(
        render_page(_page("concepts/victim.md", revision=1, body="Outside.\n")),
        encoding="utf-8",
    )
    concepts = layout.root / "concepts"
    concepts.rmdir()
    concepts.symlink_to(outside, target_is_directory=True)

    with pytest.raises(ValueError, match="symlink|outside"):
        WikiTransaction.prepare(
            layout=layout,
            changes=[],
            deletions=[PageDeletion(logical_path="concepts/victim.md", expected_revision=1)],
            expected_global_revision=0,
            index_bytes=_INDEX,
            log_bytes=_LOG,
        )
    assert victim.exists()


def test_durable_remove_rejects_symlinked_parent(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    victim = outside / "victim.md"
    victim.write_text("Outside.\n", encoding="utf-8")
    linked_dir = tmp_path / "linked"
    linked_dir.symlink_to(outside, target_is_directory=True)

    with pytest.raises(ValueError, match="real directory"):
        transaction_module._durable_remove(linked_dir / "victim.md")
    assert victim.exists()
