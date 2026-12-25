"""Admin API endpoints for user management."""

from __future__ import annotations

import asyncio
from typing import Any, Literal

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile, status
from pydantic import BaseModel

from kimo_cli.analytics.skill_usage import build_skill_usage
from kimo_cli.skill.manager import ManagedSkill, SkillDependencyError, SkillManager
from kimo_cli.web.db.crud import (
    PasswordTooLongError,
    create_user,
    delete_user,
    get_user_by_id,
    list_users,
    update_user,
)
from kimo_cli.web.db.database import db_session
from kimo_cli.web.user_auth import require_admin

router = APIRouter(prefix="/api/admin", tags=["admin"])

_MIN_PASSWORD_LENGTH = 8


def _validate_password_strength(password: str) -> None:
    if len(password) < _MIN_PASSWORD_LENGTH:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"password must be at least {_MIN_PASSWORD_LENGTH} characters",
        )


#: Ceiling for an uploaded skill (archive or single .md).
_MAX_SKILL_UPLOAD_BYTES = 20 * 1024 * 1024


def _skill_manager() -> SkillManager:
    return SkillManager()


_LAST_ADMIN_DETAIL = "Cannot remove the last active admin"


def _is_active_admin(user: dict[str, Any] | None) -> bool:
    return user is not None and user["role"] == "admin" and bool(user["is_active"])


def _guard_last_active_admin(db: Any, user_id: str) -> None:
    """Refuse a write that would leave the deployment with no active admin.

    The self-checks in the endpoints only stop an admin from demoting,
    deactivating or deleting their *own* account. Two admins doing that to each
    other at the same time both pass those checks, and the writes used to
    commit unconditionally — leaving zero active admins and no way back into
    ``/api/admin/*`` (``init_db`` only seeds an admin when ``users`` is empty).
    ``BEGIN IMMEDIATE`` takes the write lock before the count is read, so
    concurrent removals are serialized: the second one sees the first one's
    result and is refused. Must be called inside the write transaction, before
    the update/delete that it guards.
    """
    db.execute("BEGIN IMMEDIATE")
    if not _is_active_admin(get_user_by_id(db, user_id)):
        return
    row = db.execute(
        "SELECT COUNT(*) FROM users WHERE id != ? AND role = 'admin' AND is_active = 1",
        (user_id,),
    ).fetchone()
    if row is not None and int(row[0]) > 0:
        return
    raise HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail=_LAST_ADMIN_DETAIL,
    )


# ---------------------------------------------------------------------------
# Response / request models
# ---------------------------------------------------------------------------


class UserDetail(BaseModel):
    id: str
    username: str
    role: str
    is_active: bool
    created_at: float
    session_count: int


class CreateUserRequest(BaseModel):
    username: str
    password: str
    role: str = "user"


class UpdateUserRequest(BaseModel):
    password: str | None = None
    role: str | None = None
    is_active: bool | None = None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _count_sessions(db: Any, user_id: str) -> int:
    """Return the number of active (non-expired) sessions for a user."""
    import time

    row = db.execute(
        "SELECT COUNT(*) FROM user_sessions WHERE user_id = ? AND expires_at > ?",
        (user_id, time.time()),
    ).fetchone()
    return int(row[0]) if row else 0


def _count_sessions_for_all(db: Any) -> dict[str, int]:
    """Active session counts for every user in one query (avoids N+1)."""
    import time

    rows = db.execute(
        "SELECT user_id, COUNT(*) FROM user_sessions WHERE expires_at > ? GROUP BY user_id",
        (time.time(),),
    ).fetchall()
    return {row[0]: int(row[1]) for row in rows}


def _user_to_detail(
    db: Any, user: dict[str, Any], session_counts: dict[str, int] | None = None
) -> UserDetail:
    return UserDetail(
        id=user["id"],
        username=user["username"],
        role=user["role"],
        is_active=bool(user["is_active"]),
        created_at=user["created_at"],
        session_count=(
            session_counts.get(user["id"], 0)
            if session_counts is not None
            else _count_sessions(db, user["id"])
        ),
    )


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


