"""Regression tests for F16 OCR bugs (R50, R90, R92, R103, R104, R259)."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from unittest.mock import patch

import pytest
from kosong.message import Message
from pydantic import ValidationError

from kimo_cli.app import KimoCLI
from kimo_cli.exception import ConfigError
from kimo_cli.mcp_store import MCPConfigFileError, load_mcp_document
from kimo_cli.notifications.llm import (
    build_notification_message,
    extract_notification_ids,
)
from kimo_cli.notifications.models import (
    NotificationDelivery,
    NotificationEvent,
    NotificationView,
)
from kimo_cli.session import _migrate_session_context_file
from kimo_cli.session_fork import truncate_wire_at_turn
from kimo_cli.wire.file import WireFileMetadata, WireMessageRecord
from kimo_cli.wire.jsonrpc import JSONRPCEventMessage, JSONRPCRequestMessage
from kimo_cli.wire.protocol import WIRE_PROTOCOL_VERSION
from kimo_cli.wire.serde import deserialize_wire_message, serialize_wire_message
from kimo_cli.wire.types import (
    ApprovalRequest,
    StatusUpdate,
    TextPart,
    TurnBegin,
    TurnEnd,
)


def _install_blocking_bg_refresh(monkeypatch: pytest.MonkeyPatch) -> list[asyncio.Task]:
    tasks: list[asyncio.Task] = []
    real_create_task = asyncio.create_task

    async def _fake_refresh(config: object) -> None:
        await asyncio.sleep(3600)

    def _tracking_create_task(coro, **kwargs):
        task = real_create_task(coro, **kwargs)
        tasks.append(task)
        return task

    monkeypatch.setattr("kimo_cli.app._refresh_managed_models_silent", _fake_refresh)
    monkeypatch.setattr(asyncio, "create_task", _tracking_create_task)
    return tasks


@pytest.mark.asyncio
async def test_r50_invalid_model_cancels_bg_refresh(session, config, monkeypatch) -> None:
    tasks = _install_blocking_bg_refresh(monkeypatch)
    config.models = {}
    config.default_model = ""

    with pytest.raises(ConfigError):
        await KimoCLI.create(session, config=config, model_name="missing-model")

    assert tasks and all(t.done() and t.cancelled() for t in tasks)


@pytest.mark.asyncio
async def test_r50_create_llm_failure_cancels_bg_refresh(session, config, monkeypatch) -> None:
    tasks = _install_blocking_bg_refresh(monkeypatch)
    config.models = {}
    config.default_model = ""

    with (
        patch("kimo_cli.app.create_llm", side_effect=RuntimeError("llm init failed")),
        patch("kimo_cli.app.Runtime.create") as runtime_create,
        pytest.raises(RuntimeError, match="llm init failed"),
    ):
        await KimoCLI.create(session, config=config)

    assert tasks and all(t.done() and t.cancelled() for t in tasks)
    runtime_create.assert_not_called()


@pytest.mark.asyncio
async def test_r50_runtime_create_failure_cancels_bg_refresh(session, config, monkeypatch) -> None:
    tasks = _install_blocking_bg_refresh(monkeypatch)
    config.models = {}
    config.default_model = ""

    with (
        patch("kimo_cli.app.Runtime.create", side_effect=OSError("workspace io failed")),
        pytest.raises(OSError, match="workspace io failed"),
    ):
        await KimoCLI.create(session, config=config)

    assert tasks and all(t.done() and t.cancelled() for t in tasks)


def test_r90_non_utf8_mcp_config_raises_mcp_config_file_error(tmp_path, monkeypatch) -> None:
    mcp_file = tmp_path / "mcp.json"
    mcp_file.write_bytes(b'{"mcpServers": {"\xff\xfe": {}}}')
    monkeypatch.setattr("kimo_cli.mcp_store.get_global_mcp_config_file", lambda: mcp_file)

    with pytest.raises(MCPConfigFileError, match="Non-UTF-8 content"):
        load_mcp_document()


def test_r90_invalid_json_still_raises_mcp_config_file_error(tmp_path, monkeypatch) -> None:
    mcp_file = tmp_path / "mcp.json"
    mcp_file.write_text("{not json", encoding="utf-8")
    monkeypatch.setattr("kimo_cli.mcp_store.get_global_mcp_config_file", lambda: mcp_file)

    with pytest.raises(MCPConfigFileError, match="Invalid JSON"):
        load_mcp_document()


def test_r92_ignores_notification_markup_in_plain_user_text() -> None:
    msg = Message(
        role="user",
        content=[TextPart(text='please explain <notification id="n-unrelated">')],
    )
    assert extract_notification_ids([msg]) == set()


def test_r92_extracts_envelope_id_only_not_embedded_body_markup() -> None:
    text = (
        '<notification id="n1" category="system" type="t" source_kind="s" source_id="s1">\n'
        'Title: T\nSeverity: info\nbody mentions literal <notification id="n2">\n'
        "</notification>"
    )
    msg = Message(role="user", content=[TextPart(text=text)])
    assert extract_notification_ids([msg]) == {"n1"}


def test_r92_build_notification_message_ignores_body_markup(runtime) -> None:
    event = NotificationEvent(
        id="n-real",
        category="system",
        type="info",
        source_kind="manual",
        source_id="s1",
        title="Title",
        body='tail output with <notification id="n-other">',
        severity="info",
    )
    view = NotificationView(event=event, delivery=NotificationDelivery())
    msg = build_notification_message(view, runtime)
    assert extract_notification_ids([msg]) == {"n-real"}


def test_r103_migration_swallows_losing_rename_race(tmp_path, monkeypatch) -> None:
    sessions_dir = tmp_path
    old_file = sessions_dir / "s1.jsonl"
    old_file.write_text("payload", encoding="utf-8")
    real_rename = Path.rename

    def _rename_then_fail(self: Path, target: Path) -> Path:
        real_rename(self, target)
        raise FileNotFoundError("simulated loser seeing source already moved")

    monkeypatch.setattr(Path, "rename", _rename_then_fail)
    _migrate_session_context_file(sessions_dir, "s1")

    new_file = sessions_dir / "s1" / "context.jsonl"
    assert new_file.read_text(encoding="utf-8") == "payload"
    assert not old_file.exists()


def test_r103_migration_ignores_file_exists_race_on_windows(tmp_path, monkeypatch) -> None:
    sessions_dir = tmp_path
    old_file = sessions_dir / "s2.jsonl"
    old_file.write_text("old", encoding="utf-8")
    new_file = sessions_dir / "s2" / "context.jsonl"
    new_file.parent.mkdir(parents=True)
    new_file.write_text("winner", encoding="utf-8")

    def _raise_exists(self: Path, target: Path) -> Path:
        raise FileExistsError("destination exists")

    monkeypatch.setattr(Path, "rename", _raise_exists)
    _migrate_session_context_file(sessions_dir, "s2")
    assert new_file.read_text(encoding="utf-8") == "winner"


def test_r103_migration_reraises_real_oserror(tmp_path, monkeypatch) -> None:
    sessions_dir = tmp_path
    old_file = sessions_dir / "s3.jsonl"
    old_file.write_text("data", encoding="utf-8")

    def _raise_permission(self: Path, target: Path) -> Path:
        raise PermissionError("denied")

    monkeypatch.setattr(Path, "rename", _raise_permission)
    with pytest.raises(PermissionError):
        _migrate_session_context_file(sessions_dir, "s3")


def test_r104_truncate_wire_negative_turn_index_raises(tmp_path) -> None:
    wire_path = tmp_path / "wire.jsonl"
    ts = time.time()
    lines = [
        json.dumps(
            WireFileMetadata(protocol_version=WIRE_PROTOCOL_VERSION).model_dump(mode="json")
        ),
        json.dumps(
            WireMessageRecord.from_wire_message(
                TurnBegin(user_input="hi"), timestamp=ts
            ).model_dump(mode="json")
        ),
        json.dumps(
            WireMessageRecord.from_wire_message(TurnEnd(), timestamp=ts).model_dump(mode="json")
        ),
    ]
    wire_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    with pytest.raises(ValueError, match="out of range"):
        truncate_wire_at_turn(wire_path, -1)

    result = truncate_wire_at_turn(wire_path, 0)
    assert len(result) == 3


def test_r259_malformed_out_params_raise_validation_error() -> None:
    status_update = deserialize_wire_message(serialize_wire_message(StatusUpdate()))

    with pytest.raises(ValidationError):
        JSONRPCRequestMessage.model_validate(
            {"jsonrpc": "2.0", "id": "1", "method": "request", "params": status_update}
        )

    approval_req = ApprovalRequest(
        id="a1",
        tool_call_id="tc1",
        sender="agent",
        action="run",
        description="desc",
    )
    req_param = deserialize_wire_message(serialize_wire_message(approval_req))
    with pytest.raises(ValidationError):
        JSONRPCEventMessage.model_validate(
            {"jsonrpc": "2.0", "method": "event", "params": req_param}
        )

    # Simulate the read-loop inner guard tuple.
    for cls, msg in (
        (
            JSONRPCRequestMessage,
            {"jsonrpc": "2.0", "id": "1", "method": "request", "params": status_update},
        ),
        (
            JSONRPCEventMessage,
            {"jsonrpc": "2.0", "method": "event", "params": req_param},
        ),
    ):
        try:
            cls.model_validate(msg)
        except (ValidationError, KeyError, TypeError, ValueError):
            continue
        pytest.fail("expected inner read-loop guard to catch malformed params")
