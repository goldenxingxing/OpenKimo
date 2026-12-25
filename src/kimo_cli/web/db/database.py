"""SQLite database connection and initialization for user management."""

from __future__ import annotations

import contextlib
import logging
import os
import secrets
import sqlite3
import sys
import tempfile
import time
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

# Database path — reuse get_share_dir() so KIMO_SHARE_DIR env var is respected.
# In container deployments KIMO_SHARE_DIR should point to a mounted volume,
# which keeps both session data and the user database persistent across restarts.
from kimo_cli.share import get_share_dir as _get_share_dir

# The one implementation, in crud, rather than a second copy of the
# passlib-or-fallback dance. Two copies meant the fallback could be fixed in
# one of them and left weak in the other — and this is the copy that hashes the
# very first admin password.
from kimo_cli.web.db.crud import (
    PROVENANCE_BOOTSTRAP,
    PROVENANCE_CREATED,
    PROVENANCE_LEGACY,
    PROVENANCE_LOCAL_OWNER,
)
from kimo_cli.web.db.crud import (
    hash_password as _hash_password,
)


def _get_db_path() -> Path:
    share_dir = _get_share_dir()
    return share_dir / "users.db"


_CREATE_USERS_TABLE = f"""
CREATE TABLE IF NOT EXISTS users (
    id TEXT PRIMARY KEY,
    username TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'user',
    is_active INTEGER NOT NULL DEFAULT 1,
    created_at REAL NOT NULL,
    provenance TEXT NOT NULL DEFAULT '{PROVENANCE_CREATED}'
);
"""


def _ensure_users_provenance_column(conn: sqlite3.Connection) -> None:
    """Add ``users.provenance`` to databases created before the column existed.

    Old rows are marked ``legacy`` — their origin is unknowable — except a
    ``local`` row that is already an admin, which can only have come from the
    local-owner bootstrap and is marked ``local_owner`` so existing desktop
    installs keep working.  A non-admin ``local`` row stays ``legacy`` and is
    refused (not elevated) by :func:`ensure_local_owner`.
    """
    columns = {row[1] for row in conn.execute("PRAGMA table_info(users)")}
    if "provenance" in columns:
        return
    conn.execute(
        f"ALTER TABLE users ADD COLUMN provenance TEXT NOT NULL DEFAULT '{PROVENANCE_LEGACY}'"
    )
    conn.execute(
        "UPDATE users SET provenance = ? WHERE username = 'local' AND role = 'admin'",
        (PROVENANCE_LOCAL_OWNER,),
    )


_CREATE_USER_SESSIONS_TABLE = """
CREATE TABLE IF NOT EXISTS user_sessions (
    token TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL
);
"""

