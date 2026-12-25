"""Phase 2 batch 4c: do not advertise the removed login AuthMethod (C1976)."""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

import pytest

from kimo_cli.acp.server import ACPServer

pytestmark = pytest.mark.asyncio


async def test_initialize_advertises_no_login_auth_method() -> None:
    server = ACPServer()
    with patch("sys.argv", ["/usr/local/bin/kimo", "acp"]):
        resp = await server.initialize(protocol_version=1)
    assert resp.auth_methods == []
    assert all(getattr(m, "id", None) != "login" for m in (resp.auth_methods or []))


async def test_auth_required_payload_does_not_offer_login() -> None:
    server = ACPServer()
    with patch("sys.argv", ["/usr/local/bin/kimo", "acp"]):
        await server.initialize(protocol_version=1)
    assert server._auth_methods_payload() == []


async def test_authenticate_login_keeps_working_for_existing_clients(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = ACPServer()

    def _usable() -> str | None:
        return None

    def _unusable() -> str | None:
        return "no valid OAuth token found"

    monkeypatch.setattr(server, "_check_token_usable", _usable)
    result: Any = await server.authenticate("login")
    assert result is not None

    monkeypatch.setattr(server, "_check_token_usable", _unusable)
    with pytest.raises(Exception) as excinfo:
        await server.authenticate("login")
    assert "auth" in str(excinfo.value).lower() or "login" in str(excinfo.value).lower()
