"""Regression tests for the OCR fix package pkg_018 (OAuth manager)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from aiohttp import web

from kimo_cli.auth import oauth as oauth_mod
from kimo_cli.auth.oauth import OAuthError, OAuthManager, OAuthToken
from kimo_cli.config import Config


def _make_manager() -> OAuthManager:
    return OAuthManager(Config(is_from_default_location=False, providers={}))


# --------------------------------------------------------------------------- #
# C0777: token endpoint responses are validated before building credentials
# --------------------------------------------------------------------------- #


def test_from_response_rejects_missing_or_non_string_access_token() -> None:
    with pytest.raises(OAuthError):
        OAuthToken.from_response({"expires_in": 3600, "token_type": "Bearer"})
    with pytest.raises(OAuthError):
        OAuthToken.from_response({"access_token": None, "expires_in": 3600})
    with pytest.raises(OAuthError):
        OAuthToken.from_response({"access_token": 123, "expires_in": 3600})


def test_from_response_rejects_non_numeric_expires_in() -> None:
    with pytest.raises(OAuthError):
        OAuthToken.from_response({"access_token": "k", "expires_in": "soon"})


def test_from_response_allows_omitted_refresh_token_scope_and_token_type() -> None:
    token = OAuthToken.from_response({"access_token": "k", "expires_in": 3600})
    assert token.access_token == "k"
    assert token.refresh_token == ""
    assert token.scope == ""
    assert token.token_type == "Bearer"


# --------------------------------------------------------------------------- #
# C0780: the refresh threshold never exceeds a short token lifetime
# --------------------------------------------------------------------------- #


def test_refresh_threshold_stays_below_short_lifetimes() -> None:
    assert oauth_mod._refresh_threshold(120) < 120
    assert oauth_mod._refresh_threshold(10) < 10
    # Long-lived tokens keep the configured ratio.
    assert oauth_mod._refresh_threshold(3600) == pytest.approx(1800)


# --------------------------------------------------------------------------- #
# C0778 / C0779: corrupted stored credentials read as "no token", not a crash
# --------------------------------------------------------------------------- #


def test_load_from_file_survives_non_utf8_and_bad_fields(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(oauth_mod, "_credentials_path", lambda key: tmp_path / f"{key}.json")
    path = tmp_path / "p.json"

    path.write_bytes(b"\xff\xfe\x00not utf8")
    assert oauth_mod._load_from_file("p") is None

    path.write_text(
        json.dumps({"access_token": "a", "refresh_token": "r", "expires_at": "never"}),
        encoding="utf-8",
    )
    assert oauth_mod._load_from_file("p") is None


def test_load_from_keyring_survives_bad_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    raw = json.dumps({"access_token": "a", "refresh_token": "r", "expires_at": "never"})
    monkeypatch.setattr(oauth_mod.keyring, "get_password", lambda service, key: raw)
    assert oauth_mod._load_from_keyring("p") is None


# --------------------------------------------------------------------------- #
# C0776: a non-object error body stays on the retryable path
# --------------------------------------------------------------------------- #


async def test_refresh_token_treats_json_null_error_body_as_retryable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = web.Application()

    async def token_handler(_request: web.Request) -> web.Response:
        return web.Response(body=b"null", status=502, content_type="application/json")

    app.router.add_post("/api/oauth/token", token_handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    try:
        port = runner.addresses[0][1]
        monkeypatch.setenv("KIMO_OAUTH_HOST", f"http://127.0.0.1:{port}")
        # OAuthError (retried then reported) instead of AttributeError from
        # calling .get() on None.
        with pytest.raises(OAuthError):
            await oauth_mod.refresh_token("old-refresh", max_retries=1)
    finally:
        await runner.cleanup()


async def test_refresh_token_keeps_previous_refresh_token_when_omitted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = web.Application()

    async def token_handler(_request: web.Request) -> web.Response:
        return web.Response(
            body=json.dumps({"access_token": "new-access", "expires_in": 3600}).encode(),
            status=200,
            content_type="application/json",
        )

    app.router.add_post("/api/oauth/token", token_handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    try:
        port = runner.addresses[0][1]
        monkeypatch.setenv("KIMO_OAUTH_HOST", f"http://127.0.0.1:{port}")
        token = await oauth_mod.refresh_token("old-refresh", max_retries=1)
        assert token.access_token == "new-access"
        assert token.refresh_token == "old-refresh"
    finally:
        await runner.cleanup()


# --------------------------------------------------------------------------- #
# C0079: refreshing() must not swallow an outer cancellation
# --------------------------------------------------------------------------- #


async def test_refreshing_propagates_outer_cancellation(monkeypatch: pytest.MonkeyPatch) -> None:
    manager = _make_manager()
    original_gather = asyncio.gather
    outer: asyncio.Task[None] | None = None

    async def cancel_during_cleanup(*aws: object, **kwargs: object) -> object:
        assert outer is not None
        outer.cancel()
        return await original_gather(*aws, **kwargs)  # type: ignore[arg-type]

    async def run() -> None:
        async with manager.refreshing(object()):  # type: ignore[arg-type]
            pass

    outer = asyncio.create_task(run())
    monkeypatch.setattr(oauth_mod.asyncio, "gather", cancel_during_cleanup)
    with pytest.raises(asyncio.CancelledError):
        await outer
