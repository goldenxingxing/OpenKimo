"""Regression tests for Feishu bridge OCR fixes (M003, M004, M006, SEC4)."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import aiohttp
import pytest
from feishu_bridge.bot import FeishuOpenKimoBridge
from feishu_bridge.feishu_api import FeishuAPI, FeishuAPIError
from feishu_bridge.openkimo import OpenKimoClient
from feishu_bridge.session_map import SessionMap


class _FakeHTTPResponse:
    def __init__(self, status: int, body: str, payload: dict | None = None) -> None:
        self.status = status
        self._body = body
        self._payload = payload
        self.json_calls = 0

    async def __aenter__(self) -> _FakeHTTPResponse:
        return self

    async def __aexit__(self, *exc: Any) -> bool:
        return False

    async def text(self) -> str:
        return self._body

    async def json(self) -> dict:
        self.json_calls += 1
        if self._payload is None:
            raise AssertionError("non-JSON response must not call resp.json()")
        return self._payload


class _FakeHTTPSession:
    def __init__(self, resp: _FakeHTTPResponse) -> None:
        self._resp = resp

    async def __aenter__(self) -> _FakeHTTPSession:
        return self

    async def __aexit__(self, *exc: Any) -> bool:
        return False

    def post(self, *args: Any, **kwargs: Any) -> _FakeHTTPResponse:
        return self._resp


def _patch_http_response(monkeypatch: pytest.MonkeyPatch, resp: _FakeHTTPResponse) -> None:
    monkeypatch.setattr(
        "feishu_bridge.feishu_api.aiohttp.ClientSession",
        lambda **kwargs: _FakeHTTPSession(resp),
    )


@pytest.mark.parametrize(
    ("status", "body"),
    [(502, "<html>502 Bad Gateway</html>"), (503, "upstream unavailable")],
)
async def test_m003_tenant_token_non_2xx_raises_with_status_and_body(
    monkeypatch: pytest.MonkeyPatch, status: int, body: str
) -> None:
    resp = _FakeHTTPResponse(status, body)
    _patch_http_response(monkeypatch, resp)

    with pytest.raises(FeishuAPIError) as exc_info:
        await FeishuAPI("app-id", "secret").tenant_token()

    assert str(status) in str(exc_info.value)
    assert body in str(exc_info.value)
    assert resp.json_calls == 0


async def test_m003_reply_text_non_2xx_html_raises_instead_of_content_type_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    html = "<html><body>Bad Gateway</body></html>"
    resp = _FakeHTTPResponse(502, html)
    _patch_http_response(monkeypatch, resp)
    api = FeishuAPI("app-id", "secret")
    api._token = "cached-token"
    api._token_expire = 10**12

    with pytest.raises(FeishuAPIError) as exc_info:
        await api.reply_text("om_1", "hello")

    assert "502" in str(exc_info.value)
    assert html in str(exc_info.value)
    assert resp.json_calls == 0


async def test_m003_json_success_paths_still_work(monkeypatch: pytest.MonkeyPatch) -> None:
    token_resp = _FakeHTTPResponse(
        200,
        '{"code":0}',
        {"code": 0, "tenant_access_token": "tok-1", "expire": 7200},
    )
    _patch_http_response(monkeypatch, token_resp)
    api = FeishuAPI("app-id", "secret")
    assert await api.tenant_token() == "tok-1"

    reply_resp = _FakeHTTPResponse(200, '{"code":0}', {"code": 0})
    _patch_http_response(monkeypatch, reply_resp)
    await api.reply_text("om_1", "hello")
    assert reply_resp.json_calls == 1


class _FakeWS:
    def __init__(self, items: list[Any]) -> None:
        self._items = list(items)
        self.close_code = 1006
        self.sent: list[dict] = []

    async def __aenter__(self) -> _FakeWS:
        return self

    async def __aexit__(self, *exc: Any) -> bool:
        return False

    def __aiter__(self) -> _FakeWS:
        return self

    async def __anext__(self) -> Any:
        if not self._items:
            raise StopAsyncIteration
        item = self._items.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    async def send_json(self, payload: dict) -> None:
        self.sent.append(payload)


class _FakeWSSession:
    def __init__(self, ws: _FakeWS, calls: list[tuple[str, dict]]) -> None:
        self._ws = ws
        self._calls = calls

    async def __aenter__(self) -> _FakeWSSession:
        return self

    async def __aexit__(self, *exc: Any) -> bool:
        return False

    def ws_connect(self, url: str, **kwargs: Any) -> _FakeWS:
        self._calls.append((url, kwargs))
        return self._ws


def _ws_message(payload: dict) -> SimpleNamespace:
    return SimpleNamespace(type=aiohttp.WSMsgType.TEXT, data=json.dumps(payload))


def _history_message() -> SimpleNamespace:
    return _ws_message({"method": "history_complete"})


def _text_part(text: str) -> SimpleNamespace:
    return _ws_message(
        {
            "method": "event",
            "params": {"type": "ContentPart", "payload": {"type": "text", "text": text}},
        }
    )


def _turn_end() -> SimpleNamespace:
    return _ws_message(
        {
            "method": "event",
            "params": {"type": "TurnEnd", "payload": {"interrupt_reason": None}},
        }
    )


def _patch_ws(monkeypatch: pytest.MonkeyPatch, ws: _FakeWS) -> list[tuple[str, dict]]:
    calls: list[tuple[str, dict]] = []
    monkeypatch.setattr(
        "feishu_bridge.openkimo.aiohttp.ClientSession",
        lambda **kwargs: _FakeWSSession(ws, calls),
    )
    return calls


async def test_sec4_and_m004_normal_turn_uses_bearer_header_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = _FakeWS([_history_message(), _text_part("完整"), _text_part("回答"), _turn_end()])
    calls = _patch_ws(monkeypatch, ws)
    client = OpenKimoClient("http://127.0.0.1:8080/", token="top-secret")

    assert client._ws_url("sid-1") == "ws://127.0.0.1:8080/api/sessions/sid-1/stream"
    assert await client.prompt("sid-1", "hi") == "完整回答"
    assert len(ws.sent) == 1
    url, kwargs = calls[0]
    assert url == "ws://127.0.0.1:8080/api/sessions/sid-1/stream"
    assert "?" not in url and "top-secret" not in url
    assert kwargs["headers"] == {"Authorization": "Bearer top-secret"}


def test_sec4_wss_url_never_contains_token_query() -> None:
    client = OpenKimoClient("https://example.test", token="secret-with-special")
    url = client._ws_url("abc")
    assert url == "wss://example.test/api/sessions/abc/stream"


@pytest.mark.parametrize(
    ("tail", "match"),
    [
        ([SimpleNamespace(type=aiohttp.WSMsgType.CLOSED, data="")], "TurnEnd 前关闭"),
        ([SimpleNamespace(type=aiohttp.WSMsgType.ERROR, data="")], "TurnEnd 前关闭"),
        ([], "TurnEnd 前意外结束"),
        ([aiohttp.ClientConnectionError("connection reset by peer")], "连接异常"),
        ([TimeoutError("timed out")], "连接异常"),
    ],
)
async def test_m004_partial_text_is_not_returned_when_connection_drops(
    monkeypatch: pytest.MonkeyPatch, tail: list[Any], match: str
) -> None:
    ws = _FakeWS([_history_message(), _text_part("不该返回的半截回答"), *tail])
    _patch_ws(monkeypatch, ws)

    with pytest.raises(RuntimeError, match=match):
        await OpenKimoClient("http://localhost:8080", token="tok").prompt("sid-1", "hi")

    assert len(ws.sent) == 1, "prompt should have been sent before the simulated drop"


async def test_m004_jsonrpc_error_still_raises_runtime_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    err = _ws_message({"jsonrpc": "2.0", "id": "1", "error": {"message": "bad prompt"}})
    ws = _FakeWS([_history_message(), err])
    _patch_ws(monkeypatch, ws)

    with pytest.raises(RuntimeError, match="bad prompt"):
        await OpenKimoClient("http://localhost:8080").prompt("sid-1", "hi")


async def test_bot_catches_prompt_runtime_error_replies_once_without_retry() -> None:
    err = RuntimeError("会话流在 TurnEnd 前关闭，回复不完整")
    bridge = FeishuOpenKimoBridge.__new__(FeishuOpenKimoBridge)
    bridge.cfg = {"show_thinking": False}
    bridge.parser = SimpleNamespace(parse=AsyncMock(return_value="原始问题"))
    bridge.sessions = SimpleNamespace(get=lambda open_id: "sid-1")
    bridge.ok = SimpleNamespace(prompt=AsyncMock(side_effect=err))
    bridge.api = SimpleNamespace(reply_text=AsyncMock())
    message = SimpleNamespace(message_type="text", content="原始问题")

    await bridge._handle_inner("ou_1", "om_1", message)

    bridge.ok.prompt.assert_awaited_once()
    bridge.api.reply_text.assert_awaited_once_with("om_1", f"❌ OpenKimo 调用失败: {err}")


async def test_bot_parse_failure_from_token_endpoint_replies_with_details() -> None:
    err = FeishuAPIError("tenant_access_token 获取失败: HTTP 502, body=Bad Gateway")
    bridge = FeishuOpenKimoBridge.__new__(FeishuOpenKimoBridge)
    bridge.parser = SimpleNamespace(parse=AsyncMock(side_effect=err))
    bridge.api = SimpleNamespace(reply_text=AsyncMock())
    message = SimpleNamespace(message_type="image", content="{}")

    await bridge._handle_inner("ou_1", "om_1", message)

    bridge.api.reply_text.assert_awaited_once_with("om_1", f"❌ 消息解析失败: {err}")


@pytest.mark.parametrize("raw", ["null", "[]", "[1, 2]", "42", '"text"', "true"])
def test_m006_non_dict_json_falls_back_to_empty_dict(tmp_path: Path, raw: str) -> None:
    path = tmp_path / "session_map.json"
    path.write_text(raw, encoding="utf-8")

    sessions = SessionMap(path)
    assert sessions.get("ou_1") is None

    sessions.set("ou_1", "sid-1")
    assert json.loads(path.read_text(encoding="utf-8")) == {"ou_1": "sid-1"}
    assert SessionMap(path).get("ou_1") == "sid-1"


def test_m006_dict_json_still_loads(tmp_path: Path) -> None:
    path = tmp_path / "session_map.json"
    path.write_text('{"ou_1": "sid-old"}', encoding="utf-8")
    assert SessionMap(path).get("ou_1") == "sid-old"
