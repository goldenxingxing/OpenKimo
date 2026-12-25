"""飞书消息解析：把各种 msg_type 的消息转成 OpenKimo user_input。

核心坑（2026-11-18 实测定位）：
- 新版飞书发送视频/文件时，消息是 post 类型，附件挂在 content 顶层
  `files` 数组（[{"file_key","file_name"}]），正文 content 里只有文字。
  只解析 content 内的 tag 会静默丢附件。
- 图片消息（image 类型）：content.image_key，用 type=image 下载。
- 视频/音频/附件：content.file_key，用 type=file 下载。

输出策略：
- 文本          -> text part
- 图片（小图）  -> image_url data URI（模型直接看图）
- 图片（大图）/ 视频 / 音频 / 文件 -> 存到 data/media/，text 里给路径+操作建议
"""

from __future__ import annotations

import base64
import json
import logging
import time
import uuid
from pathlib import Path
from typing import Any

from .feishu_api import FeishuAPI

logger = logging.getLogger(__name__)

# base64 超过该长度（约 1.9MB 原图）不内联，改存盘。
_MAX_B64_INLINE = 2_500_000

# 单个附件/图片落盘上限（50MB），超限不写盘。
_MAX_MEDIA_BYTES = 50 * 1024 * 1024
# media_dir 保留期（天）：超期的旧文件在下次保存时清理，避免磁盘无限增长。
_MEDIA_RETENTION_DAYS = 7

_VIDEO_SUFFIXES = {".mp4", ".mov", ".webm", ".avi", ".mkv", ".m4v"}
_AUDIO_SUFFIXES = {".wav", ".mp3", ".opus", ".m4a", ".aac", ".ogg"}
_MIME_SUFFIXES = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/gif": ".gif",
    "image/webp": ".webp",
}


def _sniff_image_mime(b64: str) -> str:
    try:
        head = base64.b64decode(b64[:32] + "==")
    except Exception:
        return "image/jpeg"
    if head.startswith(b"\x89PNG"):
        return "image/png"
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head.startswith(b"GIF8"):
        return "image/gif"
    if head.startswith(b"RIFF") and b"WEBP" in head[:16]:
        return "image/webp"
    return "image/jpeg"


