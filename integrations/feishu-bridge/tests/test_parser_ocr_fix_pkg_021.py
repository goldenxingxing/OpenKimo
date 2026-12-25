"""Regression tests for OCR fix package pkg_021 (feishu-bridge message parser).

Covers C0565 (post media tag), C0566 (post at tag display name), C0569
(attachment size cap + media retention), C1914 (_handle_image download error)
and C1915 (_handle_attachment download error).
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

from feishu_bridge import parser as parser_mod
from feishu_bridge.parser import MessageParser


class _FakeAPI:
    def __init__(self, data: bytes | Exception = b"payload") -> None:
        self.data = data
        self.calls: list[tuple[str, str, str]] = []

    async def download_message_resource(
        self, message_id: str, file_key: str, resource_type: str
    ) -> bytes:
        self.calls.append((message_id, file_key, resource_type))
        if isinstance(self.data, Exception):
            raise self.data
        return self.data


def _post(content: list[list[dict[str, Any]]], **extra: Any) -> str:
    return json.dumps({"title": "", "content": content, **extra}, ensure_ascii=False)


async def test_c0565_post_body_media_tag_is_downloaded(tmp_path: Path) -> None:
    api = _FakeAPI(b"video-bytes")
    parser = MessageParser(api, tmp_path)  # type: ignore[arg-type]
    content = _post(
        [
            [
                {"tag": "text", "text": "see this"},
                {"tag": "media", "file_key": "fk_video", "file_name": "v.mp4"},
            ]
        ]
    )

    parts = await parser.parse("om_1", "post", content)

    assert api.calls == [("om_1", "fk_video", "file")]
    saved = [p for p in tmp_path.rglob("*.mp4")]
    assert saved, "embedded video must be saved to disk"
    assert saved[0].read_bytes() == b"video-bytes"
    assert any("视频" in p.get("text", "") for p in parts if p["type"] == "text")


async def test_c0566_post_at_tag_keeps_user_name(tmp_path: Path) -> None:
    parser = MessageParser(_FakeAPI(), tmp_path)  # type: ignore[arg-type]
    content = _post(
        [[{"tag": "text", "text": "hello "}, {"tag": "at", "user_id": "ou_1", "user_name": "张三"}]]
    )

    parts = await parser.parse("om_1", "post", content)

    text = parts[0]["text"]
    assert "张三" in text


async def test_c0566_post_at_all_without_user_name(tmp_path: Path) -> None:
    parser = MessageParser(_FakeAPI(), tmp_path)  # type: ignore[arg-type]
    content = _post([[{"tag": "at", "user_id": "all"}]], title="")

    parts = await parser.parse("om_1", "post", content)

    assert "@all" in parts[0]["text"]


async def test_c1914_image_download_exception_degrades(tmp_path: Path) -> None:
    api = _FakeAPI(TimeoutError("timed out"))
    parser = MessageParser(api, tmp_path)  # type: ignore[arg-type]
    content = json.dumps(
        {
            "title": "",
            "content": [[{"tag": "text", "text": "look"}, {"tag": "img", "image_key": "img_1"}]],
        }
    )

    parts = await parser.parse("om_1", "post", content)

    text = parts[0]["text"]
    assert "look" in text
    assert "图片下载失败" in text


async def test_c1915_attachment_download_exception_keeps_other_attachments(
    tmp_path: Path,
) -> None:
    class _FlakyAPI:
        def __init__(self) -> None:
            self.seen: list[str] = []

        async def download_message_resource(
            self, message_id: str, file_key: str, resource_type: str
        ) -> bytes:
            self.seen.append(file_key)
            if file_key == "bad":
                raise ConnectionError("reset by peer")
            return b"ok"

    api = _FlakyAPI()
    parser = MessageParser(api, tmp_path)  # type: ignore[arg-type]
    content = _post(
        [[{"tag": "text", "text": "two files"}]],
        files=[
            {"file_key": "bad", "file_name": "bad.bin"},
            {"file_key": "good", "file_name": "good.bin"},
        ],
    )

    parts = await parser.parse("om_1", "post", content)

    text = parts[0]["text"]
    assert api.seen == ["bad", "good"]
    assert "附件 bad.bin 下载失败" in text
    assert "附件文件 good.bin" in text
    assert list((tmp_path / "media").glob("*_good.bin"))


async def test_c0569_oversized_attachment_is_not_saved(tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.setattr(parser_mod, "_MAX_MEDIA_BYTES", 4)
    parser = MessageParser(_FakeAPI(b"0123456789"), tmp_path)  # type: ignore[arg-type]

    parts = await parser.parse(
        "om_1", "file", json.dumps({"file_key": "fk", "file_name": "big.bin"})
    )

    assert any("超过上限" in p.get("text", "") for p in parts if p["type"] == "text")
    assert not list((tmp_path / "media").iterdir())


async def test_c0569_old_media_files_are_pruned(tmp_path: Path) -> None:
    media_dir = tmp_path / "media"
    media_dir.mkdir(parents=True, exist_ok=True)
    stale = media_dir / "old.bin"
    stale.write_bytes(b"old")
    old_time = time.time() - (parser_mod._MEDIA_RETENTION_DAYS + 1) * 86400
    os.utime(stale, (old_time, old_time))

    parser = MessageParser(_FakeAPI(b"fresh"), tmp_path)  # type: ignore[arg-type]
    await parser.parse("om_1", "file", json.dumps({"file_key": "fk", "file_name": "new.bin"}))

    assert not stale.exists()
    assert any(p.name.endswith("new.bin") for p in media_dir.iterdir())
