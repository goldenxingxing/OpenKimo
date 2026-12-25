"""Regression tests for OCR fix pkg_022: session.py and computer/shared.py."""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest
from kaos.path import KaosPath
from kosong.message import Message

from kimo_cli.session import Session
from kimo_cli.session_state import SessionState, load_session_state, save_session_state
from kimo_cli.tools.computer import shared
from kimo_cli.wire.file import WireFile, WireFileMetadata, WireMessageRecord
from kimo_cli.wire.protocol import WIRE_PROTOCOL_VERSION
from kimo_cli.wire.types import TextPart, TurnBegin


@pytest.fixture
def isolated_share_dir(monkeypatch, tmp_path: Path) -> Path:
    share_dir = tmp_path / "share"
    share_dir.mkdir()

    def _get_share_dir() -> Path:
        share_dir.mkdir(parents=True, exist_ok=True)
        return share_dir

    monkeypatch.setattr("kimo_cli.share.get_share_dir", _get_share_dir)
    monkeypatch.setattr("kimo_cli.metadata.get_share_dir", _get_share_dir)
    return share_dir


@pytest.fixture
def work_dir(tmp_path: Path) -> KaosPath:
    path = tmp_path / "work"
    path.mkdir()
    return KaosPath.unsafe_from_local_path(path)


def _write_wire_turn(session_dir: Path, text: str) -> None:
    wire_file = session_dir / "wire.jsonl"
    wire_file.parent.mkdir(parents=True, exist_ok=True)
    metadata = WireFileMetadata(protocol_version=WIRE_PROTOCOL_VERSION)
    record = WireMessageRecord.from_wire_message(
        TurnBegin(user_input=[TextPart(text=text)]),
        timestamp=time.time(),
    )
    with wire_file.open("w", encoding="utf-8") as f:
        f.write(metadata.model_dump_json() + "\n")
        f.write(record.model_dump_json() + "\n")


def _write_context_message(context_file: Path, text: str) -> None:
    context_file.parent.mkdir(parents=True, exist_ok=True)
    message = Message(role="user", content=[TextPart(text=text)])
    context_file.write_text(message.model_dump_json(exclude_none=True) + "\n", encoding="utf-8")


# ---- C0881: delete() must not create the directory and must report failures ----


async def test_delete_of_missing_session_creates_no_directory(
    isolated_share_dir: Path, work_dir: KaosPath
) -> None:
    existing = await Session.create(work_dir)
    missing_dir = existing.work_dir_meta.sessions_dir / "never-created"
    ghost = Session(
        id="never-created",
        work_dir=existing.work_dir,
        work_dir_meta=existing.work_dir_meta,
        context_file=missing_dir / "context.jsonl",
        wire_file=WireFile(path=missing_dir / "wire.jsonl"),
        state=SessionState(),
        title="",
        updated_at=0.0,
    )

    await ghost.delete()

    assert not missing_dir.exists()


@pytest.mark.skipif(
    hasattr(os, "geteuid") and os.geteuid() == 0, reason="root ignores directory permissions"
)
async def test_delete_propagates_deletion_failure(
    isolated_share_dir: Path, work_dir: KaosPath
) -> None:
    session = await Session.create(work_dir)
    locked = session.dir / "locked"
    locked.mkdir()
    (locked / "keep.txt").write_text("x", encoding="utf-8")
    locked.chmod(0o555)
    try:
        with pytest.raises(OSError):
            await session.delete()
        assert (locked / "keep.txt").exists()
    finally:
        locked.chmod(0o755)


# ---- C0883: an empty shadow directory must not hide the legacy session ----


async def test_empty_shadow_dir_does_not_hide_legacy_session(
    isolated_share_dir: Path, work_dir: KaosPath
) -> None:
    from kimo_cli.metadata import Metadata, WorkDirMeta, save_metadata

    meta = WorkDirMeta(path=str(work_dir))
    save_metadata(Metadata(work_dirs=[meta]))
    # An orphan directory (no context.jsonl) in the primary root.
    (meta.sessions_dir / "leg-session").mkdir(parents=True)
    legacy_dir = meta.legacy_sessions_dir / "leg-session"
    _write_context_message(legacy_dir / "context.jsonl", "legacy message")

    session = await Session.find(work_dir, "leg-session")

    assert session is not None
    assert session.dir == legacy_dir
    listed = await Session.list(work_dir)
    assert [s.id for s in listed] == ["leg-session"]


# ---- C2005: save_state merges concurrent on-disk updates ----


