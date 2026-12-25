"""Read and write the global MCP server config (``~/.kimo/mcp.json``).

The file is the Claude-Desktop-compatible ``{"mcpServers": {...}}`` document
that :mod:`fastmcp` validates; kimo does not define a schema of its own. This
module owns the file so that the CLI (``kimo mcp ...``) and the web admin API
agree on where it lives, what counts as valid, and how it is written.
"""

from __future__ import annotations

import contextlib
import json
import os
import tempfile
import threading
from collections.abc import Iterator
from contextvars import ContextVar
from copy import deepcopy
from pathlib import Path
from typing import Any, cast

from kimo_cli.share import get_share_dir

_windows_lock = threading.Lock()
_lock_depth: ContextVar[int] = ContextVar("mcp_mutation_lock_depth", default=0)


class _MCPCDocument(dict[str, Any]):
    """A loaded document plus the base needed to rebase a later save."""

    def __init__(self, document: dict[str, Any]) -> None:
        super().__init__(document)
        self.base = deepcopy(document)


class MCPConfigFileError(Exception):
    """The MCP config file could not be read, parsed or validated."""


def get_global_mcp_config_file() -> Path:
    """Get the global MCP config file path."""
    return get_share_dir() / "mcp.json"


@contextlib.contextmanager
def mcp_mutation_lock() -> Iterator[None]:
    """Serialize a complete MCP config read-modify-write across processes.

    The sidecar persists so replacing ``mcp.json`` atomically never changes the
    lock's identity. Structured mutations hold this around the read as well as
    the save; legacy loaded documents are instead rebased by their save path.
    """
    # save_mcp_document takes the same lock to protect legacy load/mutate/save
    # callers (notably the CLI). Structured API mutations already hold it around
    # their read, so the nested acquisition must be reentrant in that task.
    if _lock_depth.get():
        yield
        return

    mcp_file = get_global_mcp_config_file()
    mcp_file.parent.mkdir(parents=True, exist_ok=True)
    lock_path = mcp_file.with_suffix(mcp_file.suffix + ".lock")
    with lock_path.open("a+b") as lock_file:
        if os.name == "nt":
            import msvcrt

            # msvcrt locks are process-associated, so serialize local threads too.
            with _windows_lock:
                lock_file.seek(0, os.SEEK_END)
                if lock_file.tell() == 0:
                    lock_file.write(b"\0")
                    lock_file.flush()
                lock_file.seek(0)
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_LOCK, 1)
                token = _lock_depth.set(1)
                try:
                    yield
                finally:
                    _lock_depth.reset(token)
                    lock_file.seek(0)
                    msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            token = _lock_depth.set(1)
            try:
                yield
            finally:
                _lock_depth.reset(token)
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def normalize_mcp_document(document: dict[str, Any]) -> dict[str, Any]:
    """Return FastMCP's effective ``mcpServers`` document without dropping data.

    FastMCP treats every root-level value as a server when there is no
    ``mcpServers`` key and at least one value looks like a server. Mirror that
    exact rule rather than maintaining a second, subtly different parser.
    """
    if "mcpServers" in document:
        return document
    has_root_servers = any(
        isinstance(value, dict) and ("command" in value or "url" in value)
        for value in document.values()
    )
    return {"mcpServers": dict(document)} if has_root_servers else document


def _read_mcp_document() -> dict[str, Any]:
    mcp_file = get_global_mcp_config_file()
    try:
        if not mcp_file.exists():
            return {"mcpServers": {}}
        raw = mcp_file.read_text(encoding="utf-8")
    except UnicodeDecodeError as e:
        raise MCPConfigFileError(f"Non-UTF-8 content in MCP config file '{mcp_file}': {e}") from e
    except OSError as e:
        raise MCPConfigFileError(f"Failed to read MCP config file '{mcp_file}': {e}") from e
    try:
        document = json.loads(raw)
    except json.JSONDecodeError as e:
        raise MCPConfigFileError(f"Invalid JSON in MCP config file '{mcp_file}': {e}") from e

    validate_mcp_document(document, source=str(mcp_file))
    return normalize_mcp_document(document)


def load_mcp_document() -> dict[str, Any]:
    """Read and validate the whole ``mcp.json`` document.

    Returns:
        The parsed document, or an empty one when the file does not exist yet.
        Its private load snapshot lets :func:`save_mcp_document` reapply edits
        if a CLI or another worker saved a different edit in the meantime.

    Raises:
        MCPConfigFileError: The file is not JSON, or not a valid MCP config.
    """
    return _MCPCDocument(_read_mcp_document())