_CREATE_BRANDING_TABLE = """
CREATE TABLE IF NOT EXISTS branding (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


def get_db() -> sqlite3.Connection:
    """Return a SQLite connection to the users database.

    The caller must close it. ``with get_db() as conn:`` does *not* do that —
    sqlite3's context manager wraps the transaction and leaves the connection
    open — which is why :func:`db_session` exists. Row factory is set to
    ``sqlite3.Row`` so rows behave like dicts.
    """
    db_path = _get_db_path()
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


@contextlib.contextmanager
def db_session() -> Iterator[sqlite3.Connection]:
    """A connection that is committed or rolled back, and then closed.

    ``with get_db() as conn:`` reads as if it did this, and does not: sqlite3's
    own context manager only wraps the transaction. Every request that used it
    left a connection open — a login, an admin call, a branding read — and a
    long-running server ran itself out of descriptors.
    """
    conn = get_db()
    try:
        with conn:
            yield conn
    finally:
        conn.close()


def _prepare_initial_admin_credential(credential_path: Path, password: str) -> Path:
    """Write *password* to a fresh 0600 temp file next to *credential_path*.

    The documented recovery flow deletes ``users.db`` to rebuild the admin
    account, which leaves the previous ``initial-admin-password.txt`` behind.
    Exclusive creation (``O_EXCL``) crashed startup with ``FileExistsError``;
    writing a temp file and replacing it after commit guarantees the published
    password both matches the committed admin hash and carries mode 0600.
    """
    fd, tmp_name = tempfile.mkstemp(
        dir=credential_path.parent, prefix=f".{credential_path.name}.", suffix=".tmp"
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(f"{password}\n")
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
    return tmp_path


def init_db() -> None:
    """Initialize the database schema and create the default admin account.

    Safe to call multiple times — uses ``CREATE TABLE IF NOT EXISTS``.  The
    default admin is only created when the ``users`` table is empty.
    """
    with db_session() as conn:
        conn.execute(_CREATE_USERS_TABLE)
        conn.execute(_CREATE_USER_SESSIONS_TABLE)
        conn.execute(_CREATE_BRANDING_TABLE)
        _ensure_users_provenance_column(conn)
        conn.commit()

        # Create default admin only when table is empty. The emptiness check
        # and the insert run in one IMMEDIATE transaction: schema creation is
        # committed above, so without the write lock two concurrent
        # initializers both see an empty table and one loses on
        # UNIQUE(username) for 'admin'.
        conn.execute("BEGIN IMMEDIATE")
        created = False
        credential_path = _get_share_dir() / "initial-admin-password.txt"
        pending_credential: Path | None = None
        try:
            row = conn.execute("SELECT COUNT(*) FROM users").fetchone()
            if row[0] == 0:
                created = True
                admin_id = str(uuid.uuid4())
                # No published default password. A well-known credential on a
                # privileged account is a backdoor, not a convenience: the account
                # is created on first boot only, but that boot is exactly when the
                # deployment is most likely to be reachable. Set
                # KIMO_INITIAL_ADMIN_PASSWORD to choose the password; otherwise one
                # is generated and printed once, here and nowhere else.
                initial_password = os.environ.get("KIMO_INITIAL_ADMIN_PASSWORD")
                if not initial_password:
                    initial_password = secrets.token_urlsafe(16)
                    # Supervisors capture stdout/stderr into durable logs, so never
                    # print the credential there. Store it once in a 0600 file and
                    # announce only the path. The file is only published once the
                    # row below has committed.
                    pending_credential = _prepare_initial_admin_credential(
                        credential_path, initial_password
                    )
                password_hash = _hash_password(initial_password)
                conn.execute(
                    """
                    INSERT INTO users
                        (id, username, password_hash, role, is_active, created_at, provenance)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        admin_id,
                        "admin",
                        password_hash,
                        "admin",
                        1,
                        time.time(),
                        PROVENANCE_BOOTSTRAP,
                    ),
                )
            conn.commit()
        except BaseException:
            conn.rollback()
            if pending_credential is not None:
                pending_credential.unlink(missing_ok=True)
            raise

        if not created:
            return
        if pending_credential is not None:
            try:
                os.replace(pending_credential, credential_path)
            finally:
                pending_credential.unlink(missing_ok=True)
            print(
                "KIMO_INITIAL_ADMIN_PASSWORD not set; generated a random password "
                "for the initial 'admin' account and stored it with mode 0600 at "
                f"{credential_path}",
                file=sys.stderr,
            )
        else:
            # The admin was created from KIMO_INITIAL_ADMIN_PASSWORD. A file
            # left over from an earlier bootstrap would advertise a password
            # that no longer matches the stored hash.
            with contextlib.suppress(FileNotFoundError):
                credential_path.unlink()


def ensure_local_owner() -> dict[str, Any] | None:
    """Return the stable local-owner user, creating it if missing.

    Local-owner mode lets a loopback deployment run without a login page.
    The owner is a real user row (so sessions and memory get a stable
    ``owner_id`` instead of the unauthenticated sentinel) with an unusable
    random password and the ``admin`` role.  Safe to call repeatedly.
    """
    with db_session() as conn:
        _ensure_users_provenance_column(conn)
        conn.commit()
        # The lookup and the insert must be one serialized write transaction:
        # workers sharing users.db would otherwise both miss the row and one
        # would lose on UNIQUE(username) instead of reusing the existing owner.
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute("SELECT * FROM users WHERE username = 'local'").fetchone()
            if row is not None:
                user = dict(row)
                if user.get("provenance") != PROVENANCE_LOCAL_OWNER:
                    # An ordinary account called ``local`` must never be
                    # promoted to the passwordless-ish desktop owner.
                    logging.getLogger(__name__).warning(
                        "Refusing to adopt existing user 'local' with provenance %r; "
                        "it was not created by ensure_local_owner",
                        user.get("provenance"),
                    )
                    conn.commit()
                    return None
                if not user.get("is_active") or user.get("role") != "admin":
                    conn.execute(
                        "UPDATE users SET role = 'admin', is_active = 1 WHERE id = ?",
                        (user["id"],),
                    )
                    conn.commit()
                    row = conn.execute("SELECT * FROM users WHERE id = ?", (user["id"],)).fetchone()
                    return dict(row) if row is not None else None
                return user
            user_id = str(uuid.uuid4())
            conn.execute(
                """
                INSERT INTO users
                    (id, username, password_hash, role, is_active, created_at, provenance)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    user_id,
                    "local",
                    _hash_password(secrets.token_urlsafe(32)),
                    "admin",
                    1,
                    time.time(),
                    PROVENANCE_LOCAL_OWNER,
                ),
            )
            conn.commit()
            row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
            return dict(row) if row is not None else None
        except BaseException:
            conn.rollback()
            raise


__all__ = [
    "db_session",
    "ensure_local_owner",
    "get_db",
    "init_db",
]
