"""Gateway-side authoritative session owner records.

``state.json`` lives in the session directory, which is bind-mounted
read-write into the sandbox container. Anything the container can rewrite is
not an authorization source: the owner selects which user's memory directory
is mounted and what ``KIMO_USER_ID`` the worker receives, so it must come from
a location the sandbox cannot touch.

This index lives under the gateway share root as
``<share>/session-owners/<session-id>.json``.
``container.py`` only bind-mounts fixed shared entries, the session directory,
its ``container-logs`` directory, and the owner's memory directory — the share
root and this index are never mounted, so a sandboxed worker can neither read
nor rewrite the authoritative owner of any session.

Records are written atomically (temp file in the same directory + ``os.replace``)
with ``0600`` file mode inside a ``0700`` directory.
"""

from __future__ import annotations

import contextlib
import json
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from kimo_cli.memory import resolve_owner_id

SESSION_OWNER_INDEX_DIRNAME = "session-owners"


@dataclass(frozen=True, slots=True)
class SessionOwnerRecord:
    """Authoritative ownership of one session as recorded by the gateway."""

    session_id: UUID
    owner_id: str | None


def session_owner_index_dir(share_path: Path) -> Path:
    """Directory holding authoritative owner records (never container-mounted)."""
    return share_path / SESSION_OWNER_INDEX_DIRNAME


def _record_path(share_path: Path, session_id: UUID) -> Path:
    return session_owner_index_dir(share_path) / f"{session_id}.json"


def write_session_owner(share_path: Path, session_id: UUID, owner_id: str | None) -> None:
    """Persist the authoritative owner for ``session_id`` atomically.

    ``owner_id=None`` records an explicitly anonymous session. Raises
    ``ValueError`` for an invalid owner or session id and lets ``OSError``
    propagate so callers can decide whether a failed write is fatal.
    """
    if owner_id is not None:
        if not isinstance(owner_id, str):
            raise ValueError(f"Invalid session owner: {owner_id!r}")
        resolve_owner_id(owner_id)
    path = _record_path(share_path, session_id)
    root = path.parent
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    payload = {"session_id": str(session_id), "owner_id": owner_id}
    fd, tmp_path = tempfile.mkstemp(dir=root, prefix=f".{session_id}.", suffix=".tmp")
    try:
        os.fchmod(fd, 0o600)
        try:
            handle = os.fdopen(fd, "w", encoding="utf-8")
        except BaseException:
            os.close(fd)
            raise
        with handle as f:
            json.dump(payload, f, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_path)
        raise


def read_session_owner(share_path: Path, session_id: UUID) -> SessionOwnerRecord | None:
    """Return the authoritative record, or ``None`` when none was ever written.

    A missing record is legacy data (sessions created before this index
    existed) and must be treated as anonymous by callers — never satisfied
    from ``state.json``. An unreadable or malformed record fails closed with
    ``ValueError``.
    """
    path = _record_path(share_path, session_id)
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ValueError(f"Cannot read session owner record safely: {session_id}") from exc
    try:
        raw = json.loads(text)
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"Invalid session owner record: {session_id}") from exc
    if not isinstance(raw, dict) or raw.get("session_id") != str(session_id):
        raise ValueError(f"Invalid session owner record: {session_id}")
    owner_id = raw.get("owner_id")
    if owner_id is not None:
        if not isinstance(owner_id, str) or not owner_id.strip():
            raise ValueError(f"Invalid session owner record: {session_id}")
        resolve_owner_id(owner_id)
    return SessionOwnerRecord(session_id=session_id, owner_id=owner_id)
