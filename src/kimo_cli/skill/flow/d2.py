from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass

from . import (
    Flow,
    FlowEdge,
    FlowNode,
    FlowNodeKind,
    FlowParseError,
    validate_flow,
)

_NODE_ID_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_./-]*")
_BLOCK_TAG_RE = re.compile(r"^\|md$")
_PROPERTY_SEGMENTS = {
    "shape",
    "style",
    "label",
    "link",
    "icon",
    "near",
    "width",
    "height",
    "direction",
    "grid-rows",
    "grid-columns",
    "grid-gap",
    "font-size",
    "font-family",
    "font-color",
    "stroke",
    "fill",
    "opacity",
    "padding",
    "border-radius",
    "shadow",
    "sketch",
    "animated",
    "multiple",
    "constraint",
    "tooltip",
}


@dataclass(frozen=True, slots=True)
class _NodeDef:
    node: FlowNode
    explicit: bool


def parse_d2_flowchart(text: str) -> Flow:
    # Normalize D2 markdown blocks into quoted labels so the parser can stay line-based.
    text = _normalize_markdown_blocks(text)
    nodes: dict[str, _NodeDef] = {}
    outgoing: dict[str, list[FlowEdge]] = {}

    for line_no, statement in _iter_top_level_statements(text):
        if _has_unquoted_token(statement, "->"):
            _parse_edge_statement(statement, line_no, nodes, outgoing)
        else:
            _parse_node_statement(statement, line_no, nodes)

    flow_nodes = {node_id: node_def.node for node_id, node_def in nodes.items()}
    for node_id in flow_nodes:
        outgoing.setdefault(node_id, [])

    flow_nodes = _infer_decision_nodes(flow_nodes, outgoing)
    begin_id, end_id = validate_flow(flow_nodes, outgoing)
    return Flow(nodes=flow_nodes, outgoing=outgoing, begin_id=begin_id, end_id=end_id)


def _normalize_markdown_blocks(text: str) -> str:
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.split("\n")
    out_lines: list[str] = []
    i = 0
    line_no = 1
    open_quote: str | None = None

    while i < len(lines):
        line = lines[i]
        if open_quote is not None:
            # Inside a multi-line quoted label: never a markdown block starter.
            out_lines.append(line)
            open_quote = _quote_state_after(line, open_quote)
            i += 1
            line_no += 1
            continue

        code_line = _strip_unquoted_comment(line)
        # Comment-only lines are documentation, not `: |md` block starters.
        if not code_line.strip() or code_line.lstrip().startswith("#"):
            out_lines.append(line)
            i += 1
            line_no += 1
            continue

        prefix, suffix = _split_unquoted_once(code_line, ":")
        if suffix is None:
            out_lines.append(line)
            open_quote = _quote_state_after(line, None)
            i += 1
            line_no += 1
            continue

        suffix_clean = _strip_unquoted_comment(suffix).strip()
        # Only treat `: |md` as a markdown block starter.
        if not _BLOCK_TAG_RE.fullmatch(suffix_clean):
            out_lines.append(line)
            open_quote = _quote_state_after(line, None)
            i += 1
            line_no += 1
            continue

        start_line = line_no
        block_lines: list[str] = []
        i += 1
        line_no += 1
        while i < len(lines):
            block_line = lines[i]
            if block_line.strip() == "|":
                break
            block_lines.append(block_line)
            i += 1
            line_no += 1
        if i >= len(lines):
            raise FlowParseError(_line_error(start_line, "Unclosed markdown block"))

        # Convert the block into a multiline quoted string label.
        dedented = _dedent_block(block_lines)
        if dedented:
            escaped = [_escape_quoted_line(line) for line in dedented]
            out_lines.append(f'{prefix}: "{escaped[0]}')
            for line in escaped[1:]:
                out_lines.append(line)
            out_lines[-1] = f'{out_lines[-1]}"'
            out_lines.extend(["", ""])
        else:
            out_lines.append(f'{prefix}: ""')
            out_lines.append("")

        i += 1
        line_no += 1

    return "\n".join(out_lines)


def _at_quote_boundary(prev: str) -> bool:
    """Whether a quote after ``prev`` may open a quoted string.

    An apostrophe inside an unquoted label (``user's input``) follows a word
    character and is plain text, not a string delimiter.
    """
    return not (prev.isalnum() or prev in "_-")


def _quote_state_after(line: str, state: str | None) -> str | None:
    """Return the quote character left open at the end of one physical line."""
    escape = False
    prev = ""
    for ch in line:
        if state is not None:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == state:
                state = None
            prev = ch
            continue
        if ch == "#":
            break
        if ch in {"'", '"'} and _at_quote_boundary(prev):
            state = ch
        prev = ch
    return state


def _strip_unquoted_comment(text: str) -> str:
    in_single = False
    in_double = False
    escape = False
    prev = ""
    for idx, ch in enumerate(text):
        if escape:
            escape = False
            prev = ch
            continue
        if ch == "\\" and (in_single or in_double):
            escape = True
            prev = ch
            continue
        if ch == "'" and not in_double:
            if in_single or _at_quote_boundary(prev):
                in_single = not in_single
            prev = ch
            continue
        if ch == '"' and not in_single:
            if in_double or _at_quote_boundary(prev):
                in_double = not in_double
            prev = ch
            continue
        if ch == "#" and not in_single and not in_double:
            return text[:idx]
        prev = ch
    return text


