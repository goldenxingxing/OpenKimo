"""飞书 OpenAPI 封装：tenant token 管理 + 消息资源下载 + 回复发送。

知识点（实测踩坑记录）：
- 消息资源下载：GET /im/v1/messages/{id}/resources/{file_key}?type=image|file
  图片类用 type=image；视频/音频/附件（含 post 顶层 files 里的）用 type=file。
- 应用需开通 im:message、im:resource 权限，事件订阅 im.message.receive_v1。
"""

from __future__ import annotations

import asyncio
import logging
import time

import aiohttp

logger = logging.getLogger(__name__)

API_BASE = "https://open.feishu.cn/open-apis"
# 飞书单条文本上限约 150KB（UTF-8 字节），留余量按 140KB 字节截断。
_MAX_TEXT_BYTES = 140_000


class FeishuAPIError(RuntimeError):
    """飞书 OpenAPI 返回非 2xx 响应（异常信息含状态码与响应正文摘要）。"""


async def _raise_for_non_2xx(resp: aiohttp.ClientResponse, action: str) -> None:
    if not 200 <= resp.status < 300:
        body = (await resp.text())[:500]
        raise FeishuAPIError(f"{action}: HTTP {resp.status}, body={body}")


class FeishuAPI:
    def __init__(self, app_id: str, app_secret: str) -> None:
        self.app_id = app_id
        self.app_secret = app_secret
        self._token: str = ""
        self._token_expire: float = 0.0
        self._lock = asyncio.Lock()

    async def tenant_token(self) -> str:
        async with self._lock:
            if self._token and time.time() < self._token_expire - 300:
                return self._token
            async with (
                aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as sess,
                sess.post(
                    f"{API_BASE}/auth/v3/tenant_access_token/internal",
                    json={
                        "app_id": self.app_id,
                        "app_secret": self.app_secret,
                    },
                ) as resp,
            ):
                await _raise_for_non_2xx(resp, "tenant_access_token 获取失败")
                data = await resp.json()
                if data.get("code") != 0:
                    raise RuntimeError(f"tenant_access_token 获取失败: {data.get('msg')}")
                self._token = data["tenant_access_token"]
                self._token_expire = time.time() + data.get("expire", 7200)
                return self._token

    async def download_message_resource(
        self, message_id: str, file_key: str, resource_type: str
    ) -> bytes | None:
        """resource_type: image（图片）| file（视频/音频/附件）。"""
        token = await self.tenant_token()
        url = f"{API_BASE}/im/v1/messages/{message_id}/resources/{file_key}"
        async with (
            aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=120)) as sess,
            sess.get(
                url, params={"type": resource_type}, headers={"Authorization": f"Bearer {token}"}
            ) as resp,
        ):
            if resp.status != 200:
                body = (await resp.text())[:200]
                logger.warning(
                    "[feishu] 资源下载失败 %s %s: HTTP %s %s",
                    resource_type,
                    file_key,
                    resp.status,
                    body,
                )
                return None
            # Feishu reports business failures as HTTP 200 with a JSON error
            # body; that must not be handed back as the resource bytes.
            if (resp.content_type or "").lower().startswith("application/json"):
                body = (await resp.text())[:200]
                logger.warning(
                    "[feishu] 资源下载失败 %s %s: HTTP 200 返回 JSON %s",
                    resource_type,
                    file_key,
                    body,
                )
                return None
            return await resp.read()

    async def reply_text(self, message_id: str, text: str) -> None:
        """回复指定消息（文本）。超长按 UTF-8 字节自动截断（飞书单条上限约 150KB）。"""
        token = await self.tenant_token()
        raw = text.encode("utf-8")
        if len(raw) > _MAX_TEXT_BYTES:
            text = raw[:_MAX_TEXT_BYTES].decode("utf-8", errors="ignore")
        payload = {
            "msg_type": "text",
            "content": _json_dumps({"text": text}),
        }
        async with (
            aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as sess,
            sess.post(
                f"{API_BASE}/im/v1/messages/{message_id}/reply",
                headers={"Authorization": f"Bearer {token}"},
                json=payload,
            ) as resp,
        ):
            try:
                await _raise_for_non_2xx(resp, "回复失败")
            except FeishuAPIError as e:
                logger.warning("[feishu] %s", e)
                raise
            data = await resp.json()
            if data.get("code") != 0:
                logger.warning("[feishu] 回复失败: %s", data.get("msg"))
                raise FeishuAPIError(f"回复失败: code={data.get('code')}, msg={data.get('msg')}")


def _json_dumps(obj: dict) -> str:
    import json

    return json.dumps(obj, ensure_ascii=False)
