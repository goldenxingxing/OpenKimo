"""Config API access must fail closed when nobody is authenticated (C2222).

``_ensure_config_access`` used to let ``user is None`` through, so a deployment
with ``session_token=None`` and local owner off served ``GET /api/config/`` —
every provider's API key in plaintext — to any anonymous caller. Only provable
authenticated states may resolve to no user: a verified static session token
(marked by ``AuthMiddleware``) or explicit ``auth_disabled`` mode. The desktop
local owner still resolves to the admin user, on loopback peers only.
"""

from __future__ import annotations

from types import SimpleNamespace

from fastapi.testclient import TestClient

from kimo_cli.web.api import config as config_api
from kimo_cli.web.app import create_app

_LOOPBACK = ("127.0.0.1", 50000)
_REMOTE = ("10.0.0.5", 50000)


class _StubRunner:
    async def apply_compaction_ratio(self, _ratio: float) -> list[str]:
        return []

    async def restart_running_workers(self, **_kwargs: object) -> SimpleNamespace:
        return SimpleNamespace(restarted_session_ids=[], skipped_busy_session_ids=[])


def _stub_config_io(monkeypatch) -> None:
    """Keep PATCH away from config.toml and the real worker pool."""
    monkeypatch.setattr(config_api, "_apply_global_config_update", lambda _request: False)
    monkeypatch.setattr(
        config_api,
        "_build_global_config",
        lambda *a, **kw: config_api.GlobalConfig(
            default_model="", default_thinking=False, compaction_trigger_ratio=0.7, models=[]
        ),
    )


def _client(app, peer=_LOOPBACK) -> TestClient:
    return TestClient(app, client=peer)


def test_anonymous_request_is_rejected_by_config_get_and_patch(monkeypatch) -> None:
    _stub_config_io(monkeypatch)
    app = create_app(session_token=None, local_owner=False)
    app.state.runner = _StubRunner()
    client = _client(app)

    assert client.get("/api/config/").status_code == 401
    assert client.patch("/api/config/", json={}).status_code == 401


def test_static_token_can_still_read_and_patch_config(monkeypatch) -> None:
    _stub_config_io(monkeypatch)
    app = create_app(session_token="the-token", local_owner=False)
    app.state.runner = _StubRunner()
    headers = {"Authorization": "Bearer the-token"}
    client = _client(app)

    assert client.get("/api/config/").status_code == 401
    assert client.get("/api/config/", headers=headers).status_code == 200
    assert client.patch("/api/config/", json={}, headers=headers).status_code == 200


def test_local_owner_can_still_read_and_patch_config(monkeypatch) -> None:
    _stub_config_io(monkeypatch)
    app = create_app(session_token=None, local_owner=True)
    with _client(app) as client:
        assert app.state.local_owner is not None
        assert client.get("/api/config/").status_code == 200
        assert client.patch("/api/config/", json={}).status_code == 200


def test_remote_peer_cannot_use_local_owner_on_config(monkeypatch) -> None:
    _stub_config_io(monkeypatch)
    app = create_app(session_token=None, local_owner=True)
    with _client(app, peer=_REMOTE) as client:
        assert client.get("/api/config/").status_code == 401


def test_explicit_auth_disabled_mode_still_serves_config(monkeypatch) -> None:
    _stub_config_io(monkeypatch)
    app = create_app(session_token=None, local_owner=False, auth_disabled=True)
    with _client(app) as client:
        assert client.get("/api/config/").status_code == 200
