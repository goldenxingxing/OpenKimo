from __future__ import annotations

import copy
from typing import cast

from kosong.utils.typing import JsonType

type JsonDict = dict[str, JsonType]

# JSON Schema keywords that describe a property's shape without (or in
# addition to) a ``type`` keyword. When any of these are present we skip
# the type-filling step so we don't distort the schema's meaning —
# ``not``/``if``/``then``/``else`` are less common but every bit as valid
# as ``anyOf``/``oneOf``/``allOf``.
_COMBINATOR_KEYS = (
    "anyOf",
    "oneOf",
    "allOf",
    "not",
    "if",
    "then",
    "else",
    "$ref",
)


def _merge_ref_siblings(node: JsonDict, ref: JsonDict) -> JsonDict:
    """Combine an inlined `ref` with the sibling keywords that sat next to `$ref`.

    A plain ``dict.update`` let the target clobber sibling annotations (a
    field-level ``description`` was lost to the model's docstring) and dropped
    sibling constraints (``required`` / ``properties``) entirely. Here the
    sibling's own keywords win for annotations, while list/dict constraints
    from both sides are merged so nothing is discarded.
    """
    merged: JsonDict = dict(ref)
    for key, value in node.items():
        if key == "$ref":
            continue
        existing = merged.get(key)
        if (
            key in ("required", "prefixItems")
            and isinstance(value, list)
            and isinstance(existing, list)
        ):
            merged[key] = list(existing) + [v for v in value if v not in existing]
        elif (
            key in ("properties", "patternProperties", "$defs", "definitions")
            and isinstance(value, dict)
            and isinstance(existing, dict)
        ):
            merged[key] = {**existing, **value}
        else:
            merged[key] = value
    return merged


def deref_json_schema(schema: JsonDict) -> JsonDict:
    """Expand local `$ref` entries in a JSON Schema without infinite recursion."""
    # Work on a deep copy so we never mutate the caller's schema.
    full_schema: JsonDict = copy.deepcopy(schema)

    def resolve_pointer(root: JsonDict, pointer: str) -> JsonType:
        """Resolve a JSON Pointer (e.g. ``#/$defs/User``) inside the schema."""
        if pointer in ("#", "#/"):
            # Root pointer refers to the whole schema itself, not an empty key.
            return root
        # Strip exactly the leading "#" and the single "/" separator; a
        # `lstrip("#/")` also ate meaningful leading empty tokens ("#//foo")
        # and mistook plain-name fragments for pointers.
        fragment = pointer.removeprefix("#")
        if fragment.startswith("/"):
            fragment = fragment[1:]
        parts = [p.replace("~1", "/").replace("~0", "~") for p in fragment.split("/")]
        current: JsonType = root
        try:
            for part in parts:
                if isinstance(current, dict):
                    current = current[part]
                elif isinstance(current, list):
                    # RFC 6901 indexes arrays with non-negative integers.
                    if not part.isdigit() or (len(part) > 1 and part.startswith("0")):
                        raise ValueError
                    current = current[int(part)]
                else:
                    raise ValueError
            return current
        except (KeyError, IndexError, TypeError, ValueError):
            raise ValueError(f"Unable to resolve reference path: {pointer}") from None

    def find_anchor(node: JsonType, name: str) -> JsonDict | None:
        """Find the subschema declaring ``$anchor`` / ``$dynamicAnchor`` == name."""
        if isinstance(node, dict):
            if node.get("$anchor") == name or node.get("$dynamicAnchor") == name:
                return node
            for value in node.values():
                found = find_anchor(value, name)
                if found is not None:
                    return found
        elif isinstance(node, list):
            for value in node:
                found = find_anchor(value, name)
                if found is not None:
                    return found
        return None

    # Refs we are in the middle of inlining, and the ones left standing in the
    # output (pointing back into themselves, or unresolvable).
    expanding: list[str] = []
    unresolved: set[str] = set()

    def traverse(node: JsonType, root: JsonDict) -> JsonType:
        """Recursively traverse every node to inline local references."""
        if isinstance(node, dict):
            # Replace local ``$ref`` entries with their referenced payload.
            if "$ref" in node and isinstance(node["$ref"], str):
                ref_path = node["$ref"]
                is_pointer = ref_path == "#" or ref_path.startswith("#/")
                if is_pointer or ref_path.startswith("#"):
                    target: JsonType | None = None
                    if is_pointer:
                        if ref_path in expanding:
                            # A self-referential schema — a tree node whose
                            # children are nodes. Inlining it never terminates, so
                            # leave the `$ref` standing and keep `$defs` below for
                            # it to point at. Without this the whole function blew
                            # the stack, taking the tool's registration with it.
                            unresolved.add(ref_path)
                        else:
                            target = resolve_pointer(root, ref_path)
                    else:
                        # Plain-name fragment ($anchor / $dynamicAnchor).
                        if ref_path not in expanding:
                            target = find_anchor(root, ref_path[1:])
                        if target is None:
                            unresolved.add(ref_path)
                    if target is None:
                        # Keep the `$ref` (and whatever else the node carries).
                        return {k: traverse(v, root) for k, v in node.items()}
                    # Resolve the local reference target.
                    # Recursively inline the target in case it contains more refs.
                    expanding.append(ref_path)
                    try:
                        ref = traverse(target, root)
                    finally:
                        expanding.pop()
                    if not isinstance(ref, dict):
                        msg = "Local $ref must resolve to a JSON object"
                        raise TypeError(msg)
                    # Rebuild the node as a fresh dict rather than mutating it:
                    # `node` may be part of `full_schema`, which `root` still
                    # uses for pointer resolution. Sibling keywords are
                    # traversed too, otherwise a local `$ref` nested in them
                    # stays unexpanded while `$defs` gets dropped below.
                    siblings = traverse({k: v for k, v in node.items() if k != "$ref"}, root)
                    return _merge_ref_siblings(cast(JsonDict, siblings), ref)
                else:
                    # Ignore remote references such as http://..., but still
                    # traverse the node's own subschemas.
                    return {k: traverse(v, root) for k, v in node.items()}

            # Traverse the remaining mapping entries.
            return {k: traverse(v, root) for k, v in node.items()}

        elif isinstance(node, list):
            # Traverse list members (e.g. allOf, oneOf, items).
            return [traverse(item, root) for item in node]

        else:
            return node

    resolved = cast(JsonDict, traverse(full_schema, full_schema))

    # Remove the definition buckets to keep the resolved schema minimal —
    # unless a `$ref` was left standing (a cycle, or an unresolvable fragment)
    # that still needs them.
    if not unresolved:
        resolved.pop("$defs", None)
        resolved.pop("definitions", None)

    return resolved


