"""Regression tests for F12 auth fixes (R54, R58, R59)."""

from __future__ import annotations

import time
from pathlib import Path

import pytest
from aiohttp import web

from kimo_cli.auth import oauth as oauth_mod
from kimo_cli.auth import platforms as platforms_mod
from kimo_cli.auth.oauth import OAuthManager, OAuthToken, load_tokens
from kimo_cli.config import Config, LLMProvider, OAuthRef


def _oauth_token() -> OAuthToken:
    return OAuthToken(
        access_token="keyring-access",
        refresh_token="keyring-refresh",
        expires_at=time.time() + 3600,
        scope="all",
        token_type="Bearer",
        expires_in=3600,
    )


def test_failed_keyring_to_file_migration_keeps_keyring_ref(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R54: if _save_to_file fails, config must keep the keyring ref and still load tokens."""
    ref = OAuthRef(storage="keyring", key="oauth/test-key")
    config = Config(
        is_from_default_location=False,
        providers={
            "p": LLMProvider(
                type="openai_legacy",
                base_url="https://example.test",
                api_key="sk-fallback",
                oauth=ref,
            )
        },
    )

    monkeypatch.setattr(oauth_mod, "_credentials_dir", lambda: tmp_path)
    monkeypatch.setattr(oauth_mod, "_load_from_keyring", lambda key: _oauth_token())

    def fail_save(key: str, token: OAuthToken) -> None:
        raise OSError("read-only filesystem")

    real_save = oauth_mod._save_to_file
    monkeypatch.setattr(oauth_mod, "_save_to_file", fail_save)
    deleted: list[str] = []
    monkeypatch.setattr(oauth_mod, "_delete_from_keyring", lambda key: deleted.append(key))

    manager = OAuthManager(config)
    provider_ref = config.providers["p"].oauth
    assert provider_ref is not None
    assert provider_ref.storage == "keyring"
    # Subsequent loads still fall back to keyring and resolve the access token.
    loaded = load_tokens(provider_ref)
    assert loaded is not None and loaded.access_token == "keyring-access"
    assert manager.resolve_api_key(config.providers["p"].api_key, provider_ref) == "keyring-access"
    assert deleted == []

    # Once disk writes recover, a new manager migrates cleanly to file storage.
    monkeypatch.setattr(oauth_mod, "_save_to_file", real_save)
    recovered = OAuthManager(config)
    recovered_ref = config.providers["p"].oauth
    assert recovered_ref is not None and recovered_ref.storage == "file"
    assert recovered.get_cached_access_token(recovered_ref.key) == "keyring-access"
    assert (tmp_path / "test-key.json").exists()


async def test_non_finite_context_length_is_zero_and_does_not_abort_listing() -> None:
    """R58: NaN / +-Infinity context_length values become 0 without aborting other models."""
    assert platforms_mod._parse_context_length(float("nan")) == 0
    assert platforms_mod._parse_context_length(float("inf")) == 0
    assert platforms_mod._parse_context_length(float("-inf")) == 0
    assert platforms_mod._parse_context_length(float("1e400")) == 0
    assert platforms_mod._parse_context_length(128000) == 128000

    app = web.Application()

    async def models_handler(request: web.Request) -> web.Response:
        return web.Response(
            body=b'{"data": [{"id": "m-inf", "context_length": 1e400},{"id": "m-nan", "context_length": NaN},{"id": "m-ok", "context_length": 4096}]}',
            status=200,
            content_type="application/json",
        )

    app.router.add_get("/v1/models", models_handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    try:
        port = runner.addresses[0][1]
        platform = platforms_mod.Platform(id="p", name="p", base_url=f"http://127.0.0.1:{port}/v1")
        models = await platforms_mod.list_models(platform, "sk-test")
    finally:
        await runner.cleanup()

    assert [(m.id, m.context_length) for m in models] == [
        ("m-inf", 0),
        ("m-nan", 0),
        ("m-ok", 4096),
    ]


async def test_models_endpoint_with_text_plain_content_type_is_accepted() -> None:
    """R59: valid JSON served as text/plain must still parse instead of ContentTypeError."""
    app = web.Application()

    async def models_handler(request: web.Request) -> web.Response:
        return web.Response(
            body=b'{"data": [{"id": "m1", "context_length": "2048"}]}',
            status=200,
            content_type="text/plain",
        )

    app.router.add_get("/v1/models", models_handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    try:
        port = runner.addresses[0][1]
        platform = platforms_mod.Platform(id="p", name="p", base_url=f"http://127.0.0.1:{port}/v1")
        models = await platforms_mod.list_models(platform, "sk-test")
    finally:
        await runner.cleanup()

    assert len(models) == 1
    assert models[0].id == "m1"
    assert models[0].context_length == 2048
