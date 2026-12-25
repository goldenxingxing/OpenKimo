"""Regression tests for OCR pkg_046: admin last-active-admin and skill state races.

- enable/disable must not leave a deletable skill recorded in skill-state.json
  when a concurrent delete slips between the existence check and the write.
- no admin write may leave the deployment with zero active admins, even when
  the request's admin identity went stale concurrently.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from kimo_cli.skill.manager import SkillManager
from kimo_cli.web.api import admin
from kimo_cli.web.db.crud import create_user, get_user_by_id, list_users, update_user
from kimo_cli.web.db.database import db_session, init_db
from kimo_cli.web.user_auth import require_admin


def _client(identity: dict[str, Any]) -> TestClient:
    app = FastAPI()
    app.include_router(admin.router)
    app.dependency_overrides[require_admin] = lambda: identity
    return TestClient(app)


def _make_builtin_skill(root: Path, name: str) -> None:
    directory = root / name
    directory.mkdir(parents=True)
    (directory / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: {name}\n---\n", encoding="utf-8"
    )


# ---------------------------------------------------------------------------
# enable/disable: existence check and state write are one critical section
# ---------------------------------------------------------------------------


def test_enable_does_not_dirty_state_when_skill_is_deleted_concurrently(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    builtin = tmp_path / "builtin"
    writable = tmp_path / "skill"
    _make_builtin_skill(builtin, "factory")
    manager = SkillManager(builtin, writable)
    monkeypatch.setattr(admin, "_skill_manager", lambda: manager)

    entered = threading.Event()
    real_get = SkillManager.get
    first_call = {"done": False}

    def slow_get(self: SkillManager, name: str) -> Any:
        result = real_get(self, name)
        if not first_call["done"]:
            first_call["done"] = True
            # Signal the competing delete, then give it time to run: with a
            # check-then-act sequence it lands right here, between the
            # pre-check and enable's unconditional state write.
            entered.set()
            time.sleep(0.4)
        return result

    deleted = threading.Event()

    def delete_concurrently() -> None:
        entered.wait(5)
        manager.delete("factory")
        deleted.set()

    deleter = threading.Thread(target=delete_concurrently)
    deleter.start()
    monkeypatch.setattr(SkillManager, "get", slow_get)
    try:
        response = _client({"id": "admin", "username": "admin", "role": "admin"}).post(
            "/api/admin/skills/factory/enable"
        )
    finally:
        deleter.join(timeout=5)

    assert response.status_code == 200
    assert deleted.is_set()
    state = manager._load_state()
    # The enable finished first and the delete's state write is the last one:
    # the tombstone stands, instead of enable's stale write clearing it while
    # the endpoint still answered 404.
    assert "factory" in state["deleted"]


# ---------------------------------------------------------------------------
# admin writes: the last active admin cannot be removed
# ---------------------------------------------------------------------------


@pytest.fixture
def two_admins(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, Any]]:
    monkeypatch.setenv("KIMO_SHARE_DIR", str(tmp_path / "share"))
    init_db()
    with db_session() as db:
        second = create_user(db, "second", "secret12", "admin")
        seeded = next(u for u in list_users(db) if u["username"] == "admin")
    yield {"seeded": seeded, "second": second}


def test_patch_refuses_to_demote_or_deactivate_the_last_active_admin(
    two_admins: dict[str, Any],
) -> None:
    seeded = two_admins["seeded"]
    second = two_admins["second"]
    # The requesting admin was deactivated concurrently, after require_admin
    # had already accepted it — the stale identity other admins would have
    # seen. `second` is now the only active admin.
    with db_session() as db:
        update_user(db, seeded["id"], is_active=False)

    client = _client(seeded)
    for body in ({"role": "user"}, {"is_active": False}):
        response = client.patch(f"/api/admin/users/{second['id']}", json=body)
        assert response.status_code == 409, body

    with db_session() as db:
        still = get_user_by_id(db, second["id"])
    assert still is not None
    assert still["role"] == "admin"
    assert still["is_active"] == 1


def test_delete_refuses_to_remove_the_last_active_admin(
    two_admins: dict[str, Any],
) -> None:
    seeded = two_admins["seeded"]
    second = two_admins["second"]
    with db_session() as db:
        update_user(db, seeded["id"], is_active=False)

    client = _client(seeded)
    refused = client.delete(f"/api/admin/users/{second['id']}")
    assert refused.status_code == 409
    with db_session() as db:
        assert get_user_by_id(db, second["id"]) is not None

    # With another active admin around again the delete goes through.
    with db_session() as db:
        update_user(db, seeded["id"], is_active=True)
    allowed = client.delete(f"/api/admin/users/{second['id']}")
    assert allowed.status_code == 204
    with db_session() as db:
        assert get_user_by_id(db, second["id"]) is None


def test_patch_still_allows_removing_an_admin_while_another_stays_active(
    two_admins: dict[str, Any],
) -> None:
    seeded = two_admins["seeded"]
    second = two_admins["second"]
    client = _client(seeded)
    response = client.patch(f"/api/admin/users/{second['id']}", json={"is_active": False})
    assert response.status_code == 200
    assert response.json()["is_active"] is False

    with db_session() as db:
        admins = [u for u in list_users(db) if u["role"] == "admin" and u["is_active"]]
    assert [u["id"] for u in admins] == [seeded["id"]]
