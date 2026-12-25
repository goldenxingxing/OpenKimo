"""Regression tests for OCR pkg_046: inline markdown images stayed in reading order.

An image token is self-closing. It used to be rendered on the spot, which put
its placeholder ahead of the enclosing paragraph's own text and outside the
table cell that owns it.
"""

from __future__ import annotations

from io import StringIO

from rich.console import Console

from kimo_cli.utils.rich.markdown import Markdown


def _render(markup: str, width: int = 60) -> str:
    console = Console(file=StringIO(), width=width, force_terminal=False, color_system=None)
    console.print(Markdown(markup))
    return console.file.getvalue()


def test_inline_image_stays_between_the_paragraph_text() -> None:
    rendered = _render("Before ![alt](u) after").strip()
    assert rendered.startswith("Before ")
    assert "🌆 alt" in rendered
    assert rendered.index("Before") < rendered.index("🌆 alt") < rendered.index("after")


def test_inline_image_stays_inside_its_table_cell() -> None:
    rendered = _render("| x ![alt](u.png) y | z |\n|---|---|\n| 1 | 2 |")
    lines = rendered.splitlines()
    # The placeholder is on a table row, not emitted before the table.
    assert lines[0].startswith("┌")
    row = next(line for line in lines if "🌆 alt" in line)
    assert "x 🌆 alt" in row
    assert row.index("x") < row.index("🌆 alt") < row.index("y")
    assert "z" in row


def test_inline_image_in_heading_and_list_item_keeps_its_place() -> None:
    heading = _render("# Head ![a](u) end").strip()
    assert heading.index("Head") < heading.index("🌆 a") < heading.index("end")

    item = _render("- item ![a](u) end\n- two").strip().splitlines()
    assert item[0].index("item") < item[0].index("🌆 a") < item[0].index("end")
    assert item[1].startswith("• two")
