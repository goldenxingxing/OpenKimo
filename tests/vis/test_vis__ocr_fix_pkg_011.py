"""Regression tests for OCR fix package pkg_011 (vis app env + cross-site guard)."""

from __future__ import annotations

import os
from typing import Any

import pytest
import uvicorn
from fastapi.testclient import TestClient

from kimo_cli.vis import app as vis_app
from kimo_cli.vis.app import create_app, run_vis_server

_ENV = "KIMO_VIS_RESTRICT_OPEN_IN"


def _noop_run_server(monkeypatch: pytest.MonkeyPatch, port: int = 5999) -> None:
    monkeypatch.setattr(vis_app, "find_available_port", lambda _host, _port: port)
    monkeypatch.setattr(vis_app, "print_banner", lambda _lines: None)
    monkeypatch.setattr(uvicorn, "run", lambda *args, **kwargs: None)


def test_local_mode_keeps_explicit_restrict_open_in(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(_ENV, "1")
    _noop_run_server(monkeypatch)

    run_vis_server(open_browser=False)

    assert os.environ[_ENV] == "1"
    application = create_app()
    assert application.state.restrict_open_in is True
    with TestClient(application) as client:
        response = client.post("/api/open-in", json={"app": "finder", "path": "/tmp"})
    assert response.status_code in {404, 405}


def test_local_mode_does_not_force_env_to_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(_ENV, raising=False)
    _noop_run_server(monkeypatch)

    run_vis_server(open_browser=False)

    assert _ENV not in os.environ
    assert create_app().state.restrict_open_in is False


def test_network_mode_still_restricts_open_in(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(_ENV, raising=False)
    _noop_run_server(monkeypatch)

    try:
        run_vis_server(open_browser=False, host="0.0.0.0")
        assert os.environ[_ENV] == "1"
        assert os.environ["KIMO_VIS_RESTRICT_REMOTE_WRITES"] == "1"
    finally:
        # The server intentionally leaves the public-mode flags in the process
        # environment; restore them so later create_app() calls stay unaffected.
        os.environ.pop(_ENV, None)
        os.environ.pop("KIMO_VIS_RESTRICT_REMOTE_WRITES", None)


def _post_open_in(client: TestClient, headers: dict[str, str] | None = None) -> Any:
    return client.post(
        "/api/open-in",
        json={"app": "finder", "path": "/definitely/missing/path"},
        headers=headers or {},
    )


def test_cross_site_origin_post_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(_ENV, raising=False)
    with TestClient(create_app()) as client:
        response = _post_open_in(client, {"Origin": "https://evil.example"})

    assert response.status_code == 403


def test_cross_site_fetch_metadata_post_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(_ENV, raising=False)
    with TestClient(create_app()) as client:
        response = _post_open_in(client, {"Sec-Fetch-Site": "cross-site"})

    assert response.status_code == 403


def test_same_origin_post_still_reaches_route(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(_ENV, raising=False)
    with TestClient(create_app()) as client:
        response = _post_open_in(client, {"Origin": "http://localhost:5495"})
        plain = _post_open_in(client)

    assert response.status_code != 403
    assert plain.status_code != 403


def test_cross_site_get_is_not_blocked(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(_ENV, raising=False)
    with TestClient(create_app()) as client:
        response = client.get("/healthz", headers={"Origin": "https://evil.example"})

    assert response.status_code == 200