@router.get("/users", summary="List all users (admin only)")
async def get_users(
    admin: dict[str, Any] = Depends(require_admin),
) -> list[UserDetail]:
    """Return all users with their active session counts."""

    def _list() -> list[UserDetail]:
        with db_session() as db:
            users = list_users(db)
            counts = _count_sessions_for_all(db)
            return [_user_to_detail(db, u, counts) for u in users]

    # sqlite is blocking I/O; keep it off the event loop, the same model the
    # login path in auth_user uses (threadpool, with the KDF bounded there).
    return await asyncio.to_thread(_list)


@router.post("/users", summary="Create a new user (admin only)", status_code=201)
async def create_user_endpoint(
    body: CreateUserRequest,
    admin: dict[str, Any] = Depends(require_admin),
) -> UserDetail:
    """Create a new user account."""
    import sqlite3

    if body.role not in {"user", "admin"}:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="role must be 'user' or 'admin'",
        )
    if not body.password:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="password must not be empty",
        )
    _validate_password_strength(body.password)
    # Normalise once and store the stripped form: validating the stripped
    # name but persisting the raw one would let "  bob " and "bob" coexist
    # as visually identical accounts.
    username = body.username.strip()
    if not username:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="username must not be empty",
        )

    def _create() -> UserDetail:
        with db_session() as db:
            user = create_user(db, username, body.password, body.role)
            return _user_to_detail(db, user)

    try:
        # The INSERT is blocking sqlite and the password hash is a slow KDF;
        # both run in the threadpool, not on the event loop.
        return await asyncio.to_thread(_create)
    except PasswordTooLongError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc
    except sqlite3.IntegrityError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Username '{username}' already exists",
        ) from exc


@router.patch("/users/{user_id}", summary="Update a user (admin only)")
async def update_user_endpoint(
    user_id: str,
    body: UpdateUserRequest,
    admin: dict[str, Any] = Depends(require_admin),
) -> UserDetail:
    """Update role, password, or active status of a user."""
    if body.role is not None and body.role not in {"user", "admin"}:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="role must be 'user' or 'admin'",
        )
    # Same rule as create: an empty password is never accepted, here as a
    # reset either.
    if body.password is not None:
        if not body.password:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="password must not be empty",
            )
        _validate_password_strength(body.password)

    # Prevent self-demotion: admin cannot demote themselves to user or
    # deactivate their own account. They can still change their password.
    if user_id == admin["id"] and (body.role == "user" or body.is_active is False):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cannot demote or deactivate your own account",
        )

    kwargs: dict[str, Any] = {}
    if body.password is not None:
        kwargs["password"] = body.password
    if body.role is not None:
        kwargs["role"] = body.role
    if body.is_active is not None:
        kwargs["is_active"] = body.is_active
    removes_admin = body.role == "user" or body.is_active is False

    def _update() -> UserDetail | None:
        with db_session() as db:
            if removes_admin:
                _guard_last_active_admin(db, user_id)
            user = update_user(db, user_id, **kwargs)
            if user is None:
                return None
            return _user_to_detail(db, user)

    try:
        # Blocking sqlite plus, on a password change, a slow KDF — threadpool.
        updated = await asyncio.to_thread(_update)
    except PasswordTooLongError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc
    if updated is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="User not found",
        )
    return updated


@router.delete("/users/{user_id}", summary="Delete a user (admin only)", status_code=204)
async def delete_user_endpoint(
    user_id: str,
    admin: dict[str, Any] = Depends(require_admin),
) -> None:
    """Delete a user.  An admin cannot delete their own account."""
    if user_id == admin["id"]:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cannot delete your own account",
        )

    def _delete() -> bool:
        with db_session() as db:
            # Deleting another (last) active admin is the same lock-out as
            # demoting them, and the same concurrent pair of deletes gets past
            # the self-delete check above: guard it inside the transaction.
            _guard_last_active_admin(db, user_id)
            return delete_user(db, user_id)

    deleted = await asyncio.to_thread(_delete)
    if not deleted:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="User not found",
        )


