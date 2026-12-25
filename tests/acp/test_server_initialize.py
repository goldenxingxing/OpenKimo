"""Unit tests for ACPServer.initialize — argv handling and auth methods."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from kimo_cli.acp.server import ACPServer

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize(
    "argv",
    [
        # Standard entry-point: kimo acp
        ["/usr/local/bin/kimo", "acp"],
        # kimo-cli entry-point
        ["/usr/local/bin/kimo-cli", "acp"],
        # Arbitrary wrapper script
        ["/opt/wrapper.sh", "acp"],
    ],
    ids=["kimo", "kimo-cli", "wrapper-script"],
)
async def test_initialize_argv_handling(argv: list[str]):
    """initialize() should not crash regardless of sys.argv content."""
    server = ACPServer()

    with patch("sys.argv", argv):
        resp = await server.initialize(protocol_version=1)

    assert resp.protocol_version == 1
    # The removed Kimo-account login flow must not be advertised: it could
    # never succeed, so clients kept showing a dead terminal-auth entry.
    assert resp.auth_methods == []