def _merge_changes(base: Any, desired: Any, current: Any) -> Any:
    """Reapply desired's changes from base onto the latest current value."""
    if isinstance(base, dict) and isinstance(desired, dict) and isinstance(current, dict):
        merged = deepcopy(current)
        for key in set(base) | set(desired):
            if key not in desired:
                if key in base:
                    merged.pop(key, None)
            elif key not in base:
                merged[key] = deepcopy(desired[key])
            elif desired[key] != base[key]:
                if key in current:
                    merged[key] = _merge_changes(base[key], desired[key], current[key])
                else:
                    merged[key] = deepcopy(desired[key])
        return merged
    return deepcopy(desired)


def validate_mcp_document(document: Any, *, source: str | None = None) -> None:
    """Validate a document against fastmcp's MCP config model.

    Args:
        document: The parsed ``mcpServers`` document.
        source: Where it came from, for the error message; the file path when
            validating what is on disk, omitted for an unsaved edit.

    Raises:
        MCPConfigFileError: The document is not a valid MCP config.
    """
    from fastmcp.mcp_config import MCPConfig
    from pydantic import ValidationError

    try:
        MCPConfig.model_validate(document)
    except ValidationError as e:
        where = f" in '{source}'" if source else ""
        raise MCPConfigFileError(f"Invalid MCP config{where}: {e}") from e


def load_mcp_servers() -> dict[str, Any]:
    """The ``mcpServers`` mapping of the global config, keyed by server name."""
    servers = load_mcp_document().get("mcpServers", {})
    return cast("dict[str, Any]", servers) if isinstance(servers, dict) else {}


def save_mcp_document(document: dict[str, Any]) -> None:
    """Serialize the effective document and write it out, atomically.

    Legacy callers load and mutate before asking us to save, so taking the lock
    only here would not by itself prevent a stale overwrite. If this document
    came from :func:`load_mcp_document`, rebase its changes onto the latest file
    while holding the same interprocess lock used by the web API.
    """
    normalized = normalize_mcp_document(document)
    with mcp_mutation_lock():
        if isinstance(document, _MCPCDocument):
            current = _read_mcp_document()
            if current != document.base:
                normalized = _merge_changes(document.base, normalized, current)
        validate_mcp_document(normalized)
        save_mcp_text(json.dumps(normalized, indent=2, ensure_ascii=False))
        if isinstance(document, _MCPCDocument):
            # The write succeeded: move the document and its rebase baseline to
            # the persisted snapshot, so a second save of the same document
            # replays only edits made after this one (rather than treating
            # already-committed edits as not-yet-saved, or re-applying them over
            # other writers' newer changes). Copy first because `normalized`
            # may be `document` itself.
            persisted = deepcopy(normalized)
            document.clear()
            document.update(persisted)
            document.base = deepcopy(persisted)


def save_mcp_text(content: str) -> None:
    """Write the config file's exact text, atomically.

    A plain truncate-and-write leaves a half-written ``mcp.json`` behind if the
    process dies mid-write, and every session that starts afterwards then comes
    up with no MCP servers at all. Written to a temporary file in the same
    directory and moved into place instead, so a reader sees either the old
    document or the new one.
    """
    mcp_file = get_global_mcp_config_file()
    mcp_file.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=".mcp-", suffix=".json", dir=mcp_file.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(content)
            if not content.endswith("\n"):
                stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_name, mcp_file)
        if os.name != "nt":
            with contextlib.suppress(OSError):
                dir_fd = os.open(mcp_file.parent, os.O_RDONLY)
                try:
                    os.fsync(dir_fd)
                finally:
                    os.close(dir_fd)
    finally:
        # Gone already on the success path, where os.replace moved it.
        with contextlib.suppress(OSError):
            os.unlink(temp_name)


def server_transport(server_config: dict[str, Any]) -> str:
    """Name the transport a server entry uses: ``stdio``, ``http`` or ``sse``.

    Mirrors fastmcp's own inference: an entry with a command is stdio, and a
    remote entry without an explicit transport is http unless its URL ends in
    ``/sse``.
    """
    if "command" in server_config:
        return "stdio"
    transport = server_config.get("transport")
    if transport in {"http", "streamable-http"}:
        return "http"
    if transport == "sse":
        return "sse"
    url = str(server_config.get("url", ""))
    return "sse" if url.rstrip("/").endswith("/sse") else "http"


__all__ = [
    "MCPConfigFileError",
    "get_global_mcp_config_file",
    "load_mcp_document",
    "load_mcp_servers",
    "mcp_mutation_lock",
    "normalize_mcp_document",
    "save_mcp_document",
    "save_mcp_text",
    "server_transport",
    "validate_mcp_document",
]