class MessageParser:
    def __init__(self, api: FeishuAPI, data_dir: Path) -> None:
        self.api = api
        self.media_dir = data_dir / "media"
        self.media_dir.mkdir(parents=True, exist_ok=True)

    async def parse(self, message_id: str, msg_type: str, content_raw: str) -> list[dict[str, Any]]:
        try:
            content = json.loads(content_raw) if content_raw else {}
        except json.JSONDecodeError:
            return [{"type": "text", "text": content_raw}]

        parts: list[dict[str, Any]] = []
        text_bits: list[str] = []

        if msg_type == "text":
            text_bits.append(str(content.get("text", "")))
        elif msg_type == "image":
            await self._handle_image(
                message_id, str(content.get("image_key", "")), parts, text_bits
            )
        elif msg_type == "media":
            await self._handle_attachment(
                message_id,
                str(content.get("file_key", "")),
                str(content.get("file_name", "")) or "video.mp4",
                parts,
                text_bits,
            )
        elif msg_type == "file":
            await self._handle_attachment(
                message_id,
                str(content.get("file_key", "")),
                str(content.get("file_name", "")) or "file.bin",
                parts,
                text_bits,
            )
        elif msg_type == "audio":
            await self._handle_attachment(
                message_id,
                str(content.get("file_key", "")),
                str(content.get("file_name", "")) or "audio.opus",
                parts,
                text_bits,
            )
        elif msg_type == "post":
            self._parse_post_text(content, text_bits)
            # 正文内嵌图片/视频（老结构）
            for seg in self._iter_post_tags(content):
                tag = seg.get("tag")
                if tag == "img":
                    await self._handle_image(
                        message_id, str(seg.get("image_key", "")), parts, text_bits
                    )
                elif tag == "media":
                    await self._handle_attachment(
                        message_id,
                        str(seg.get("file_key", "")),
                        str(seg.get("file_name", "")) or "video.mp4",
                        parts,
                        text_bits,
                    )
            # 顶层 files 附件（新结构，视频/文件都在这里）——核心修复
            for f in content.get("files") or []:
                if not isinstance(f, dict):
                    continue
                await self._handle_attachment(
                    message_id,
                    str(f.get("file_key", "")),
                    str(f.get("file_name", "")) or "file.bin",
                    parts,
                    text_bits,
                )
        else:
            text_bits.append(f"[不支持的消息类型: {msg_type}]")

        text = "\n".join(t for t in text_bits if t and t.strip()).strip()
        if text:
            parts.insert(0, {"type": "text", "text": text})
        return parts

    # ------------------------------------------------------------------ #
    def _iter_post_tags(self, content: dict) -> Any:
        for para in content.get("content") or []:
            items = para if isinstance(para, list) else [para]
            for seg in items:
                if isinstance(seg, dict):
                    yield seg

    def _parse_post_text(self, content: dict, text_bits: list[str]) -> None:
        title = str(content.get("title") or "").strip()
        if title:
            text_bits.append(title)
        for para in content.get("content") or []:
            items = para if isinstance(para, list) else [para]
            line = ""
            for seg in items:
                if not isinstance(seg, dict):
                    continue
                tag = seg.get("tag")
                if tag == "text":
                    line += str(seg.get("text", ""))
                elif tag == "a":
                    href = str(seg.get("href", "")).strip()
                    t = str(seg.get("text", ""))
                    line += f"{t}({href})" if href else t
                elif tag == "at":
                    # 富文本 post 的 at 段把展示名放在 user_name；name 是纯文本消息用的字段。
                    mentioned = str(seg.get("user_name") or seg.get("name") or "")
                    if not mentioned and str(seg.get("user_id", "")).lower() in (
                        "all",
                        "@_all",
                    ):
                        mentioned = "@all"
                    line += f"@{mentioned}" if mentioned else ""
            if line.strip():
                text_bits.append(line)

    # ------------------------------------------------------------------ #
    async def _handle_image(
        self,
        message_id: str,
        image_key: str,
        parts: list[dict],
        text_bits: list[str],
    ) -> None:
        if not image_key:
            return
        try:
            data = await self.api.download_message_resource(message_id, image_key, "image")
        except Exception as exc:
            # 传输超时 / 连接错误 / 取 token 失败会抛异常而非返回 None；
            # 单张图降级，不能让整次解析失败。
            logger.warning("failed to download image %s: %s", image_key, exc)
            data = None
        if not data:
            text_bits.append("[图片下载失败]")
            return
        b64 = base64.b64encode(data).decode("ascii")
        if len(b64) <= _MAX_B64_INLINE:
            parts.append(
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:{_sniff_image_mime(b64)};base64,{b64}"},
                }
            )
        else:
            if len(data) > _MAX_MEDIA_BYTES:
                text_bits.append(f"[图片体积 {len(data)} 字节超过上限，未保存]")
                return
            ext = _MIME_SUFFIXES.get(_sniff_image_mime(b64), ".jpg")
            path = self._save(data, f"image{ext}")
            text_bits.append(
                f"[用户发送了一张图片，已保存到: {path}，请用 ReadMediaFile 工具查看内容]"
            )

    async def _handle_attachment(
        self,
        message_id: str,
        file_key: str,
        file_name: str,
        parts: list[dict],
        text_bits: list[str],
    ) -> None:
        if not file_key:
            return
        try:
            data = await self.api.download_message_resource(message_id, file_key, "file")
        except Exception as exc:
            # 同 _handle_image：下载异常逐附件降级，其余段落继续解析。
            logger.warning("failed to download attachment %s: %s", file_key, exc)
            data = None
        if not data:
            text_bits.append(f"[附件 {file_name} 下载失败]")
            return
        if len(data) > _MAX_MEDIA_BYTES:
            text_bits.append(f"[附件 {file_name} 体积 {len(data)} 字节超过上限，未保存]")
            return
        path = self._save(data, file_name)
        suffix = Path(file_name).suffix.lower()
        if suffix in _VIDEO_SUFFIXES:
            text_bits.append(
                f"[用户发送了一个视频，已保存到: {path}，"
                "请用 ffmpeg 抽取关键帧保存为图片后，"
                "用 ReadMediaFile 逐帧查看并回答用户问题]"
            )
        elif suffix in _AUDIO_SUFFIXES:
            text_bits.append(f"[用户发送了一段语音，已保存到: {path}，请用工具转文字或分析后回答]")
        else:
            text_bits.append(
                f"[用户发送了附件文件 {file_name}，已保存到: {path}，请用工具读取内容后回答]"
            )

    def _save(self, data: bytes, name: str) -> str:
        suffix = Path(name).suffix[:12]
        stem = Path(name).stem
        safe_stem = (
            "".join(c for c in stem if c.isalnum() or c in ".-_")[: 60 - len(suffix)] or "file"
        )
        safe = safe_stem + suffix
        path = self.media_dir / f"{uuid.uuid4().hex[:8]}_{safe}"
        path.write_bytes(data)
        self._prune_media()
        return str(path)

    def _prune_media(self) -> None:
        """Drop media files older than the retention window (best effort)."""
        cutoff = time.time() - _MEDIA_RETENTION_DAYS * 86400
        try:
            entries = list(self.media_dir.iterdir())
        except OSError:
            return
        for entry in entries:
            try:
                if entry.is_file() and entry.stat().st_mtime < cutoff:
                    entry.unlink()
            except OSError:
                continue
