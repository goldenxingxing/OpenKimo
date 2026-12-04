"""CORS origin defaults for the actual web-server binding."""

from __future__ import annotations

import os
from unittest.mock import Mock, patch

import uvicorn
from fastapi.testclient import TestClient

import kimo_cli.web.app as app_module


def _run_server(monkeypatch, allowed_origins: str | None = None) -> tuple[Mock, str | None]:
    run = Mock()
    monkeypatch.setattr(uvicorn, "run", run)
    monkeypatch.setattr(app_module, "find_available_port", lambda host, port: 61234)
    # run_web_server configures the uvicorn factory through os.environ.
    with patch.dict(os.environ, clear=False):
        app_module.run_web_server(
            host="127.0.0.1",
            port=5494,
            open_browser=False,
            allowed_origins=allowed_origins,
        )
        configured_origins = os.environ.get(app_module.ENV_ALLOWED_ORIGINS)
    return run, configured_origins


def test_local_server_pins_cors_to_the_actual_bound_port(monkeypatch) -> None:
    run, configured_origins = _run_server(monkeypatch)

    assert configured_origins is not None
    origins = set(configured_origins.split(","))
    assert origins == {
        "http://localhost:61234",
        "http://127.0.0.1:61234",
        "http://[::1]:61234",
    }
    assert run.call_args.kwargs["port"] == 61234


def test_explicit_cors_origins_still_win(monkeypatch) -> None:
    _, configured_origins = _run_server(monkeypatch, allowed_origins="http://localhost:5173")

    assert configured_origins == "http://localhost:5173"


def test_create_app_local_origin_fallback_disables_credentials(monkeypatch) -> None:
    monkeypatch.delenv(app_module.ENV_ALLOWED_ORIGINS, raising=False)
    app = app_module.create_app(
        session_token=None,
        enforce_origin=False,
        lan_only=False,
        local_owner=False,
    )

    with TestClient(app) as client:
        response = client.get("/healthz", headers={"Origin": "http://localhost:65531"})

    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == "http://localhost:65531"
    assert "access-control-allow-credentials" not in response.headers


def test_create_app_explicit_origins_keep_credentials_and_reject_other_ports(
    monkeypatch,
) -> None:
    monkeypatch.delenv(app_module.ENV_ALLOWED_ORIGINS, raising=False)
    app = app_module.create_app(
        session_token=None,
        allowed_origins=["http://localhost:61234"],
        enforce_origin=False,
        lan_only=False,
        local_owner=False,
    )

    with TestClient(app) as client:
        allowed = client.get("/healthz", headers={"Origin": "http://localhost:61234"})
        rejected = client.get("/healthz", headers={"Origin": "http://localhost:65531"})

    assert allowed.headers["access-control-allow-origin"] == "http://localhost:61234"
    assert allowed.headers["access-control-allow-credentials"] == "true"
    assert "access-control-allow-origin" not in rejected.headers