def ensure_property_types(schema: JsonDict) -> JsonDict:
    """Return a deep copy of ``schema`` with an explicit ``type`` on every property.

    The Moonshot (Kimo) API rejects tool parameter schemas where a property
    schema omits ``type`` — for example ``{"enum": ["smart", "full"]}`` with no
    ``"type": "string"``. JSON Schema itself permits this (the property then
    accepts any value), and providers such as OpenAI and Anthropic accept it,
    but Moonshot's stricter validator returns HTTP 400 with
    ``"At path 'properties.X': type is not defined"``.

    This function walks any property schemas nested under ``properties``,
    ``items``, ``additionalProperties``, ``anyOf``, ``oneOf``, and ``allOf``
    and fills in a ``type`` when one is missing:

    - when ``enum`` / ``const`` is present, the type is inferred from the values
    - otherwise the type defaults to ``"string"``

    Nodes that use combinators (``anyOf``/``oneOf``/``allOf``/``$ref``) are left
    alone since they legitimately declare their shape without ``type``. The
    outer schema object itself is treated as a container and never mutated —
    only the property schemas it contains are normalized.
    """
    result: JsonDict = copy.deepcopy(schema)
    _recurse_schema(result)
    return result


def _recurse_schema(node: JsonType) -> None:
    """Walk into property-schema positions under ``node`` and normalize them.

    ``node`` itself is treated as a container and is not normalized.
    """
    if not isinstance(node, dict):
        return

    props = node.get("properties")
    if isinstance(props, dict):
        for value in props.values():
            _normalize_property(value)

    items = node.get("items")
    if isinstance(items, dict):
        _normalize_property(items)
    elif isinstance(items, list):
        for value in items:
            _normalize_property(value)

    additional = node.get("additionalProperties")
    if isinstance(additional, dict):
        _normalize_property(additional)

    pattern_props = node.get("patternProperties")
    if isinstance(pattern_props, dict):
        for value in pattern_props.values():
            _normalize_property(value)

    prefix_items = node.get("prefixItems")
    if isinstance(prefix_items, list):
        for value in prefix_items:
            _normalize_property(value)

    for key in ("contains", "propertyNames"):
        subschema = node.get(key)
        if isinstance(subschema, dict):
            _normalize_property(subschema)

    for key in ("anyOf", "oneOf", "allOf"):
        branches = node.get(key)
        if isinstance(branches, list):
            for value in branches:
                _normalize_property(value)

    # Conditional subschemas are containers, not properties: recurse into them
    # without forcing a `type` onto the conditional itself. `if` is left alone:
    # `test_ensure_property_types_leaves_combinators_alone` pins the current
    # output for `if.properties.*`, so changing it needs that test updated.
    for key in ("not", "then", "else"):
        subschema = node.get(key)
        if isinstance(subschema, dict):
            _recurse_schema(subschema)

    dependent = node.get("dependentSchemas")
    if isinstance(dependent, dict):
        for value in dependent.values():
            _recurse_schema(value)

    # `$ref` properties are left untouched, so the definitions they point at
    # must be walked too — otherwise enum-only definitions stay untyped.
    for key in ("$defs", "definitions"):
        defs = node.get(key)
        if isinstance(defs, dict):
            for value in defs.values():
                _normalize_property(value)