# ---------------------------------------------------------------------------
# Managed skills
# ---------------------------------------------------------------------------


class SkillContentUpdate(BaseModel):
    content: str


class SkillBulkAction(BaseModel):
    names: list[str]
    action: Literal["enable", "disable", "delete"]


class SkillBulkResult(BaseModel):
    applied: list[str]
    missing: list[str]
    skills: list[ManagedSkill]


@router.get("/skills", summary="List managed skills (admin only)")
async def list_managed_skills(
    admin: dict[str, Any] = Depends(require_admin),
) -> list[ManagedSkill]:
    # Scanning both skill directories and parsing frontmatter is blocking I/O;
    # keep it off the event loop.
    return await asyncio.to_thread(lambda: _skill_manager().list_skills())


# NOTE: keep this registered ahead of the "/skills/{name}/..." routes below.
# It does not collide today (different segment count), but a future refactor to
# a bare "/skills/{name}" would shadow it, and the failure would be silent.
@router.get("/skills/usage", summary="Skill usage statistics (admin only)")
def get_skill_usage(
    days: int = 30,
    refresh: bool = False,
    admin: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    """Usage counts reconstructed from session wire logs.

    Defined with ``def`` rather than ``async def`` on purpose: the scan is
    blocking I/O, so FastAPI runs it in the threadpool instead of stalling the
    event loop.
    """
    return build_skill_usage(days=days, refresh=refresh, manager=_skill_manager())


@router.get("/skills/{name}/files/{relative_path:path}", summary="Read a skill file")
def read_managed_skill_file(
    name: str,
    relative_path: str,
    admin: dict[str, Any] = Depends(require_admin),
) -> dict[str, str]:
    try:
        return {
            "name": name,
            "file": relative_path,
            "content": _skill_manager().read_file(name, relative_path),
        }
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Skill not found") from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Skill file not found") from exc
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.put("/skills/{name}/skill-md", summary="Edit a skill with copy-on-write")
async def update_managed_skill(
    name: str,
    body: SkillContentUpdate,
    admin: dict[str, Any] = Depends(require_admin),
) -> ManagedSkill:
    try:
        # Copy-on-write copies the skill tree on disk; off the event loop.
        # Construct the manager inside the worker thread too: its constructor
        # recovers leftover backups with blocking filesystem I/O.
        return await asyncio.to_thread(lambda: _skill_manager().write_skill_md(name, body.content))
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Skill not found") from exc
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/skills/upload", status_code=201, summary="Upload a managed skill")
async def upload_managed_skill(
    file: UploadFile = File(...),
    replace: bool = False,
    admin: dict[str, Any] = Depends(require_admin),
) -> ManagedSkill:
    # The `+ 1` was already here to detect an oversized upload, but nothing
    # looked at the length: read(n) does not raise, it just stops at n. A
    # multi-gigabyte upload was silently truncated to 20 MiB and then
    # installed — a corrupt archive, or half a skill file.
    data = await file.read(_MAX_SKILL_UPLOAD_BYTES + 1)
    if len(data) > _MAX_SKILL_UPLOAD_BYTES:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=f"Skill upload exceeds {_MAX_SKILL_UPLOAD_BYTES // (1024 * 1024)} MB",
        )
    try:
        if (file.filename or "").lower().endswith(".md"):
            return await asyncio.to_thread(
                lambda: _skill_manager().install_skill_md(data.decode("utf-8"), replace=replace)
            )
        return await asyncio.to_thread(
            lambda: _skill_manager().install_archive(data, replace=replace)
        )
    except FileExistsError as exc:
        raise HTTPException(status_code=409, detail=f"Skill already exists: {exc}") from exc
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


