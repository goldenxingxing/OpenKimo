"""Regression tests for OCR fix package pkg_005 (tests_e2e/wire_helpers.py)."""

from __future__ import annotations

import io
import os
import subprocess
from pathlib import Path

import pytest

from tests_e2e import wire_helpers as wh


def test_c0198_windows_quoted_executable_is_unquoted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(wh.WIRE_COMMAND_ENV, r'"C:\Program Files\OpenKimo\agent.exe" --wire run')
    monkeypatch.setattr(os, "name", "nt")

    parts = wh.base_command()

    assert parts == [r"C:\Program Files\OpenKimo\agent.exe", "run"]


class _BrokenStream:
    def __init__(self) -> None:
        self._yielded = False

    def __iter__(self):
        return self

    def __next__(self) -> str:
        if not self._yielded:
            self._yielded = True
            return '{"a": 1}\n'
        raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "bad byte")

    def close(self) -> None:
        return None


def test_c1359_reader_failure_is_not_reported_as_eof() -> None:
    reader = wh.LineReader(_BrokenStream())

    assert reader.read_line(1.0) == '{"a": 1}\n'
    with pytest.raises(wh.LineReaderError) as err:
        reader.read_line(1.0)
    assert isinstance(err.value.__cause__, UnicodeDecodeError)


def test_c1359_wire_process_read_json_propagates_the_reader_error() -> None:
    reader = wh.LineReader(_BrokenStream())
    proc = type("P", (), {"stdin": None, "stdout": None})()
    wire = wh.WireProcess(process=proc, reader=reader)  # type: ignore[arg-type]

    wire.read_json()
    with pytest.raises(wh.LineReaderError):
        wire.read_json()


