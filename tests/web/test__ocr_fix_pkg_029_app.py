"""OCR fix package pkg_029: web app token/caching regressions.

- C1239: run_web_server honours a pre-configured KIMO_WEB_SESSION_TOKEN.
- C1240: /assets/ responses that are SPA HTML keep their no-cache header.
- C2095: run_web_server does not copy the bearer token into os.environ.
"""

from __future__ import annotations

import os
from unittest.mock import Mock, patch

import pytest
import uvicorn
from fastapi.testclient import TestClient
from starlette.applications import Starlette
from starlette.responses import HTMLResponse, PlainTextResponse
from starlette.routing import Route

import kimo_cli.web.app as app_module


def _capture_run(monkeypatch: pytest.MonkeyPatch) -> Mock:
    run = Mock()
    monkeypatch.setattr(uvicorn, "run", run)
    monkeypatch.setattr(app_module, "find_available_port", lambda host, port: 61234)
    return run


def test_c1239_env_token_is_honoured(monkeypatch: pytest.MonkeyPatch) -> None:
    run = _capture_run(monkeypatch)
    with patch.dict(os.environ, {app_module.ENV_SESSION_TOKEN: "env-token"}, clear=False):
        app_module.run_web_server(host="127.0.0.1", port=5494, open_browser=False)
        app = run.call_args.args[0]()
        # A configured token means local-owner auto-login must stay off.
        assert os.environ.get(app_module.ENV_LOCAL_OWNER) == "0"

    with TestClient(app):
        assert app.state.session_token == "env-token"


def test_c2095_token_not_written_to_process_env(monkeypatch: pytest.MonkeyPatch) -> None:
    run = _capture_run(monkeypatch)
    env = {k: v for k, v in os.environ.items() if k != app_module.ENV_SESSION_TOKEN}
    env.pop(app_module.ENV_LOCAL_OWNER, None)
    with patch.dict(os.environ, env, clear=True):
        app_module.run_web_server(
            host="127.0.0.1",
            port=5494,
            open_browser=False,
            auth_token="secret-token",
        )
        # The token must not be readable from the shared environment by
        # worker/shell subprocesses.
        assert app_module.ENV_SESSION_TOKEN not in os.environ
        factory = run.call_args.args[0]
        assert not isinstance(factory, str)
        app = factory()

    with TestClient(app):
        assert app.state.session_token == "secret-token"


def _cached_app() -> Starlette:
    async def asset(_request):  # noqa: ANN001, ANN202
        return PlainTextResponse("console.log(1)", media_type="text/javascript")

    async def missing_asset(_request):  # noqa: ANN001, ANN202
        # Mimics the SPA fallback for an extensionless /assets/<name> miss.
        return HTMLResponse(
            "<html></html>",
            headers={"cache-control": "no-cache, no-store, must-revalidate"},
        )

    routes = [
        Route("/assets/app.js", asset),
        Route("/assets/{name}", missing_asset),
    ]
    app = Starlette(routes=routes)
    app.add_middleware(app_module._StaticCacheHeadersMiddleware)
    return app


def test_c1240_spa_html_under_assets_is_not_immutable() -> None:
    client = TestClient(_cached_app())

    asset = client.get("/assets/app.js")
    assert asset.status_code == 200
    assert "immutable" in asset.headers["cache-control"]

    html = client.get("/assets/nonexistent")
    assert html.status_code == 200
    assert "immutable" not in html.headers["cache-control"]
    assert html.headers["cache-control"] == "no-cache, no-store, must-revalidate"
