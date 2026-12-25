"""OCR fix pkg_012: trailing blank lines + preview only highlights what it shows."""

from __future__ import annotations

from kimo_cli.tools.display import DiffDisplayBlock
from kimo_cli.utils.diff import _build_diff_blocks_sync as build_diff_blocks
from kimo_cli.utils.rich.diff_render import (
    DiffLineKind,
    collect_diff_hunks,
    render_diff_preview,
)


def _changes(hunks):
    return [(dl.kind, dl.code) for hunk in hunks for dl in hunk if dl.kind != DiffLineKind.CONTEXT]


def test_trailing_blank_line_append_is_not_an_empty_diff() -> None:
    blocks = build_diff_blocks("a.txt", "a\n", "a\n\n")
    hunks, added, removed = collect_diff_hunks(blocks)

    assert hunks, "appending a blank line at EOF must produce a hunk"
    assert (added, removed) == (1, 0)
    assert _changes(hunks) == [(DiffLineKind.ADD, "")]


def test_blank_line_after_context_lines_round_trips() -> None:
    blocks = [
        DiffDisplayBlock(
            path="a.txt",
            old_text="x\ny\nz\n",
            new_text="x\ny\nz\n\n",
            old_start=1,
            new_start=1,
        )
    ]
    hunks, added, removed = collect_diff_hunks(blocks)

    assert (added, removed) == (1, 0)
    assert _changes(hunks) == [(DiffLineKind.ADD, "")]


def test_preview_only_highlights_what_it_renders(monkeypatch) -> None:
    """A big diff must not be fully highlighted just to show max_lines lines."""
    from kimo_cli.utils.rich import diff_render

    highlighted: list[str] = []
    original = diff_render._highlight

    def counting_highlight(highlighter, code):  # noqa: ANN001
        highlighted.append(code)
        return original(highlighter, code)

    monkeypatch.setattr(diff_render, "_highlight", counting_highlight)

    old_text = "\n".join(f"old line {i}" for i in range(200))
    new_text = "\n".join(f"new line {i}" for i in range(200))
    blocks = [
        DiffDisplayBlock(
            path="big.py",
            old_text=old_text,
            new_text=new_text,
            old_start=1,
            new_start=1,
        )
    ]
    hunks, added, removed = collect_diff_hunks(blocks)
    render_diff_preview("big.py", hunks, added, removed, max_lines=6)

    # At most max_lines rows per side are highlighted for inline pairing (the
    # six rendered deletes pair with the first six adds), never all 400.
    candidates = {f"old line {i}" for i in range(6)} | {f"new line {i}" for i in range(6)}
    assert 0 < len(highlighted) <= 12
    assert set(highlighted) <= candidates