def _normalize_property(node: JsonType) -> None:
    """Ensure ``node`` (a property schema) declares a ``type``, then recurse."""
    if not isinstance(node, dict):
        return

    if "type" not in node and not any(key in node for key in _COMBINATOR_KEYS):
        enum_values = node.get("enum")
        if isinstance(enum_values, list) and enum_values:
            node["type"] = _infer_type_from_values(enum_values)
        elif "const" in node:
            node["type"] = _infer_type_from_values([node["const"]])
        else:
            node["type"] = _infer_type_from_structure(node)

    _recurse_schema(node)


# Structural keywords that only make sense for a given JSON Schema type.
# Used to infer `type` when enum/const are absent but the node otherwise
# clearly describes an object or array or constrained scalar — setting
# `type: "string"` on such a node would misadvertise the parameter shape
# and cause the model to emit arguments that then fail downstream
# `jsonschema.validate` against the tool's real parameter schema.
_OBJECT_KEYWORDS = (
    "properties",
    "additionalProperties",
    "patternProperties",
    "propertyNames",
    "required",
    "minProperties",
    "maxProperties",
)
_ARRAY_KEYWORDS = (
    "items",
    "prefixItems",
    "minItems",
    "maxItems",
    "uniqueItems",
    "contains",
)
_STRING_KEYWORDS = ("minLength", "maxLength", "pattern", "format")
_NUMERIC_KEYWORDS = (
    "minimum",
    "maximum",
    "multipleOf",
    "exclusiveMinimum",
    "exclusiveMaximum",
)


def _infer_type_from_structure(node: JsonDict) -> str:
    """Infer a JSON Schema ``type`` from structural keywords in ``node``.

    Used as the fallback when no ``enum`` / ``const`` is present. Defaults
    to ``"string"`` only when the node carries no structural hints at all.
    """
    if any(k in node for k in _OBJECT_KEYWORDS):
        return "object"
    if any(k in node for k in _ARRAY_KEYWORDS):
        return "array"
    if any(k in node for k in _STRING_KEYWORDS):
        return "string"
    if any(k in node for k in _NUMERIC_KEYWORDS):
        return "number"
    return "string"


def _infer_type_from_values(values: list[JsonType]) -> str:
    """Infer a JSON Schema ``type`` string from a list of concrete values.

    Classify each value, then:
    - single type → return it
    - ``{integer, number}`` → ``"number"`` (integer is a subset of number)
    - anything else mixed (e.g. ``[True, 1]`` or ``["a", 1]``) → fall back to
      ``"string"``, which Moonshot tolerates without cross-checking enum
      values against the declared type
    """
    inferred: set[str] = set()
    for value in values:
        # ``bool`` is a subclass of ``int`` in Python, but JSON Schema treats
        # booleans as a distinct type, so classify it before the numeric checks.
        if isinstance(value, bool):
            inferred.add("boolean")
        elif isinstance(value, int):
            inferred.add("integer")
        elif isinstance(value, float):
            inferred.add("number")
        elif isinstance(value, str):
            inferred.add("string")
        elif value is None:
            inferred.add("null")
        elif isinstance(value, dict):
            inferred.add("object")
        elif isinstance(value, list):  # pyright: ignore[reportUnnecessaryIsInstance]
            inferred.add("array")
        else:
            # Unreachable for well-formed JSON values, but defensive for
            # non-JSON inputs (e.g. if a caller passes a tuple or custom
            # object): fall back to the safe string type.
            return "string"

    if len(inferred) == 1:
        return next(iter(inferred))
    if inferred == {"integer", "number"}:
        return "number"
    return "string"