def _dedent_block(lines: list[str]) -> list[str]:
    indent: int | None = None
    for line in lines:
        if not line.strip():
            continue
        stripped = line.lstrip(" \t")
        lead = len(line) - len(stripped)
        if indent is None or lead < indent:
            indent = lead
    if indent is None:
        return ["" for _ in lines]
    return [line[indent:] if len(line) >= indent else "" for line in lines]


def _escape_quoted_line(line: str) -> str:
    return line.replace("\\", "\\\\").replace('"', '\\"')


def _iter_top_level_statements(text: str) -> Iterable[tuple[int, str]]:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    brace_depth = 0
    in_single = False
    in_double = False
    escape = False
    drop_line = False
    buf: list[str] = []
    line_no = 1
    stmt_line = 1
    i = 0

    while i < len(text):
        ch = text[i]
        next_ch = text[i + 1] if i + 1 < len(text) else ""

        if ch == "\\" and next_ch == "\n":
            i += 2
            line_no += 1
            continue

        if ch == "\n":
            # Preserve newlines inside quoted strings (used for markdown block labels).
            if (in_single or in_double) and brace_depth == 0 and not drop_line:
                buf.append("\n")
                line_no += 1
                i += 1
                continue
            if brace_depth == 0 and not in_single and not in_double and not drop_line:
                statement = "".join(buf).strip()
                if statement:
                    yield stmt_line, statement
            buf = []
            drop_line = False
            stmt_line = line_no + 1
            line_no += 1
            i += 1
            continue

        if not in_single and not in_double:
            if ch == "#":
                while i < len(text) and text[i] != "\n":
                    i += 1
                continue
            if ch == "{":
                if brace_depth == 0:
                    statement = "".join(buf).strip()
                    if statement:
                        yield stmt_line, statement
                    drop_line = True
                    buf.clear()
                brace_depth += 1
                i += 1
                continue
            if ch == "}" and brace_depth > 0:
                brace_depth -= 1
                i += 1
                continue
            if ch == "}" and brace_depth == 0:
                raise FlowParseError(_line_error(line_no, "Unmatched '}'"))

        # Container interiors are opaque: quotes inside `{ ... }` must not
        # affect brace counting.  A quote only opens at a token boundary so
        # apostrophes in unquoted labels stay literal.
        if brace_depth == 0 and not escape:
            prev_ch = text[i - 1] if i > 0 else ""
            if ch == "'" and not in_double and (in_single or _at_quote_boundary(prev_ch)):
                in_single = not in_single
            elif ch == '"' and not in_single and (in_double or _at_quote_boundary(prev_ch)):
                in_double = not in_double

        if escape:
            escape = False
        elif ch == "\\" and (in_single or in_double):
            escape = True

        if brace_depth == 0 and not drop_line:
            buf.append(ch)

        i += 1

    if brace_depth != 0:
        raise FlowParseError(_line_error(line_no, "Unclosed '{' block"))
    if in_single or in_double:
        raise FlowParseError(_line_error(line_no, "Unclosed string"))

    statement = "".join(buf).strip()
    if statement:
        yield stmt_line, statement


def _has_unquoted_token(text: str, token: str) -> bool:
    parts = _split_on_token(text, token)
    return len(parts) > 1


def _parse_edge_statement(
    statement: str,
    line_no: int,
    nodes: dict[str, _NodeDef],
    outgoing: dict[str, list[FlowEdge]],
) -> None:
    parts = _split_on_token(statement, "->")
    if len(parts) < 2:
        raise FlowParseError(_line_error(line_no, "Expected edge arrow"))

    node_ids: list[str] = []
    edge_labels: list[str | None] = [None] * (len(parts) - 1)
    for idx, part in enumerate(parts):
        target_text, label_text = _split_unquoted_once(part, ":")
        part = target_text
        if label_text is not None:
            if idx == 0:
                raise FlowParseError(
                    _line_error(line_no, "Inline label on first edge node is ambiguous")
                )
            edge_labels[idx - 1] = _parse_label(label_text, line_no)
        node_id = _parse_node_id(part, line_no, allow_inline_label=False)
        node_ids.append(node_id)

    if len(node_ids) < 2:
        raise FlowParseError(_line_error(line_no, "Edge must have at least two nodes"))

    for idx in range(len(node_ids) - 1):
        edge = FlowEdge(
            src=node_ids[idx],
            dst=node_ids[idx + 1],
            label=edge_labels[idx],
        )
        outgoing.setdefault(edge.src, []).append(edge)
        outgoing.setdefault(edge.dst, [])

    for node_id in node_ids:
        _add_node(nodes, node_id=node_id, label=None, explicit=False, line_no=line_no)


