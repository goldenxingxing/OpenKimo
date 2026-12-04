import time
from unittest.mock import patch

import acp
import pytest
from pydantic import SecretStr

from kimo_cli.acp.server import ACPServer
from kimo_cli.auth.oauth import OAuthToken
from kimo_cli.config import LLMProvider, OAuthRef, get_default_config


@pytest.fixture
def server() -> ACPServer:
    """Create an ACPServer instance with mocked auth methods."""
    s = ACPServer()
    s._auth_methods = [
        acp.schema.AuthMethod(
            id="login",
            name="Test Login",
            description="Test description",
            field_meta={
                "terminal-auth": {
                    "type": "terminal",
                    "args": ["kimo", "login"],
                    "env": {},
                }
            },
        )
    ]
    return s


@pytest.fixture
def oauth_config():
    """A config with one OAuth-backed provider, so _check_auth actually inspects tokens.

    Since the Moonshot decoupling, authentication follows the configured providers:
    only providers carrying an ``OAuthRef`` count toward the token check.
    """
    cfg = get_default_config()
    cfg.providers["oauth-test"] = LLMProvider(
        type="openai_legacy",
        base_url="https://example.invalid/v1",
        api_key=SecretStr("test-key"),
        oauth=OAuthRef(storage="file", key="acp-test"),
    )
    return cfg


def _make_token(
    access_token: str = "valid_token_123",
    refresh_token: str = "refresh_123",
    expires_at: float | None = None,
) -> OAuthToken:
    if expires_at is None:
        expires_at = time.time() + 3600  # 1 hour from now
    return OAuthToken(
        access_token=access_token,
        refresh_token=refresh_token,
        expires_at=expires_at,
        scope="",
        token_type="Bearer",
    )


@pytest.mark.asyncio
async def test_check_auth_raises_when_no_token(server: ACPServer, oauth_config) -> None:
    """Test that _check_auth raises AUTH_REQUIRED when no token exists."""
    with (
        patch("kimo_cli.acp.server.load_config", return_value=oauth_config),
        patch("kimo_cli.acp.server.load_tokens", return_value=None),
    ):
        with pytest.raises(acp.RequestError) as exc_info:
            await server._check_auth()

        assert exc_info.value.code == -32000  # AUTH_REQUIRED error code


@pytest.mark.asyncio
async def test_check_auth_raises_when_token_has_no_access_token(
    server: ACPServer, oauth_config
) -> None:
    """Test that _check_auth raises AUTH_REQUIRED when token has no access_token."""
    token = _make_token(access_token="")

    with (
        patch("kimo_cli.acp.server.load_config", return_value=oauth_config),
        patch("kimo_cli.acp.server.load_tokens", return_value=token),
    ):
        with pytest.raises(acp.RequestError) as exc_info:
            await server._check_auth()

        assert exc_info.value.code == -32000


@pytest.mark.asyncio
async def test_check_auth_passes_when_valid_token(server: ACPServer, oauth_config) -> None:
    """Test that _check_auth passes when a valid token exists."""
    token = _make_token()

    with (
        patch("kimo_cli.acp.server.load_config", return_value=oauth_config),
        patch("kimo_cli.acp.server.load_tokens", return_value=token),
    ):
        # Should not raise
        await server._check_auth()


@pytest.mark.asyncio
async def test_check_auth_raises_when_token_expired_without_refresh(
    server: ACPServer, oauth_config
) -> None:
    """Test that _check_auth raises AUTH_REQUIRED when token expired and no refresh token."""
    token = _make_token(
        expires_at=time.time() - 100,  # expired 100 seconds ago
        refresh_token="",
    )

    with (
        patch("kimo_cli.acp.server.load_config", return_value=oauth_config),
        patch("kimo_cli.acp.server.load_tokens", return_value=token),
    ):
        with pytest.raises(acp.RequestError) as exc_info:
            await server._check_auth()

        assert exc_info.value.code == -32000


@pytest.mark.asyncio
async def test_check_auth_passes_when_token_expired_but_has_refresh(
    server: ACPServer, oauth_config
) -> None:
    """Test that _check_auth passes when token expired but refresh token is available.

    The background refresh mechanism will handle renewal.
    """
    token = _make_token(
        expires_at=time.time() - 100,  # expired
        refresh_token="refresh_123",
    )

    with (
        patch("kimo_cli.acp.server.load_config", return_value=oauth_config),
        patch("kimo_cli.acp.server.load_tokens", return_value=token),
    ):
        # Should not raise — background refresh will handle it
        await server._check_auth()


@pytest.mark.asyncio
async def test_check_auth_passes_when_expires_at_is_zero(server: ACPServer, oauth_config) -> None:
    """Test that expires_at=0 (no expiry info from server) is treated as valid.

    OAuthToken.from_dict() sets expires_at=0.0 when the response has no
    expires_at field. The code uses ``token.expires_at and ...`` so 0.0
    (falsy) skips the expiry check entirely.
    """
    token = _make_token(expires_at=0.0)

    with (
        patch("kimo_cli.acp.server.load_config", return_value=oauth_config),
        patch("kimo_cli.acp.server.load_tokens", return_value=token),
    ):
        # Should not raise
        await server._check_auth()


# ---------------------------------------------------------------------------
# authenticate() must agree with _check_auth()
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_authenticate_rejects_expired_token_without_refresh(
    server: ACPServer, oauth_config
) -> None:
    """authenticate('login') must reject an expired token with no refresh token,
    the same way _check_auth() does. Otherwise the client gets a false-success
    from authenticate, then immediately fails on new_session.
    """
    token = _make_token(
        expires_at=time.time() - 100,
        refresh_token="",
    )

    with (
        patch("kimo_cli.acp.server.load_config", return_value=oauth_config),
        patch("kimo_cli.acp.server.load_tokens", return_value=token),
    ):
        with pytest.raises(acp.RequestError) as exc_info:
            await server.authenticate(method_id="login")

        assert exc_info.value.code == -32000


@pytest.mark.asyncio
async def test_authenticate_accepts_valid_token(server: ACPServer, oauth_config) -> None:
    """authenticate('login') should succeed for a valid, non-expired token."""
    token = _make_token()

    with (
        patch("kimo_cli.acp.server.load_config", return_value=oauth_config),
        patch("kimo_cli.acp.server.load_tokens", return_value=token),
    ):
        result = await server.authenticate(method_id="login")

    assert result is not None
