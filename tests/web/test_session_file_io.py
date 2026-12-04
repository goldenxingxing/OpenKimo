"""Non-blocking uploads and bounded/streamed session file downloads."""

from __future__ import annotations

import asyncio
import io
import json
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast

import pytest
from fastapi import HTTPException, UploadFile
from fastapi.responses import FileResponse, StreamingResponse

from kimo_cli.web.api import sessions as sessions_api

if TYPE_CHECKING:
    from fastapi import Request

    from kimo_cli.web.runner.process import KimoCLIRunner


def _request() -> Request:
    return cast("Request", SimpleNamespace(cookies={}, headers={}))


@pytest.mark.anyio
async def test_upload_writes_large_content_off_the_event_loop(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    session = SimpleNamespace(kimo_cli_session=SimpleNamespace(dir=tmp_path / "session"))
    monkeypatch.setattr(sessions_api, "get_editable_session", lambda *_args: session)
    original_to_thread = asyncio.to_thread
    writes: list[object] = []

    async def record_to_thread(func: object, *args: object, **kwargs: object) -> object:
        if getattr(func, "__name__", "") == "write_bytes":
            writes.append(func)
        return await original_to_thread(func, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(sessions_api.asyncio, "to_thread", record_to_thread)
    upload = UploadFile(file=io.BytesIO(b"contents"), filename="note.txt")

    result = await sessions_api.upload_session_file(
        sessions_api.uuid4(),
        upload,
        _request(),
        cast("KimoCLIRunner", object()),
    )

    assert result.size == 8
    assert Path(result.path).read_bytes() == b"contents"
    assert len(writes) == 1


@pytest.mark.anyio
async def test_upload_still_rejects_content_above_the_limit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    session = SimpleNamespace(kimo_cli_session=SimpleNamespace(dir=tmp_path / "session"))
    monkeypatch.setattr(sessions_api, "get_editable_session", lambda *_args: session)
    monkeypatch.setattr(sessions_api, "MAX_UPLOAD_SIZE", 8)
    upload = UploadFile(file=io.BytesIO(b"123456789"), filename="too-large.txt")

    with pytest.raises(HTTPException) as exc_info:
        await sessions_api.upload_session_file(
            sessions_api.uuid4(),
            upload,
            _request(),
            cast("KimoCLIRunner", object()),
        )

    assert exc_info.value.status_code == 413
    assert list((tmp_path / "session" / "uploads").iterdir()) == []


@pytest.mark.anyio
async def test_local_file_download_uses_file_response_without_reading_whole_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    file_path = work_dir / "report.txt"
    file_path.write_text("stream me", encoding="utf-8")
    session = SimpleNamespace(
        owner_id=None,
        work_dir=str(work_dir),
        kimo_cli_session=SimpleNamespace(work_dir=work_dir),
    )
    monkeypatch.setattr(sessions_api, "load_session_by_id", lambda _session_id: session)
    monkeypatch.setattr("kimo_cli.web.user_auth.get_current_user", lambda _request: None)

    def fail_read_bytes(_self: Path) -> bytes:
        raise AssertionError("whole-file read should not be used")

    monkeypatch.setattr(Path, "read_bytes", fail_read_bytes)
    request = cast(
        "Request",
        SimpleNamespace(
            cookies={},
            headers={},
            app=SimpleNamespace(state=SimpleNamespace(runner=object())),
        ),
    )

    response = await sessions_api.get_session_file(sessions_api.uuid4(), "report.txt", request)

    assert isinstance(response, FileResponse)
    assert response.media_type == "text/plain"
    assert "attachment" in response.headers["content-disposition"]
    assert Path(cast(str, response.path)) == file_path


class _InspectProcess:
    returncode = 0

    async def communicate(self) -> tuple[bytes, bytes]:
        return b"true", b""


class _Stdin:
    def __init__(self) -> None:
        self.script = b""

    def write(self, data: bytes) -> None:
        self.script += data

    async def drain(self) -> None:
        pass

    def close(self) -> None:
        pass


class _ExecProcess:
    def __init__(self, header: dict[str, object], payload: bytes = b"") -> None:
        self.stdin = _Stdin()
        self.stdout = asyncio.StreamReader()
        self.stdout.feed_data(json.dumps(header).encode() + b"\n" + payload)
        self.stdout.feed_eof()
        self.stderr = asyncio.StreamReader()
        self.stderr.feed_eof()
        self.returncode: int | None = None

    async def wait(self) -> int:
        if self.returncode is None:
            self.returncode = 0
        return self.returncode

    def kill(self) -> None:
        self.returncode = -9


def _mock_docker(monkeypatch: pytest.MonkeyPatch, exec_process: _ExecProcess) -> None:
    async def create_subprocess_exec(*args: str, **_kwargs: object) -> object:
        if args[1] == "inspect":
            return _InspectProcess()
        assert args[1] == "exec"
        return exec_process

    monkeypatch.setattr(sessions_api.asyncio, "create_subprocess_exec", create_subprocess_exec)


@pytest.mark.anyio
async def test_container_file_download_streams_raw_bytes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    payload = b"\x00\xff\nraw payload"
    process = _ExecProcess({"type": "file", "name": "raw.bin", "size": len(payload)}, payload)
    _mock_docker(monkeypatch, process)

    response = await sessions_api._get_file_from_container(
        "container", "raw.bin", tmp_path, False, 6
    )

    assert isinstance(response, StreamingResponse)
    assert response.headers["content-length"] == str(len(payload))
    chunks = [chunk async for chunk in response.body_iterator]
    assert chunks == [payload]
    assert b"read_bytes()" not in process.stdin.script
    assert b"b64encode" not in process.stdin.script
    assert b"if size > max_file_size" in process.stdin.script
    assert process.returncode == 0


@pytest.mark.anyio
async def test_container_file_download_enforces_size_limit_before_streaming(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(sessions_api, "MAX_DOWNLOAD_SIZE", 4)
    process = _ExecProcess({"type": "file", "name": "large.bin", "size": 5})
    _mock_docker(monkeypatch, process)

    with pytest.raises(HTTPException) as exc_info:
        await sessions_api._get_file_from_container("container", "large.bin", tmp_path, False, 6)

    assert exc_info.value.status_code == 413
    assert process.returncode == -9


@pytest.mark.anyio
async def test_create_session_offloads_filesystem_io_to_threads(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """mkdir/config-write/session-state I/O must not run on the event loop."""
    share_dir = tmp_path / "share"

    def get_share_dir() -> Path:
        share_dir.mkdir(parents=True, exist_ok=True)
        return share_dir

    monkeypatch.setattr("kimo_cli.share.get_share_dir", get_share_dir)
    monkeypatch.setattr("kimo_cli.metadata.get_share_dir", get_share_dir)
    monkeypatch.setattr(sessions_api, "get_share_dir", get_share_dir)
    local_user = {"id": "local", "role": "user", "auth_mode": "local"}
    monkeypatch.setattr("kimo_cli.web.user_auth.get_current_user", lambda _request: local_user)

    original_to_thread = asyncio.to_thread
    offloaded: list[str] = []

    async def record_to_thread(func: object, *args: object, **kwargs: object) -> object:
        offloaded.append(getattr(func, "__name__", repr(func)))
        return await original_to_thread(func, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(sessions_api.asyncio, "to_thread", record_to_thread)

    work_dir = tmp_path / "new-work-dir"
    result = await sessions_api.create_session(
        _request(),
        sessions_api.CreateSessionRequest(work_dir=str(work_dir), create_dir=True, thinking=True),
    )

    assert work_dir.is_dir()
    assert result.session_dir is not None
    # Directory stat/creation, the session_config.json write, the session-state
    # load/save for the owner, and the last-activity stat all go through a
    # worker thread instead of blocking the event loop.
    assert "exists" in offloaded
    assert "mkdir" in offloaded
    assert "write_text" in offloaded
    assert "load_session_state" in offloaded
    assert "save_session_state" in offloaded
    assert "session_last_activity" in offloaded
