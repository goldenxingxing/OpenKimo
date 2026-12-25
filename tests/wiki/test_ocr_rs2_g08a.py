from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from kimo_cli.wiki import initialize
from kimo_cli.wiki.manager import WikiManager, _parse_valid_pages
from kimo_cli.wiki.models import UnsafeWikiPage, WikiPage
from kimo_cli.wiki.schema import parse_page, render_page
from kimo_cli.wiki.search import WikiSearchIndex, bounded_markdown_search


def _page(
    title: str, tags: list[str] | None = None, body: str = "Body text for the page."
) -> WikiPage:
    now = datetime.fromisoformat("2026-07-24T12:00:00+08:00")
    return WikiPage(
        logical_path="concepts/casefold-check.md",
        title=title,
        created=now,
        updated=now,
        tags=tags if tags is not None else ["plain"],
        revision=1,
        body=body,
    )


# --- V135: _copy_template_exclusive must not leave partial files behind ---


def test_template_missing_leaves_no_destination(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    destination = tmp_path / "manifest.json"

    def _fail(name: str) -> bytes:
        raise OSError("missing template")

    monkeypatch.setattr(initialize, "_template_bytes", _fail)
    with pytest.raises(OSError, match="missing template"):
        initialize._copy_template_exclusive("manifest.json", destination, tmp_path)
    assert not destination.exists()


def test_partial_template_write_is_cleaned_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    destination = tmp_path / "manifest.json"
    real_open = Path.open

    class _FailingWriter:
        def __init__(self, wrapped: Any) -> None:
            self._wrapped = wrapped

        def __enter__(self) -> _FailingWriter:
            self._wrapped.__enter__()
            return self

        def __exit__(self, *args: object) -> Any:
            return self._wrapped.__exit__(*args)

        def write(self, data: bytes) -> int:
            self._wrapped.write(data[:5])
            raise OSError("disk full")

    def _open(self: Path, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        handle = real_open(self, mode, *args, **kwargs)
        if self == destination and "b" in mode:
            return _FailingWriter(handle)
        return handle

    monkeypatch.setattr(Path, "open", _open)
    with pytest.raises(OSError, match="disk full"):
        initialize._copy_template_exclusive("manifest.json", destination, tmp_path)
    assert not destination.exists()

    monkeypatch.setattr(Path, "open", real_open)
    layout = initialize.ensure_wiki(tmp_path)
    assert (layout.metadata / "manifest.json").is_file()


def test_template_exclusive_existing_and_race_preserved(tmp_path: Path) -> None:
    destination = tmp_path / "index.md"
    destination.write_text("user content", encoding="utf-8")
    initialize._copy_template_exclusive("index.md", destination, tmp_path)
    assert destination.read_text(encoding="utf-8") == "user content"


# --- V144: deeply nested YAML frontmatter must raise UnsafeWikiPage, not RecursionError ---


def _deep_frontmatter_text(depth: int = 1500) -> str:
    return f"---\ntitle: {'[' * depth}{']' * depth}\n---\nBody text.\n"


def test_deeply_nested_frontmatter_raises_unsafe_wiki_page() -> None:
    with pytest.raises(UnsafeWikiPage):
        parse_page(_deep_frontmatter_text(), "concepts/deep.md")


def test_deeply_nested_frontmatter_does_not_crash_manager(tmp_path: Path) -> None:
    manager = WikiManager(tmp_path)
    try:
        layout = manager.ensure()
        good = _page("Healthy page")
        (layout.root / good.logical_path).write_text(render_page(good), encoding="utf-8")
        bad_path = layout.root / "concepts/deep.md"
        bad_path.write_text(_deep_frontmatter_text(), encoding="utf-8")

        assert _parse_valid_pages({"concepts/deep.md": bad_path.read_text(encoding="utf-8")}) == ()
        listing = manager.list_pages()
        listed_paths = {item.logical_path for item in listing.pages}
        assert good.logical_path in listed_paths
    finally:
        manager.close()


# --- V145: frontmatter delimiters must only be recognized at column 0 ---


@pytest.mark.parametrize(
    "title,tags",
    [
        ("a\n---\nb", ["plain"]),
        ("Plain title", ["a\n---\nb"]),
    ],
)
def test_multiline_frontmatter_values_round_trip(title: str, tags: list[str]) -> None:
    page = _page(title, tags)
    text = render_page(page)
    parsed = parse_page(text, page.logical_path)
    assert parsed.title == title
    assert parsed.tags == tags


def test_indented_delimiters_are_not_treated_as_frontmatter_markers() -> None:
    page = _page("Title")
    text = render_page(page)
    indented_open = "  " + text
    with pytest.raises(UnsafeWikiPage, match="YAML frontmatter"):
        parse_page(indented_open, page.logical_path)

    indented_close = text.replace("\n---\n", "\n  ---\n", 1)
    with pytest.raises(UnsafeWikiPage, match="closing delimiter"):
        parse_page(indented_close, page.logical_path)

    crlf = text.replace("\n", "\r\n")
    assert parse_page(crlf, page.logical_path).title == page.title


# --- V148: SQL LIKE searches must use Unicode casefold consistently ---


def test_like_search_matches_non_ascii_casefold(tmp_path: Path) -> None:
    page = _page("CAFÉ Straße guide", ["Überblick"], body="Topic about CAFÉ culture.")
    with WikiSearchIndex.open(tmp_path / "search.sqlite3", wal=False) as index:
        index.rebuild([page])
        # Non-ASCII case-insensitive LIKE across title/body/tags
        assert index._like_search("café", 10)
        assert index._like_search("STRASSE", 10)
        assert index._like_search("über", 10)
        assert {r.logical_path for r in index.search("strasse", 10)} == {page.logical_path}
        assert {r.logical_path for r in index.search("CAFÉ", 10)} == {page.logical_path}


def test_title_tag_search_matches_non_ascii_casefold(tmp_path: Path) -> None:
    page = _page("Étude CAFÉ", ["Ça"], body="Short title tag test body.")
    with WikiSearchIndex.open(tmp_path / "search.sqlite3", wal=False) as index:
        index.rebuild([page])
        # len("ç") == 1 < 3 goes through _title_tag_search; FTS returns nothing.
        results = index.search("ç", 10)
        assert {r.logical_path for r in results} == {page.logical_path}
        assert {r.logical_path for r in bounded_markdown_search([page], "ÇA", 10)} == {
            page.logical_path
        }
