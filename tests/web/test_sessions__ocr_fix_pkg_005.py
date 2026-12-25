"""Regression tests for OCR fix package pkg_005 (vis sessions API)."""

from __future__ import annotations

import asyncio
import io
import json
import threading
import time
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from kimo_cli.metadata import WorkDirMeta
from kimo_cli.vis.api import sessions as sv


def _wire_turn(turn_type: str = "TurnBegin") -> SimpleNamespace:
    return SimpleNamespace(
        timestamp=1.0,
        message=SimpleNamespace(type=turn_type, payload={"user_input": "hello"}),
    )


class _FakeUpload:
    def __init__(self, content: bytes, filename: str = "s.zip") -> None:
        self._content = content
        self.filename = filename
        self.size = len(content)

    async def read(self) -> bytes:
        return self._content


def _zip_bytes(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buf.getvalue()


def test_c1202_turns_is_a_total_not_an_8k_prefix(monkeypatch, tmp_path: Path) -> None:
    wire = tmp_path / "wire.jsonl"
    # ~60 bytes per line: the first 200 lines alone exceed the 8 KiB title budget
    lines = [json.dumps({"i": i, "pad": "x" * 30}) for i in range(4000)]
    wire.write_text("\n".join(lines) + "\n", encoding="utf-8")

    monkeypatch.setattr(
        sv, "_parse_wire_line", lambda line: None if json.loads(line)["i"] < 200 else _wire_turn()
    )

    assert sv._count_turns(wire) == 3800
    assert sv._extract_title_from_wire(wire) == ""


def test_c1203_context_skips_non_object_lines(monkeypatch, tmp_path: Path) -> None:
    session_dir = tmp_path / "sess"
    session_dir.mkdir()
    (session_dir / "context.jsonl").write_text(
        '{"a": 1}\n[1, 2]\n3\nnull\n"str"\n{"b": 2}\n', encoding="utf-8"
    )
    monkeypatch.setattr(sv, "_find_session_dir", lambda h, s: session_dir)

    result = asyncio.run(sv.get_context_messages("h", "s"))

    assert result["total"] == 2
    assert [m["index"] for m in result["messages"]] == [0, 1]


def test_c1204_subagent_context_skips_non_object_lines(monkeypatch, tmp_path: Path) -> None:
    session_dir = tmp_path / "sess"
    sub = session_dir / "subagents" / "agent1"
    sub.mkdir(parents=True)
    (sub / "context.jsonl").write_text('{"a": 1}\n[1]\n', encoding="utf-8")
    monkeypatch.setattr(sv, "_find_session_dir", lambda h, s: session_dir)

    result = asyncio.run(sv.get_subagent_context("h", "s", "agent1"))

    assert result["total"] == 1


def test_c1205_summary_tolerates_null_and_text_token_fields(monkeypatch, tmp_path: Path) -> None:
    session_dir = tmp_path / "sess"
    session_dir.mkdir()
    (session_dir / "wire.jsonl").write_text("{}\n", encoding="utf-8")
    monkeypatch.setattr(sv, "_find_session_dir", lambda h, s: session_dir)
    payload = {
        "token_usage": {
            "input_other": None,
            "input_cache_read": 2,
            "input_cache_creation": "oops",
            "output": "not-a-number",
        }
    }
    monkeypatch.setattr(
        sv,
        "parse_wire_file_line",
        lambda line: SimpleNamespace(
            timestamp=1.0, message=SimpleNamespace(type="StatusUpdate", payload=payload)
        ),
    )
    monkeypatch.setattr(sv, "collect_events", lambda t, p, out: out.append((t, p)))

    result = asyncio.run(sv.get_session_summary("h", "s"))

    assert result["input_tokens"] == 2
    assert result["output_tokens"] == 0


def test_c1206_subagents_survives_non_dict_meta_and_bad_timestamps(
    monkeypatch, tmp_path: Path
) -> None:
    session_dir = tmp_path / "sess"
    for name, meta in (
        ("a", "[1, 2, 3]"),
        ("b", json.dumps({"agent_id": "b", "created_at": None, "updated_at": "x"})),
        ("c", json.dumps({"agent_id": "c", "created_at": 5, "updated_at": 6})),
    ):
        sub = session_dir / "subagents" / name
        sub.mkdir(parents=True)
        (sub / "meta.json").write_text(meta, encoding="utf-8")
    monkeypatch.setattr(sv, "_find_session_dir", lambda h, s: session_dir)

    result = sv.list_subagents("h", "s")

    assert [r["agent_id"] for r in result] == ["a", "b", "c"]
    assert result[0]["created_at"] == 0
    assert result[1]["created_at"] == 0


def test_c1207_download_streams_fixed_size_chunks_and_closes(tmp_path: Path) -> None:
    data = bytes(range(200))
    fp = io.BytesIO(data)
    chunks = list(sv._iter_file_chunks(fp, size=64))

    assert [len(c) for c in chunks] == [64, 64, 64, 8]
    assert b"".join(chunks) == data
    assert fp.closed is True


def test_c1207_download_response_is_a_chunk_iterator(monkeypatch, tmp_path: Path) -> None:
    session_dir = tmp_path / "sess"
    session_dir.mkdir()
    (session_dir / "wire.jsonl").write_text("{}\n", encoding="utf-8")
    monkeypatch.setattr(sv, "_find_session_dir", lambda h, s: session_dir)

    response = sv.download_session("h", "s")

    body = response.body_iterator

    async def collect() -> list[bytes]:
        return [chunk async for chunk in body]

    chunks = asyncio.run(collect())
    assert b"".join(chunks).startswith(b"PK")


def test_c1208_import_rejects_a_basename_that_only_ends_with_a_session_file(
    monkeypatch, tmp_path: Path
) -> None:
    imported = tmp_path / "imported"
    monkeypatch.setattr(sv, "_get_imported_root", lambda: imported)

    with pytest.raises(HTTPException) as err:
        asyncio.run(sv.import_session(_FakeUpload(_zip_bytes({"pkg/mywire.jsonl": b"{}"}))))

    assert err.value.status_code == 400
    assert not any(path.is_dir() and any(path.iterdir()) for path in imported.glob("*"))


def test_c1208_import_rejects_two_top_level_directories(monkeypatch, tmp_path: Path) -> None:
    imported = tmp_path / "imported"
    monkeypatch.setattr(sv, "_get_imported_root", lambda: imported)
    archive = _zip_bytes({"a/wire.jsonl": b"{}", "b/wire.jsonl": b"{}"})

    with pytest.raises(HTTPException) as err:
        asyncio.run(sv.import_session(_FakeUpload(archive)))

    assert err.value.status_code == 400


def test_c1208_import_flattens_a_single_directory(monkeypatch, tmp_path: Path) -> None:
    imported = tmp_path / "imported"
    monkeypatch.setattr(sv, "_get_imported_root", lambda: imported)

    result = asyncio.run(sv.import_session(_FakeUpload(_zip_bytes({"sess/wire.jsonl": b"{}"}))))

    session_dir = imported / result["session_id"]
    assert (session_dir / "wire.jsonl").exists()


def test_c1210_cancelled_import_waits_for_the_worker_then_cleans_up(
    monkeypatch, tmp_path: Path
) -> None:
    imported = tmp_path / "imported"
    monkeypatch.setattr(sv, "_get_imported_root", lambda: imported)
    started = threading.Event()
    finished = threading.Event()

    def slow_import(content: bytes, session_dir: Path) -> None:
        started.set()
        time.sleep(0.2)
        (session_dir / "wire.jsonl").write_text("{}", encoding="utf-8")
        finished.set()

    monkeypatch.setattr(sv, "_import_archive", slow_import)

    async def run() -> None:
        task = asyncio.create_task(sv.import_session(_FakeUpload(b"not-a-real-zip")))
        await asyncio.to_thread(started.wait, 2.0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(run())

    assert finished.is_set(), "the worker must be waited for, not abandoned"
    assert list(imported.iterdir()) == []


def test_c2083_finds_a_session_in_its_work_directory(monkeypatch, tmp_path: Path) -> None:
    work_dir = tmp_path / "work"
    session_dir = work_dir / "session-data" / "sess1"
    session_dir.mkdir(parents=True)
    wd = WorkDirMeta(path=str(work_dir))
    monkeypatch.setattr(sv, "load_metadata", lambda: SimpleNamespace(work_dirs=[wd]))
    monkeypatch.setattr(sv, "get_share_dir", lambda: tmp_path / "share")

    found = sv._find_session_dir(sv._work_dir_hash(wd), "sess1")

    assert found == session_dir
    # unknown hash still 404s
    assert sv._find_session_dir("deadbeef", "sess1") is None