# Registered ahead of "/skills/{name}/..." for the same reason as
# "/skills/usage": a single fixed segment must never be reachable as a name.
@router.post("/skills/bulk", summary="Apply one action to many skills at once")
async def bulk_managed_skills(
    body: SkillBulkAction,
    admin: dict[str, Any] = Depends(require_admin),
) -> SkillBulkResult:
    """Enable, disable, or delete a whole set of skills in one state write."""

    def _apply() -> SkillBulkResult:
        manager = _skill_manager()
        result = manager.bulk_action(body.names, body.action)
        return SkillBulkResult(
            applied=list(result.applied),
            missing=list(result.missing),
            skills=manager.list_skills(),
        )

    try:
        # Recursive deletes and a full directory rescan; off the event loop.
        return await asyncio.to_thread(_apply)
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _state_writing_skill_action(manager: SkillManager, name: str, action: str) -> ManagedSkill:
    """Check, act and re-read while holding the skill's own lock.

    ``enable``/``disable`` write skill-state.json unconditionally, so an
    unknown name must 404 here, not after the state file has already been
    changed. A plain check-then-act does not hold: a concurrent delete (which
    removes the directory under the skill lock, then writes the state) can drop
    the skill between the check and the write, and the state then records a
    skill that no longer exists before the trailing ``get`` answers 404.
    Holding the skill lock across all three steps serializes with delete and
    bulk delete; the state lock that ``enable``/``disable`` take inside is
    acquired after it, the same order SkillManager itself uses.
    """
    try:
        lock_key: str | None = manager._resolve_directory_key(name)
    except ValueError:
        lock_key = None
    if lock_key is None:
        manager.get(name)
        getattr(manager, action)(name)
        return manager.get(name)
    with manager._mutation_lock(lock_key):
        manager.get(name)
        getattr(manager, action)(name)
        return manager.get(name)


def _managed_skill_action(name: str, action: str) -> ManagedSkill:
    manager = _skill_manager()
    try:
        # Resolve the skill before acting: enable/disable/restore write
        # skill-state.json unconditionally, so an unknown name must 404 here,
        # not after the state file has already been changed.
        if action in {"enable", "disable"}:
            return _state_writing_skill_action(manager, name, action)
        manager.get(name)
        getattr(manager, action)(name)
        return manager.get(name)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Skill not found") from exc
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/skills/{name}/enable")
async def enable_managed_skill(
    name: str, admin: dict[str, Any] = Depends(require_admin)
) -> ManagedSkill:
    return await asyncio.to_thread(_managed_skill_action, name, "enable")


@router.post("/skills/{name}/disable")
async def disable_managed_skill(
    name: str, admin: dict[str, Any] = Depends(require_admin)
) -> ManagedSkill:
    return await asyncio.to_thread(_managed_skill_action, name, "disable")


@router.post("/skills/{name}/restore")
async def restore_managed_skill(
    name: str, admin: dict[str, Any] = Depends(require_admin)
) -> ManagedSkill:
    return await asyncio.to_thread(_managed_skill_action, name, "restore")


@router.post("/skills/{name}/install-dependencies")
async def install_managed_skill_dependencies(
    name: str,
    admin: dict[str, Any] = Depends(require_admin),
) -> ManagedSkill:
    """Install the packages an uploaded skill's scripts need.

    An upload cannot carry them, so this is the step that makes such a skill
    runnable — explicit, rather than something an upload does on its own.
    """
    try:
        return await asyncio.to_thread(lambda: _skill_manager().install_dependencies(name))
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Skill not found") from exc
    except SkillDependencyError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except (OSError, ValueError) as exc:
        # Same rule as every sibling skill route: an invalid skill name
        # (ValueError) or an npm/pip spawn failure such as a permissions
        # error (OSError) is a 400, not an unhandled 500.
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.delete("/skills/{name}", status_code=204)
async def delete_managed_skill(name: str, admin: dict[str, Any] = Depends(require_admin)) -> None:
    try:
        # Recursive directory removal; off the event loop.
        await asyncio.to_thread(lambda: _skill_manager().delete(name))
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Skill not found") from exc
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


__all__ = ["router"]