async def test_save_state_merges_concurrent_disk_updates(
    isolated_share_dir: Path, work_dir: KaosPath
) -> None:
    session = await Session.create(work_dir)
    disk = load_session_state(session.dir)
    disk.plan_mode = True
    disk.custom_title = "Remote title"
    save_session_state(disk, session.dir)

    session.state.approval.yolo = True
    session.save_state()

    final = load_session_state(session.dir)
    assert final.plan_mode is True, "concurrent disk change was overwritten"
    assert final.custom_title == "Remote title", "external field reload still wins"
    assert final.approval.yolo is True, "local change must be persisted"


# ---- C2006: a failed create() rolls back its session directory ----


async def test_failed_create_rolls_back_session_dir(
    isolated_share_dir: Path, work_dir: KaosPath
) -> None:
    local_work_dir = Path(str(work_dir))
    (local_work_dir / "output").write_text("not a directory", encoding="utf-8")

    with pytest.raises(OSError):
        await Session.create(work_dir, "half-made")

    assert not (local_work_dir / "session-data" / "half-made").exists()
    assert await Session.find(work_dir, "half-made") is None

    # The session ID must stay usable once the environment is fixed.
    (local_work_dir / "output").unlink()
    retried = await Session.create(work_dir, "half-made")
    assert retried.id == "half-made"


async def test_failed_create_keeps_provided_context_file_in_place(
    isolated_share_dir: Path, work_dir: KaosPath, monkeypatch, tmp_path: Path
) -> None:
    provided = tmp_path / "outside" / "context.jsonl"
    provided.parent.mkdir()
    provided.write_text("old content\n", encoding="utf-8")

    def _boom(metadata) -> None:
        raise OSError("disk full")

    monkeypatch.setattr("kimo_cli.session.save_metadata", _boom)

    with pytest.raises(OSError):
        await Session.create(work_dir, "with-ctx", _context_file=provided)

    assert provided.is_file(), "pre-existing context file must not be unlinked"
    assert not (Path(str(work_dir)) / "session-data" / "with-ctx").exists()


# ---- C0132 / C0133: omission note and error detail are not sent twice ----


def test_image_note_is_not_repeated_in_output() -> None:
    result = shared.ok(
        text="captured the desktop",
        message="captured the desktop",
        images=[b"raw"],
        capabilities=set(),
        brief="captured",
    )
    output_text = "".join(getattr(part, "text", "") for part in result.output)
    assert "截图已省略" not in output_text
    assert "截图已省略" in result.message


def test_fail_does_not_repeat_message_as_output() -> None:
    result = shared.fail("boom")
    assert result.output == ""
    assert "boom" in result.message


def test_check_result_keeps_detail_only_in_output() -> None:
    class _Result:
        is_error = True
        text = "driver exploded with a long dump"

    result = shared.check_result(_Result(), what="click")
    assert result is not None
    assert "driver exploded" in result.message
    assert result.output == "", "detail must not be duplicated into output"


# ---- C1002 / C1003: screenshot budget and omission notes ----


def test_screenshot_budget_is_checked_on_the_full_data_url(monkeypatch) -> None:
    def fake_encode(raw, max_dim: int, quality: int) -> bytes:
        if quality == 85:
            # 44990 bytes: 4*n//3 == 59986 fits the old budget check, but the
            # data URL is 60011 chars and does not fit.
            return b"x" * 44_990
        return b"y" * 30_000

    monkeypatch.setattr(shared, "_encode_jpeg", fake_encode)
    parts, note = shared.image_parts([b"raw"], capabilities={"image_in"})

    image_parts = [part for part in parts if hasattr(part, "image_url")]
    assert len(image_parts) == 1
    assert note == ""


def test_oversized_image_does_not_drop_later_images(monkeypatch) -> None:
    def fake_encode(raw, max_dim: int, quality: int) -> bytes:
        return b"x" * 60_000 if raw == b"big" else b"s" * 100

    monkeypatch.setattr(shared, "_encode_jpeg", fake_encode)
    parts, note = shared.image_parts([b"big", b"small"], capabilities={"image_in"})

    image_parts = [part for part in parts if hasattr(part, "image_url")]
    assert len(image_parts) == 1
    assert "过大" in note


def test_undecodable_image_reports_an_omission_note() -> None:
    parts, note = shared.image_parts([object()], capabilities={"image_in"})
    assert parts == []
    assert note.strip() != ""


# ---- C2040: only secure-role rows are masked, not labels mentioning passwords ----


def test_password_labels_and_buttons_survive_masking() -> None:
    text = (
        'AXWindow "Sign in"\n'
        'AXStaticText "Password field is required"\n'
        'AXButton "Toggle password field visibility"\n'
        'AXSecureTextField "Password" value="hunter2"\n'
    )

    masked = shared.mask_secure_rows(text)

    assert "hunter2" not in masked
    assert "AXSecureTextField" not in masked
    assert 'AXStaticText "Password field is required"' in masked
    assert 'AXButton "Toggle password field visibility"' in masked
    assert "[secure fields omitted]" in masked
