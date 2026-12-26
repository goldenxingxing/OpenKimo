"""Regression tests for im/api.py items of OCR fix package pkg_001.

Covers: C2223 (IM management endpoints require an admin) and C1253 (approving
a pending sender whitelists and clears pending in one transaction).
"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from kimo_cli.web.db.database import init_db
from kimo_cli.web.im import api as im_api
from kimo_cli.web.im import db
from kimo_cli.web.user_auth import require_admin


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setenv("KIMO_SHARE_DIR", str(tmp_path))
    monkeypatch.setenv("KIMO_USE_CONTAINERS", "false")
    monkeypatch.delenv("KIMO_WEB_SESSION_TOKEN", raising=False)
    monkeypatch.setenv("KIMO_INITIAL_ADMIN_PASSWORD", "im-fix-test-password")
    init_db()

    from kimo_cli.web.app import create_app

    # Admin endpoints rely on local-owner mode from the desktop env; the owner
    # is granted only to a loopback peer, not TestClient's "testclient" default.
    with TestClient(create_app(local_owner=True), client=("127.0.0.1", 50000)) as c:
        yield c


# ------------------------------------------------------------------- C2223


def test_c2223_router_requires_admin() -> None:
    dep_calls = [d.dependency for d in im_api.router.dependencies]
    assert require_admin in dep_calls


def test_c2223_mounted_app_carries_the_admin_gate() -> None:
    from kimo_cli.web.app import create_app

    app = create_app()
    im_routes = [r for r in app.routes if getattr(r, "path", "").startswith("/api/im/")]
    assert im_routes
    for route in im_routes:
        deps = [getattr(d, "call", None) for d in route.dependant.dependencies]
        assert require_admin in deps, route.path + " is not admin-gated"


# ------------------------------------------------------------------- C1253


def test_c1253_approve_is_a_single_transaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("KIMO_SHARE_DIR", str(tmp_path))
    init_db()
    row = db.create_channel(type="feishu", name="c")
    db.record_pending(row.id, "ou_stranger", "陌生人")

    im_api._approve_pending_tx(row.id, "ou_stranger")  # noqa: SLF001

    assert db.get_whitelist(row.id) == ["ou_stranger"]
    assert [p["external_id"] for p in db.list_pending(row.id)] == []
    # Idempotent on a second call (nothing pending, still whitelisted once).
    im_api._approve_pending_tx(row.id, "ou_stranger")  # noqa: SLF001
    assert db.get_whitelist(row.id) == ["ou_stranger"]


def test_c1253_endpoint_uses_the_transactional_helper(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    channel_id = client.post("/api/im/channels", json={"type": "feishu", "name": "p"}).json()["id"]
    calls: list[tuple[int, str]] = []

    real = im_api._approve_pending_tx  # noqa: SLF001

    def spy(cid: int, external_id: str) -> None:
        calls.append((cid, external_id))
        real(cid, external_id)

    monkeypatch.setattr(im_api, "_approve_pending_tx", spy)

    db.record_pending(channel_id, "ou_stranger", "陌生人")
    resp = client.post(f"/api/im/channels/{channel_id}/pending/ou_stranger/approve")

    assert resp.status_code == 204, resp.text
    assert calls == [(channel_id, "ou_stranger")]
    assert client.get(f"/api/im/channels/{channel_id}/whitelist").json()["open_ids"] == [
        "ou_stranger"
    ]
    assert client.get(f"/api/im/channels/{channel_id}/pending").json() == []
