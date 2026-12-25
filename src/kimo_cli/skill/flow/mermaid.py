from __future__ import annotations

import re
from dataclasses import dataclass

from . import (
    Flow,
    FlowEdge,
    FlowNode,
    FlowNodeKind,
    FlowParseError,
    validate_flow,
)


@dataclass(frozen=True, slots=True)
class _NodeSpec:
    node_id: str
    label: str | None


@dataclass(slots=True)
class _NodeDef:
    node: FlowNode
    explicit: bool


# Node ids may contain hyphens, but the id must not swallow the hyphens of an
# adjacent connector: in `A-->B` the source id is `A`, not `A--`.
_NODE_ID_RE = re.compile(r"[A-Za-z0-9_](?:[A-Za-z0-9_-]*[A-Za-z0-9_])?")
# A header is the whole statement: keyword plus optional direction. Matching
# only `^(flowchart|graph)\b` would also match node statements such as
# `graph[BEGIN] --> END` and silently drop them.
_HEADER_RE = re.compile(
    r"^(?:flowchart|graph)(?:\s+(?:TB|TD|BT|RL|LR))?\s*;?\s*$",
    re.IGNORECASE,
)

_SHAPES = {
    "[": "]",
    "(": ")",
    "{": "}",
}
_EDGE_LABEL_RE = re.compile(r"--\s*([^>-][^>]*)\s*-->")
_ARROW_RE = re.compile(r"[-.=]+>")
# `:::class` shorthand attached to a node token (consumed after the node's
# closing shape delimiter, never inside its label).
_STYLE_CLASS_RE = re.compile(r":::[A-Za-z0-9_-]+")


def parse_mermaid_flowchart(text: str) -> Flow:
    nodes: dict[str, _NodeDef] = {}
    outgoing: dict[str, list[FlowEdge]] = {}

    for line_no, raw_line in enumerate(text.splitlines(), start=1):
        line = _strip_comment(raw_line).strip()
        # `;` is an optional statement terminator in Mermaid.
        while line.endswith(";"):
            line = line[:-1].rstrip()
        if not line:
            continue
        if _HEADER_RE.match(line):
            continue
        if _is_style_line(line):
            continue

        # Malformed tokens, labels and edges raise FlowParseError instead of
        # being dropped or degraded into a partial graph that still validates.
        src_spec, idx = _parse_node_token(line, 0, line_no)
        chain = _parse_edge_chain(line, idx, line_no)
        if not chain:
            _add_node(nodes, src_spec, line_no)
            continue

        src_node = _add_node(nodes, src_spec, line_no)
        previous = src_node
        for label, dst_spec in chain:
            dst_node = _add_node(nodes, dst_spec, line_no)
            flow_edge = FlowEdge(src=previous.id, dst=dst_node.id, label=label)
            outgoing.setdefault(flow_edge.src, []).append(flow_edge)
            outgoing.setdefault(flow_edge.dst, [])
            previous = dst_node

    flow_nodes = {node_id: node_def.node for node_id, node_def in nodes.items()}
    for node_id in flow_nodes:
        outgoing.setdefault(node_id, [])

    flow_nodes = _infer_decision_nodes(flow_nodes, outgoing)
    begin_id, end_id = validate_flow(flow_nodes, outgoing)
    return Flow(nodes=flow_nodes, outgoing=outgoing, begin_id=begin_id, end_id=end_id)


def _parse_edge_chain(line: str, idx: int, line_no: int) -> list[tuple[str | None, _NodeSpec]]:
    """Parse the connector/node segments following a source node token.

    Chained edges (`A --> B --> C`) are parsed segment by segment; each pair of
    adjacent nodes becomes one edge. Anything after the node token that is not
    a connector (or trailing garbage after the last node) is an error: dropping
    it silently would lose edges from the workflow graph.
    """
    chain: list[tuple[str | None, _NodeSpec]] = []
    pos = _skip_ws(line, idx)
    while pos < len(line):
        label: str | None = None
        # Locate the connector right after the previous node token (which is
        # already outside any label, quotes or brackets). Never search from the
        # end of the line: a destination label such as `B["count > 0"]` or
        # `B[a > b]` contains `>` and would be mistaken for the arrow.
        arrow_match = _ARROW_RE.match(line, pos)
        if arrow_match is not None:
            dst_start = arrow_match.end()
        else:
            edge_match = _EDGE_LABEL_RE.match(line, pos)
            if edge_match is not None:
                label = edge_match.group(1).strip() or None
                dst_start = edge_match.end()
            elif line.startswith("---", pos):
                dst_start = pos + 3
            else:
                raise FlowParseError(_line_error(line_no, "Expected an edge connector"))

        dst_start = _skip_ws(line, dst_start)
        if dst_start < len(line) and line[dst_start] == "|":
            pipe_end = line.find("|", dst_start + 1)
            if pipe_end == -1:
                raise FlowParseError(_line_error(line_no, "Unclosed edge label"))
            label = line[dst_start + 1 : pipe_end].strip() or None
            dst_start = _skip_ws(line, pipe_end + 1)

        dst_spec, pos = _parse_node_token(line, dst_start, line_no)
        chain.append((label, dst_spec))
        pos = _skip_ws(line, pos)
    return chain


