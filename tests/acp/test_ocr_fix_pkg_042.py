"""Regression tests for OCR fix package pkg_042 (ACP test client permission reply)."""

from __future__ import annotations

import acp
import pytest

from .conftest import ACPTestClient


@pytest.mark.asyncio
async def test_request_permission_selects_an_offered_option_id() -> None:
    client = ACPTestClient()
    options = [
        acp.schema.PermissionOption(option_id="approve", name="Approve once", kind="allow_once"),
        acp.schema.PermissionOption(
            option_id="approve_for_session", name="Approve for session", kind="allow_always"
        ),
        acp.schema.PermissionOption(option_id="reject", name="Reject", kind="reject_once"),
    ]

    response = await client.request_permission(
        options,
        session_id="s1",
        tool_call=acp.schema.ToolCallUpdate(tool_call_id="tc1"),
    )

    assert isinstance(response.outcome, acp.schema.AllowedOutcome)
    assert response.outcome.option_id in {option.option_id for option in options}
    assert response.outcome.option_id == "approve"
