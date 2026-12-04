"""Regression tests for the ninth-batch backend medium findings.

Covers: admin create-user persisting the stripped username, open-in
resolve never anchoring a relative variant at the server CWD, and
``_is_temp_work_dir`` recognising real temp locations by path components
instead of a bare ``/tmp`` substring.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from kimo_cli.web.api import admin
from kimo_cli.web.api import open_in as open_in_api
from kimo_cli.web.api import sessions as sessions_api
from kimo_cli.web.db import crud
from kimo_cli.web.db.database import db_session, init_db
from kimo_cli.web.user_auth import require_admin

# ---------------------------------------------------------------------------
# 1: admin create-user stores the stripped username
# ---------------------------------------------------------------------------


@pytest.fixture
def admin_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("KIMO_SHARE_DIR", str(tmp_path / "share"))
    init_db()

    async def fake_admin() -> dict[str, Any]:
        return {"id": "admin-id", "username": "admin", "role": "admin"}

    app = FastAPI()
    app.include_router(admin.router)
    app.dependency_overrides[require_admin] = fake_admin
    with TestClient(app) as client:
        yield client


def test_create_user_persists_the_stripped_username(admin_client) -> None:
    client = admin_client
    created = client.post("/api/admin/users", json={"username": "  bob  ", "password": "secret12"})
    assert created.status_code == 201
    assert created.json()["username"] == "bob"

    with db_session() as db:
        stored = [u["username"] for u in crud.list_users(db)]
    assert "bob" in stored
    assert "  bob  " not in stored


def test_create_user_padded_duplicate_conflicts_with_stored_name(admin_client) -> None:
    client = admin_client
    first = client.post("/api/admin/users", json={"username": "carol", "password": "secret12"})
    assert first.status_code == 201
    duplicate = client.post(
        "/api/admin/users", json={"username": "  carol ", "password": "secret12"}
    )
    assert duplicate.status_code == 409


def test_create_user_rejects_whitespace_only_username(admin_client) -> None:
    client = admin_client
    response = client.post("/api/admin/users", json={"username": "   ", "password": "secret12"})
    assert response.status_code == 400


# ---------------------------------------------------------------------------
# 2: open-in resolve never anchors a relative variant at the server CWD
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_resolve_relative_variant_ignores_cwd_collision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A same-named file under the server CWD must not win over the
    work-dir search for a relative mention."""
    monkeypatch.setattr(open_in_api, "_mdfind_matches", lambda query: [])
    cwd_dir = tmp_path / "server-cwd"
    cwd_dir.mkdir()
    decoy = cwd_dir / "report.md"
    decoy.write_text("decoy", encoding="utf-8")
    monkeypatch.chdir(cwd_dir)

    work_dir = tmp_path / "work"
    nested = work_dir / "output"
    nested.mkdir(parents=True)
    real = nested / "report.md"
    real.write_text("real", encoding="utf-8")

    response = await open_in_api.resolve_path(
        open_in_api.ResolvePathRequest(path="report.md", work_dir=str(work_dir))
    )

    assert response.found is True
    assert response.resolved == str(real.resolve())
    assert response.resolved != str(decoy.resolve())


@pytest.mark.anyio
async def test_resolve_relative_variant_anchors_at_work_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A relative mention resolves directly under the work directory."""
    monkeypatch.setattr(open_in_api, "_mdfind_matches", lambda query: [])
    work_dir = tmp_path / "work"
    sub = work_dir / "docs"
    sub.mkdir(parents=True)
    real = sub / "notes.md"
    real.write_text("notes", encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    response = await open_in_api.resolve_path(
        open_in_api.ResolvePathRequest(path="docs/notes.md", work_dir=str(work_dir))
    )

    assert response.found is True
    assert response.resolved == str(real.resolve())


@pytest.mark.anyio
async def test_resolve_absolute_literal_still_wins(tmp_path: Path) -> None:
    """The absolute literal form still takes the direct hit, unchanged."""
    file_path = tmp_path / "report.md"
    file_path.write_text("# hi", encoding="utf-8")

    response = await open_in_api.resolve_path(
        open_in_api.ResolvePathRequest(path=str(file_path), work_dir=str(tmp_path))
    )

    assert response.found is True
    assert response.resolved == str(file_path.resolve())


# ---------------------------------------------------------------------------
# 3: _is_temp_work_dir matches real temp locations by components
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "path",
    [
        "/tmp",
        "/tmp/abc123",
        "/var/tmp/build-42",
        "/private/tmp/xyz",
        "/private/var/tmp/xyz",
        "/var/folders/abc/def/T",
        "/private/var/folders/abc/def/T",
        "/home/user/.cache/pip",
        "C:\\Temp\\repo",
        "c:\\temp\\repo",
        "C:\\Users\\u\\AppData\\Local\\Temp\\repo",
    ],
)
def test_is_temp_work_dir_recognises_real_temp_locations(path: str) -> None:
    assert sessions_api._is_temp_work_dir(path) is True


@pytest.mark.parametrize(
    "path",
    [
        "/home/user/tmp_project",
        "/data/tmpfiles",
        "C:\\tmp2\\repo",
        "/home/user/tmp",
        "/tmpfoo/work",
        "/var/tmpfiles/build",
    ],
)
def test_is_temp_work_dir_keeps_tmp_substring_paths(path: str) -> None:
    assert sessions_api._is_temp_work_dir(path) is False


def test_get_work_dirs_keeps_tmp_substring_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """End-to-end: legit ``tmp``-substring dirs survive the picker filter."""
    # pytest's tmp_path lives under the platform temp root (``/tmp`` on Linux
    # runners, ``/var/folders`` on macOS, ``AppData/Local/Temp`` on Windows), which
    # the temp detection treats as genuinely throwaway. Park the project dir on a
    # sibling of the cwd (never a temp location on any platform) and make the
    # anchored temp root a sibling of that, so the outcome does not depend on
    # where pytest's tmp_path happens to live. A bare ``tmp`` substring in a
    # legitimate path must not be treated as a temp location.
    import shutil

    from kimo_cli.metadata import Metadata, WorkDirMeta

    base = Path.cwd() / f".tmp_wd_test_{uuid4().hex[:8]}"
    base.mkdir()
    keep = base / "tmp_project"
    keep.mkdir()
    temp_root = base / "sys-temp"
    temp_root.mkdir()
    try:
        monkeypatch.setattr(sessions_api, "_POSIX_TEMP_ROOTS", (str(temp_root),))
        monkeypatch.setattr(
            sessions_api,
            "load_metadata",
            lambda: Metadata(
                work_dirs=[
                    WorkDirMeta(path=str(keep)),
                    WorkDirMeta(path=str(temp_root / "definitely-temp")),
                ]
            ),
        )
        sessions_api.invalidate_work_dirs_cache()

        result = sessions_api._get_work_dirs_sync(None)

        assert str(keep) in result
        assert str(temp_root / "definitely-temp") not in result
    finally:
        shutil.rmtree(base, ignore_errors=True)