def _parse_node_token(line: str, idx: int, line_no: int) -> tuple[_NodeSpec, int]:
    match = _NODE_ID_RE.match(line, idx)
    if not match:
        raise FlowParseError(_line_error(line_no, "Expected node id"))
    node_id = match.group(0)
    idx = match.end()

    label: str | None = None
    if idx < len(line) and line[idx] in _SHAPES:
        close_char = _SHAPES[line[idx]]
        idx += 1
        label, idx = _parse_label(line, idx, close_char, line_no)

    # Consume an optional `:::class` shorthand here — outside any label —
    # instead of stripping it from the whole line, which would also delete
    # literal `:::` text inside node labels.
    style_match = _STYLE_CLASS_RE.match(line, idx)
    if style_match is not None:
        idx = style_match.end()

    return _NodeSpec(node_id=node_id, label=label), idx


def _parse_label(line: str, idx: int, close_char: str, line_no: int) -> tuple[str, int]:
    if idx >= len(line):
        raise FlowParseError(_line_error(line_no, "Expected node label"))
    if close_char == ")" and line[idx] == "[":
        label, idx = _parse_label(line, idx + 1, "]", line_no)
        while idx < len(line) and line[idx].isspace():
            idx += 1
        if idx >= len(line) or line[idx] != ")":
            raise FlowParseError(_line_error(line_no, "Unclosed node label"))
        return label, idx + 1
    if line[idx] == '"':
        idx += 1
        buf: list[str] = []
        while idx < len(line):
            ch = line[idx]
            if ch == '"':
                idx += 1
                while idx < len(line) and line[idx].isspace():
                    idx += 1
                if idx >= len(line) or line[idx] != close_char:
                    raise FlowParseError(_line_error(line_no, "Unclosed node label"))
                return "".join(buf), idx + 1
            if ch == "\\" and idx + 1 < len(line):
                buf.append(line[idx + 1])
                idx += 2
                continue
            buf.append(ch)
            idx += 1
        raise FlowParseError(_line_error(line_no, "Unclosed quoted label"))

    end = line.find(close_char, idx)
    if end == -1:
        raise FlowParseError(_line_error(line_no, "Unclosed node label"))
    label = line[idx:end].strip()
    if not label:
        raise FlowParseError(_line_error(line_no, "Node label cannot be empty"))
    return label, end + 1


def _skip_ws(line: str, idx: int) -> int:
    while idx < len(line) and line[idx].isspace():
        idx += 1
    return idx


def _add_node(nodes: dict[str, _NodeDef], spec: _NodeSpec, line_no: int) -> FlowNode:
    label = spec.label if spec.label is not None else spec.node_id
    label_norm = label.strip().lower()
    if not label:
        raise FlowParseError(_line_error(line_no, "Node label cannot be empty"))

    kind: FlowNodeKind = "task"
    if label_norm == "begin":
        kind = "begin"
    elif label_norm == "end":
        kind = "end"

    node = FlowNode(id=spec.node_id, label=label, kind=kind)
    explicit = spec.label is not None

    existing = nodes.get(spec.node_id)
    if existing is None:
        nodes[spec.node_id] = _NodeDef(node=node, explicit=explicit)
        return node

    if existing.node == node:
        return existing.node

    if not explicit and existing.explicit:
        return existing.node

    if explicit and not existing.explicit:
        nodes[spec.node_id] = _NodeDef(node=node, explicit=True)
        return node

    raise FlowParseError(_line_error(line_no, f'Conflicting definition for node "{spec.node_id}"'))


def _line_error(line_no: int, message: str) -> str:
    return f"Line {line_no}: {message}"


def _strip_comment(line: str) -> str:
    """Cut a Mermaid `%%` comment, ignoring `%%` inside double-quoted labels."""
    if "%%" not in line:
        return line
    in_quote = False
    idx = 0
    while idx < len(line):
        ch = line[idx]
        if ch == '"':
            in_quote = not in_quote
            idx += 1
            continue
        if in_quote and ch == "\\" and idx + 1 < len(line):
            idx += 2
            continue
        if not in_quote and line.startswith("%%", idx):
            return line[:idx]
        idx += 1
    return line


def _is_style_line(line: str) -> bool:
    lowered = line.lower()
    if lowered in ("end",):
        return True
    return lowered.startswith(
        (
            "classdef ",
            "class ",
            "style ",
            "linkstyle ",
            "click ",
            "subgraph ",
            "direction ",
        )
    )


def _infer_decision_nodes(
    nodes: dict[str, FlowNode],
    outgoing: dict[str, list[FlowEdge]],
) -> dict[str, FlowNode]:
    updated: dict[str, FlowNode] = {}
    for node_id, node in nodes.items():
        kind = node.kind
        if kind == "task" and len(outgoing.get(node_id, [])) > 1:
            kind = "decision"
        if kind != node.kind:
            updated[node_id] = FlowNode(id=node.id, label=node.label, kind=kind)
        else:
            updated[node_id] = node
    return updated
