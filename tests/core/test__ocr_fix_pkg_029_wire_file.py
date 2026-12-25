"""OCR fix package pkg_029: wire/file.py regressions.

- C1336: an existing empty file is current-version (not legacy 1.1) and an
  explicit protocol_version for a new file is kept.
- C1337: the metadata header is only written to an empty file (never appended
  at EOF), and a truncated last line gets a newline before the next record.
- C2129: iter_records lets read/decode failures propagate instead of ending
  normally with a partial transcript.
"""

from __future__ import annotations

import json

import pytest

from kimo_cli.wire.file import WireFile
from kimo_cli.wire.protocol import WIRE_PROTOCOL_LEGACY_VERSION, WIRE_PROTOCOL_VERSION
from kimo_cli.wire.types import TurnBegin


def _records(path) -> list[dict]:  # noqa: ANN001
    out = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            out.append({"_unparseable": line})
    return out


@pytest.mark.asyncio
async def test_c1336_empty_file_uses_current_version(tmp_path) -> None:
    path = tmp_path / "wire.jsonl"
    path.touch()
    wf = WireFile(path)
    assert wf.protocol_version == WIRE_PROTOCOL_VERSION

    await wf.append_message(TurnBegin(user_input="hi"))
    first = _records(path)[0]
    assert first["protocol_version"] == WIRE_PROTOCOL_VERSION


def test_c1336_explicit_version_kept_for_new_file(tmp_path) -> None:
    wf = WireFile(tmp_path / "new.jsonl", protocol_version=WIRE_PROTOCOL_LEGACY_VERSION)
    assert wf.protocol_version == WIRE_PROTOCOL_LEGACY_VERSION


@pytest.mark.asyncio
async def test_c1337_header_not_appended_at_eof(tmp_path) -> None:
    path = tmp_path / "wire.jsonl"
    # Headerless legacy file with a leading blank line (first byte is not "{").
    path.write_text('\n{"kind": "legacy-record"}\n', encoding="utf-8")

    wf = WireFile(path)
    assert wf.protocol_version == WIRE_PROTOCOL_LEGACY_VERSION
    await wf.append_message(TurnBegin(user_input="hi"))

    records = _records(path)
    metadata_positions = [i for i, r in enumerate(records) if r.get("type") == "metadata"]
    # No metadata record may be written after existing content.
    assert metadata_positions == []


@pytest.mark.asyncio
async def test_c1337_truncated_last_line_gets_newline(tmp_path) -> None:
    path = tmp_path / "wire.jsonl"
    header = json.dumps({"type": "metadata", "protocol_version": WIRE_PROTOCOL_VERSION})
    partial = '{"timestamp": 1.0, "message": {"type": "turn_beg'  # no trailing \n
    path.write_text(header + "\n" + partial, encoding="utf-8")

    wf = WireFile(path)
    await wf.append_message(TurnBegin(user_input="hi"))

    lines = path.read_text(encoding="utf-8").splitlines()
    assert partial in lines
    # The new record must be on its own line and parse on its own.
    new_record = json.loads(lines[-1])
    assert new_record["message"]["type"] == "TurnBegin"


@pytest.mark.asyncio
async def test_c2129_decode_failure_propagates(tmp_path) -> None:
    path = tmp_path / "wire.jsonl"
    header = json.dumps({"type": "metadata", "protocol_version": WIRE_PROTOCOL_VERSION})
    good = json.dumps(
        {
            "timestamp": 1.0,
            "message": {"type": "turn_begin", "payload": {"user_input": "hi"}},
        }
    )
    # A lone 0x80 byte mid-file is invalid UTF-8; iter_records must not
    # silently end and present the prefix as a complete transcript.
    path.write_bytes(header.encode() + b"\n" + good.encode() + b"\n" + b"\x80\x80\n")
    wf = WireFile(path)

    with pytest.raises(UnicodeDecodeError):
        async for _record in wf.iter_records():
            pass
