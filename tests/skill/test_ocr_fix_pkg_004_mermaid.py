"""Regression tests for OCR pkg_004: mermaid flowchart parser fixes.

Covers C0914 (header detection), C0915 (chained edges / trailing garbage),
C0916 (`%%` inside quoted labels), C0917 (`:::class` inside labels),
C2010 (ids swallowing connector hyphens) and C2011 (silent partial parses).
"""

from __future__ import annotations

import pytest

from kimo_cli.skill.flow import FlowParseError
from kimo_cli.skill.flow.mermaid import parse_mermaid_flowchart


def _edges(flow) -> set[tuple[str, str]]:
    return {(e.src, e.dst) for edges in flow.outgoing.values() for e in edges}


# --- C0914: statements starting with `graph`/`flowchart` are not headers ---


def test_statement_starting_with_graph_is_not_skipped_as_header() -> None:
    flow = parse_mermaid_flowchart(
        "\n".join(
            [
                "graph TD",
                "graph[BEGIN] --> B[Work]",
                "B --> END",
            ]
        )
    )
    assert flow.begin_id == "graph"
    assert flow.end_id == "END"
    assert flow.nodes["graph"].label == "BEGIN"
    assert ("graph", "B") in _edges(flow)


def test_statement_starting_with_flowchart_is_not_skipped_as_header() -> None:
    flow = parse_mermaid_flowchart(
        "\n".join(
            [
                "graph LR",
                "BEGIN --> flowchart",
                "flowchart --> END",
            ]
        )
    )
    assert flow.begin_id == "BEGIN"
    assert flow.end_id == "END"
    assert ("flowchart", "END") in _edges(flow)


def test_header_with_direction_is_still_a_header() -> None:
    flow = parse_mermaid_flowchart("graph LR;\nBEGIN --> END")
    assert flow.begin_id == "BEGIN"
    assert "LR" not in flow.nodes


# --- C2010: compact edges must not swallow the connector hyphens ---


def test_compact_edge_without_spaces() -> None:
    flow = parse_mermaid_flowchart("flowchart TD\nBEGIN-->END")
    assert flow.begin_id == "BEGIN"
    assert flow.end_id == "END"
    assert _edges(flow) == {("BEGIN", "END")}


def test_compact_chain_without_spaces() -> None:
    flow = parse_mermaid_flowchart(
        "\n".join(
            [
                "flowchart TD",
                "BEGIN-->A[One]",
                "A-->END",
            ]
        )
    )
    assert set(flow.nodes) == {"BEGIN", "A", "END"}
    assert _edges(flow) == {("BEGIN", "A"), ("A", "END")}


def test_hyphenated_node_id_still_works() -> None:
    flow = parse_mermaid_flowchart(
        "\n".join(
            [
                "flowchart TD",
                "BEGIN --> my-node",
                "my-node --> END",
            ]
        )
    )
    assert "my-node" in flow.nodes
    assert ("BEGIN", "my-node") in _edges(flow)


def test_plain_link_with_dashes() -> None:
    flow = parse_mermaid_flowchart(
        "\n".join(
            [
                "flowchart TD",
                "BEGIN --> A",
                "A --- B",
                "B --> END",
            ]
        )
    )
    assert ("A", "B") in _edges(flow)


# --- C0915: chained edges are kept, trailing garbage raises ---


def test_chained_edges_are_all_recorded() -> None:
    flow = parse_mermaid_flowchart(
        "\n".join(
            [
                "flowchart TD",
                "A([BEGIN]) --> B[Work] --> C[Next]",
                "C --> END([END])",
            ]
        )
    )
    assert ("A", "B") in _edges(flow)
    assert ("B", "C") in _edges(flow)
    assert ("C", "END") in _edges(flow)


def test_trailing_garbage_after_edge_raises() -> None:
    with pytest.raises(FlowParseError):
        parse_mermaid_flowchart("flowchart TD\nBEGIN --> END extra")


def test_edge_without_destination_raises() -> None:
    with pytest.raises(FlowParseError):
        parse_mermaid_flowchart("flowchart TD\nBEGIN -->")


# --- C0916: `%%` inside quoted labels is not a comment ---


def test_double_percent_inside_quoted_label_is_preserved() -> None:
    flow = parse_mermaid_flowchart(
        "\n".join(
            [
                "flowchart TD",
                'BEGIN --> A["100%% complete"]',
                "A --> END",
            ]
        )
    )
    assert flow.nodes["A"].label == "100%% complete"
    assert flow.end_id == "END"


def test_trailing_comment_outside_quotes_is_still_stripped() -> None:
    flow = parse_mermaid_flowchart(
        "\n".join(
            [
                "flowchart TD %% a comment",
                "BEGIN --> END %% another",
            ]
        )
    )
    assert _edges(flow) == {("BEGIN", "END")}


# --- C0917: `:::class` inside labels is preserved, shorthand outside is consumed ---


def test_style_text_inside_quoted_label_is_preserved() -> None:
    flow = parse_mermaid_flowchart(
        "\n".join(
            [
                "flowchart TD",
                'BEGIN --> B["status:::ok"]',
                "B --> END",
            ]
        )
    )
    assert flow.nodes["B"].label == "status:::ok"


def test_admonition_marker_in_label_is_preserved() -> None:
    flow = parse_mermaid_flowchart(
        "\n".join(
            [
                "flowchart TD",
                'BEGIN --> B["Summarize :::note carefully"]',
                "B --> END",
            ]
        )
    )
    assert flow.nodes["B"].label == "Summarize :::note carefully"


def test_style_shorthand_outside_labels_is_consumed() -> None:
    flow = parse_mermaid_flowchart(
        "\n".join(
            [
                "flowchart TD",
                "BEGIN:::start --> A[Work]:::big",
                "A --> END:::done",
            ]
        )
    )
    assert set(flow.nodes) == {"BEGIN", "A", "END"}
    assert flow.nodes["A"].label == "Work"
    assert _edges(flow) == {("BEGIN", "A"), ("A", "END")}


# --- C2011: malformed input raises instead of producing a partial graph ---


def test_unclosed_destination_label_raises() -> None:
    with pytest.raises(FlowParseError):
        parse_mermaid_flowchart(
            "\n".join(
                [
                    "flowchart TD",
                    "A([BEGIN]) --> B[Unclosed",
                    "A --> END",
                ]
            )
        )


def test_unclosed_standalone_node_line_raises() -> None:
    with pytest.raises(FlowParseError):
        parse_mermaid_flowchart("flowchart TD\nB[Unclosed")


def test_unrecognized_line_raises() -> None:
    with pytest.raises(FlowParseError):
        parse_mermaid_flowchart(
            "\n".join(
                [
                    "flowchart TD",
                    "BEGIN --> END",
                    "this is not a statement",
                ]
            )
        )
