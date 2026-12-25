"""Phase 2 batch 4c: non-loopback vis bind restricts writes/import to loopback (C2086)."""

from __future__ import annotations

import os

import pytest
from fastapi.testclient import TestClient

from kimo_cli.vis.app import create_app

_ENV_REMOTE = "KIMO_VIS_RESTRICT_REMOTE_WRITES"
_ENV_OPEN_IN = "KIMO_VIS_RESTRICT_OPEN_IN"
_LOOPBACK = ("127.0.0.1", 50000)
_REMOTE = ("10.0.0.5", 50000)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv(_ENV_REMOTE, raising=False)
    monkeypatch.delenv(_ENV_OPEN_IN, raising=False)


def test_remote_client_cannot_import_or_delete_when_restricted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(_ENV_REMOTE, "1")
    app = create_app()
    assert app.state.restrict_remote_writes is True
    with TestClient(app, client=_REMOTE) as client:
        imported = client.post(
            "/api/vis/sessions/import",
            files={"file": ("x.zip", b"not-a-zip", "application/zip")},
        )
        deleted = client.delete("/api/vis/sessions/abc/def")
        # Even a malformed request must be rejected by the guard, not parsed.
        assert imported.status_code == 403
        assert deleted.status_code == 403


def test_loopback_client_keeps_write_access_when_restricted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(_ENV_REMOTE, "1")
    app = create_app()
    with TestClient(app, client=_LOOPBACK) as client:
        # Passes the guard and reaches the route (400 for the bogus archive).
        imported = client.post(
            "/api/vis/sessions/import",
            files={"file": ("x.zip", b"not-a-zip", "application/zip")},
        )
        assert imported.status_code != 403


def test_remote_client_can_still_read(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(_ENV_REMOTE, "1")
    app = create_app()
    with TestClient(app, client=_REMOTE) as client:
        assert client.get("/healthz").status_code == 200
        stats = client.get("/api/vis/statistics")
        assert stats.status_code != 403


def test_restriction_is_off_by_default_so_tests_and_local_use_still_write() -> None:
    app = create_app()
    assert app.state.restrict_remote_writes is False
    with TestClient(app, client=_REMOTE) as client:
        imported = client.post(
            "/api/vis/sessions/import",
            files={"file": ("x.zip", b"not-a-zip", "application/zip")},
        )
        # No remote-write guard: the import route parses the archive and
        # rejects it as invalid (not 403).
        assert imported.status_code != 403


def test_open_in_restriction_flag_is_preserved(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(_ENV_OPEN_IN, "1")
    app = create_app()
    assert app.state.restrict_open_in is True
    with TestClient(app, client=_LOOPBACK) as client:
        response = client.post("/api/open-in", json={"app": "finder", "path": "/tmp"})
    assert response.status_code in {404, 405}
    assert os.environ.get(_ENV_OPEN_IN) == "1"