def test_c1360_start_wire_uses_utf8_pipes(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    captured: dict = {}

    class _FakeProc:
        def __init__(self, *args, **kwargs) -> None:
            captured.update(kwargs)
            self.stdin = io.StringIO()
            self.stdout = io.StringIO("")

        def wait(self, timeout: float | None = None) -> int:
            return 0

    monkeypatch.setattr(wh.subprocess, "Popen", _FakeProc)

    wp = wh.start_wire(config_path=None, config_text=None, work_dir=tmp_path, home_dir=tmp_path)
    wp.close()

    assert captured["encoding"] == "utf-8"
    assert captured["errors"] == "strict"


def test_c1364_replacement_respects_component_boundaries(tmp_path: Path) -> None:
    work = tmp_path / "work"
    work.mkdir()
    replacements: dict[str, str] = {}
    wh._add_replacement(work, "<work_dir>")
    replacements.update(wh._PATH_REPLACEMENTS)
    wh._PATH_REPLACEMENTS.clear()

    out = wh._replace_paths(f"看 {work}2/file.md 与 {work}/a.md", replacements)

    assert out == f"看 {work}2/file.md 与 <work_dir>/a.md"


def test_c1364_add_replacement_registers_the_posix_form(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(wh, "_PATH_REPLACEMENTS", {})

    wh._add_replacement(tmp_path, "<tmp>")

    assert wh._PATH_REPLACEMENTS[str(tmp_path)] == "<tmp>"
    assert wh._PATH_REPLACEMENTS[tmp_path.as_posix()] == "<tmp>"


def test_c1365_only_path_tails_get_normalized_separators(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.setattr(wh, "_PATH_REPLACEMENTS", {})
    wh._add_replacement(work, "<work_dir>")

    arguments = (
        '{"path": "' + str(work) + '\\sub\\a.md", "re": "\\\\d+", "q": "escaped \\"quote\\""}'
    )
    out = wh.normalize_value(arguments)

    assert '"path": "<work_dir>/sub/a.md"' in out
    assert '"re": "\\\\d+"' in out
    assert '"q": "escaped \\"quote\\""' in out


def test_c1368_turn_end_is_a_boundary_not_a_bucket_item() -> None:
    messages = [
        {"method": "event", "params": {"type": "StepBegin", "payload": {}}},
        {"method": "event", "params": {"type": "TurnEnd", "payload": {}}},
        {"method": "event", "params": {"type": "ToolCall", "payload": {"id": "t1"}}},
    ]

    out = wh._normalize_message_order(messages)

    assert [m["params"]["type"] for m in out] == ["StepBegin", "TurnEnd", "ToolCall"]


def test_c1368_step_interrupted_is_a_boundary() -> None:
    messages = [
        {"method": "event", "params": {"type": "StepBegin", "payload": {}}},
        {"method": "event", "params": {"type": "StepInterrupted", "payload": {}}},
        {"method": "event", "params": {"type": "ToolCall", "payload": {"id": "t1"}}},
    ]

    out = wh._normalize_message_order(messages)

    assert [m["params"]["type"] for m in out] == ["StepBegin", "StepInterrupted", "ToolCall"]


def test_c2135_close_waits_for_the_child_before_closing_streams() -> None:
    events: list[tuple[str, object]] = []

    class _Proc:
        stdin = None
        stdout = None

        def wait(self, timeout: float | None = None) -> int:
            events.append(("wait", timeout))
            return 0

    class _Reader:
        def close(self) -> None:
            events.append(("reader.close", None))

    wp = wh.WireProcess(process=_Proc(), reader=_Reader())  # type: ignore[arg-type]
    wp.close()

    assert [name for name, _ in events] == ["wait", "reader.close"]


def test_c2135_close_escalates_with_bounded_waits() -> None:
    events: list[tuple[str, object]] = []

    class _Proc:
        stdin = None
        stdout = None

        def wait(self, timeout: float | None = None) -> int:
            events.append(("wait", timeout))
            raise subprocess.TimeoutExpired("child", timeout or 0)

        def terminate(self) -> None:
            events.append(("terminate", None))

        def kill(self) -> None:
            events.append(("kill", None))

    class _Reader:
        def close(self) -> None:
            events.append(("reader.close", None))

    wp = wh.WireProcess(process=_Proc(), reader=_Reader())  # type: ignore[arg-type]
    wp.close()

    names = [name for name, _ in events]
    assert names[:3] == ["wait", "terminate", "wait"]
    assert "kill" in names
    assert all(timeout is not None for name, timeout in events if name == "wait"), (
        "every wait must be bounded"
    )
    assert names[-1] == "reader.close"


def test_c2135_line_reader_joins_the_thread_before_closing_the_stream() -> None:
    closed_after_thread_done: list[bool] = []

    class _Stream:
        def __iter__(self):
            return iter(())

        def close(self) -> None:
            closed_after_thread_done.append(not reader._thread.is_alive())

    stream = _Stream()
    reader = wh.LineReader(stream)  # type: ignore[arg-type]
    reader.close()

    assert closed_after_thread_done == [True]


def test_c1366_uuids_are_numbered_and_request_response_ids_stay_linked() -> None:
    """The same UUID keeps the same <uuid:N>; distinct UUIDs get distinct tokens."""
    request_id = "11111111-1111-4111-8111-111111111111"
    source_id = "22222222-2222-4222-8222-222222222222"
    messages = [
        {
            "method": "request",
            "params": {
                "type": "ApprovalRequest",
                "payload": {"id": request_id, "source_id": source_id},
            },
        },
        {
            "method": "event",
            "params": {
                "type": "ApprovalResponse",
                "payload": {"request_id": request_id, "response": "approve"},
            },
        },
    ]

    summary = wh.summarize_messages(messages)

    assert summary[0]["payload"] == {"id": "<uuid:1>", "source_id": "<uuid:2>"}
    assert summary[1]["payload"] == {"request_id": "<uuid:1>", "response": "approve"}
    # A bare normalize_value call numbers its own encounter order.
    assert wh.normalize_value({"id": source_id, "other": request_id}) == {
        "id": "<uuid:1>",
        "other": "<uuid:2>",
    }
