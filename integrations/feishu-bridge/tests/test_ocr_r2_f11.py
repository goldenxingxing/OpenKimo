"""Regression tests for F11 OCR round-2 items (R8, R13, R14)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from feishu_bridge.feishu_api import _MAX_TEXT_BYTES, FeishuAPI, FeishuAPIError
from feishu_bridge.parser import _MAX_B64_INLINE, MessageParser
from feishu_bridge.session_map import SessionMap


class _FakeHTTPResponse:
    def __init__(self, status: int, payload: dict | None = None, body: str = "") -> None:
        self.status = status
        self._payload = payload or {}
        self._body = body or json.dumps(self._payload)

    async def __aenter__(self) -> _FakeHTTPResponse:
        return self

    async def __aexit__(self, *exc: Any) -> bool:
        return False

    async def text(self) -> str:
        return self._body

    async def json(self) -> dict:
        return self._payload


class _FakeHTTPSession:
    def __init__(self, resp: _FakeHTTPResponse, calls: list[dict[str, Any]]) -> None:
        self._resp = resp
        self._calls = calls

    async def __aenter__(self) -> _FakeHTTPSession:
        return self

    async def __aexit__(self, *exc: Any) -> bool:
        return False

    def post(self, url: str, **kwargs: Any) -> _FakeHTTPResponse:
        self._calls.append({"url": url, **kwargs})
        return self._resp


def _patch_reply_session(
    monkeypatch: pytest.MonkeyPatch, resp: _FakeHTTPResponse
) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(
        "feishu_bridge.feishu_api.aiohttp.ClientSession",
        lambda **kwargs: _FakeHTTPSession(resp, calls),
    )
    return calls


def _authed_api() -> FeishuAPI:
    api = FeishuAPI("app-id", "secret")
    api._token = "cached-token"
    api._token_expire = 10**12
    return api


async def test_r8_reply_truncates_by_utf8_bytes_not_char_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _patch_reply_session(monkeypatch, _FakeHTTPResponse(200, {"code": 0}))
    # 60000 CJK chars = 180000 UTF-8 bytes, but only 60000 code points.
    text = "汉" * 60_000

    await _authed_api().reply_text("om_1", text)

    sent = json.loads(calls[0]["json"]["content"])["text"]
    sent_bytes = len(sent.encode("utf-8"))
    assert 0 < sent_bytes <= _MAX_TEXT_BYTES
    # Truncation aligns to a UTF-8 character boundary (prefix of original).
    assert text.startswith(sent)
    assert sent == text[: len(sent)]


async def test_r8_short_text_is_not_truncated(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _patch_reply_session(monkeypatch, _FakeHTTPResponse(200, {"code": 0}))
    text = "你好，OpenKimo"

    await _authed_api().reply_text("om_1", text)

    assert json.loads(calls[0]["json"]["content"])["text"] == text


async def test_r8_reply_business_code_nonzero_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_reply_session(
        monkeypatch,
        _FakeHTTPResponse(200, {"code": 230001, "msg": "invalid param"}),
    )

    with pytest.raises(FeishuAPIError, match="230001"):
        await _authed_api().reply_text("om_1", "hello")


class _FakeDownloadAPI:
    def __init__(self, data: bytes) -> None:
        self.data = data

    async def download_message_resource(
        self, message_id: str, file_key: str, resource_type: str
    ) -> bytes:
        return self.data


@pytest.mark.parametrize(
    ("header", "expected_ext"),
    [
        (b"\x89PNG\r\n\x1a\n", ".png"),
        (b"GIF89a", ".gif"),
        (b"GIF87a", ".gif"),
        (b"RIFF\x00\x00\x00\x00WEBPVP8 ", ".webp"),
        (b"\xff\xd8\xff\xe0", ".jpg"),
        (b"\x00\x01\x02\x03", ".jpg"),
    ],
)
async def test_r13_large_image_saved_with_real_extension(
    tmp_path: Path, header: bytes, expected_ext: str
) -> None:
    raw_size = _MAX_B64_INLINE // 4 * 3 + 1024
    data = header + b"\x00" * (raw_size - len(header))
    parser = MessageParser(_FakeDownloadAPI(data), tmp_path)  # type: ignore[arg-type]
    parts: list[dict] = []
    text_bits: list[str] = []

    await parser._handle_image("om_1", "img_key", parts, text_bits)

    assert parts == []
    assert len(text_bits) == 1
    saved = Path(text_bits[0].split("已保存到: ", 1)[1].split("，", 1)[0])
    assert saved.suffix == expected_ext
    assert saved.read_bytes() == data


def test_r14_session_map_load_failure_logs_warning(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "session_map.json"
    path.write_text('{"ou_1": "sid-1"', encoding="utf-8")

    sessions = SessionMap(path)

    assert sessions.get("ou_1") is None
    out = capsys.readouterr().out
    assert "[session_map] load failed" in out
    assert str(path) in out