def _parse_node_statement(statement: str, line_no: int, nodes: dict[str, _NodeDef]) -> None:
    node_text, label_text = _split_unquoted_once(statement, ":")
    if label_text is not None and _is_property_path(node_text):
        return
    node_id = _parse_node_id(node_text, line_no, allow_inline_label=False)
    label = None
    explicit = False
    if label_text is not None and not label_text.strip():
        return
    if label_text is not None:
        label = _parse_label(label_text, line_no)
        explicit = True
    _add_node(nodes, node_id=node_id, label=label, explicit=explicit, line_no=line_no)


def _parse_node_id(text: str, line_no: int, *, allow_inline_label: bool) -> str:
    cleaned = text.strip()
    if allow_inline_label and ":" in cleaned:
        cleaned = _split_unquoted_once(cleaned, ":")[0].strip()
    if not cleaned:
        raise FlowParseError(_line_error(line_no, "Expected node id"))
    match = _NODE_ID_RE.fullmatch(cleaned)
    if not match:
        raise FlowParseError(_line_error(line_no, f'Invalid node id "{cleaned}"'))
    return match.group(0)


def _is_property_path(node_id: str) -> bool:
    parts = [part for part in node_id.split(".") if part]
    return any(part in _PROPERTY_SEGMENTS for part in parts)


def _parse_label(text: str, line_no: int) -> str:
    label = text.strip()
    if not label:
        raise FlowParseError(_line_error(line_no, "Label cannot be empty"))
    if label[0] in {"'", '"'}:
        return _parse_quoted_label(label, line_no)
    return label


def _parse_quoted_label(text: str, line_no: int) -> str:
    quote = text[0]
    buf: list[str] = []
    escape = False
    i = 1
    while i < len(text):
        ch = text[i]
        if escape:
            if ch not in {"\\", quote}:
                buf.append("\\")
            buf.append(ch)
            escape = False
            i += 1
            continue
        if ch == "\\":
            escape = True
            i += 1
            continue
        if ch == quote:
            trailing = text[i + 1 :].strip()
            if trailing:
                raise FlowParseError(_line_error(line_no, "Unexpected trailing content"))
            return "".join(buf)
        buf.append(ch)
        i += 1
    raise FlowParseError(_line_error(line_no, "Unclosed quoted label"))


def _split_on_token(text: str, token: str) -> list[str]:
    parts: list[str] = []
    buf: list[str] = []
    in_single = False
    in_double = False
    escape = False
    i = 0

    while i < len(text):
        if not in_single and not in_double and text.startswith(token, i):
            parts.append("".join(buf).strip())
            buf = []
            i += len(token)
            continue
        ch = text[i]
        prev = text[i - 1] if i > 0 else ""
        if escape:
            escape = False
        elif ch == "\\" and (in_single or in_double):
            escape = True
        elif ch == "'" and not in_double and (in_single or _at_quote_boundary(prev)):
            in_single = not in_single
        elif ch == '"' and not in_single and (in_double or _at_quote_boundary(prev)):
            in_double = not in_double
        buf.append(ch)
        i += 1

    if in_single or in_double:
        raise FlowParseError("Unclosed string in statement")
    parts.append("".join(buf).strip())
    return parts


def _split_unquoted_once(text: str, token: str) -> tuple[str, str | None]:
    in_single = False
    in_double = False
    escape = False
    prev = ""
    for idx, ch in enumerate(text):
        if escape:
            escape = False
            prev = ch
            continue
        if ch == "\\" and (in_single or in_double):
            escape = True
            prev = ch
            continue
        if ch == "'" and not in_double:
            if in_single or _at_quote_boundary(prev):
                in_single = not in_single
            prev = ch
            continue
        if ch == '"' and not in_single:
            if in_double or _at_quote_boundary(prev):
                in_double = not in_double
            prev = ch
            continue
        if ch == token and not in_single and not in_double:
            return text[:idx].strip(), text[idx + 1 :].strip()
        prev = ch
    return text.strip(), None


def _add_node(
    nodes: dict[str, _NodeDef],
    *,
    node_id: str,
    label: str | None,
    explicit: bool,
    line_no: int,
) -> FlowNode:
    label = label if label is not None else node_id
    label_norm = label.strip().lower()
    if not label:
        raise FlowParseError(_line_error(line_no, "Node label cannot be empty"))

    kind: FlowNodeKind = "task"
    if label_norm == "begin":
        kind = "begin"
    elif label_norm == "end":
        kind = "end"

    node = FlowNode(id=node_id, label=label, kind=kind)
    existing = nodes.get(node_id)
    if existing is None:
        nodes[node_id] = _NodeDef(node=node, explicit=explicit)
        return node

    if existing.node == node:
        if explicit and not existing.explicit:
            nodes[node_id] = _NodeDef(node=node, explicit=True)
        return existing.node

    if not explicit and existing.explicit:
        return existing.node

    if explicit and not existing.explicit:
        nodes[node_id] = _NodeDef(node=node, explicit=True)
        return node

    raise FlowParseError(_line_error(line_no, f'Conflicting definition for node "{node_id}"'))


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


def _line_error(line_no: int, message: str) -> str:
    return f"Line {line_no}: {message}"
