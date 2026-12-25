"""Regression tests for OCR fix package pkg_008 (FetchURL SSRF + redirect + offload)."""

from __future__ import annotations

import socket
import sys
import threading
import types
from typing import Any

import pytest

from kimo_cli.tools.web import fetch as fetch_module
from kimo_cli.tools.web.fetch import FetchURL, Params

_PUBLIC_IP = "93.184.216.34"


def _fake_getaddrinfo(host: str, port: Any = 0, *args: Any, **kwargs: Any) -> Any:
    if host == "public.example.com":
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (_PUBLIC_IP, port))]
    raise socket.gaierror("no such host")


@pytest.fixture(autouse=True)
def _public_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("KIMO_FETCH_ALLOW_PRIVATE_IPS", raising=False)
    monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo)


# C1063: scheme and port are validated before resolving/connecting.
@pytest.mark.parametrize(
    "url",
    [
        "file:///etc/passwd",
        "ftp://public.example.com/x",
        "gopher://public.example.com/",
        "http://public.example.com:0/",
        "http://public.example.com:99999/",
        "http://public.example.com:abc/",
    ],
)
def test_unsupported_scheme_or_bad_port_is_rejected(url: str) -> None:
    assert fetch_module._resolve_safe_addresses(url) is None
    assert fetch_module._is_safe_url(url) is False


def test_valid_http_url_still_resolves() -> None:
    resolved = fetch_module._resolve_safe_addresses("https://public.example.com/path")
    assert resolved == ("public.example.com", [_PUBLIC_IP])


# ---------------------------------------------------------------------------
# fake aiohttp session
# ---------------------------------------------------------------------------


class _Stream:
    def __init__(self, body: bytes) -> None:
        self._body = body

    async def iter_chunked(self, n: int):
        yield self._body


class _Resp:
    def __init__(self, status: int, headers: dict[str, str], body: bytes) -> None:
        self.status = status
        self.headers = headers
        self.charset = "utf-8"
        self.content = _Stream(body)


class _CM:
    def __init__(self, value: Any) -> None:
        self._value = value

    async def __aenter__(self) -> Any:
        return self._value

    async def __aexit__(self, *args: Any) -> bool:
        return False


class _Session:
    def __init__(self, responses: list[_Resp], calls: list[str]) -> None:
        self._responses = responses
        self._calls = calls

    async def __aenter__(self) -> _Session:
        return self

    async def __aexit__(self, *args: Any) -> bool:
        return False

    def get(self, url: str, **kwargs: Any) -> _CM:
        self._calls.append(url)
        return _CM(self._responses.pop(0))


def _install_session(monkeypatch: pytest.MonkeyPatch, responses: list[_Resp]) -> list[str]:
    calls: list[str] = []
    pending = list(responses)

    def _make(**kwargs: Any) -> _Session:
        return _Session(pending, calls)

    monkeypatch.setattr(fetch_module, "new_client_session", _make)
    return calls


# C1065: 3xx responses are followed (re-validated) instead of parsed as content.
async def test_redirect_is_followed_and_revalidated(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fetch_module.trafilatura, "extract", lambda *a, **k: "redirected text")
    calls = _install_session(
        monkeypatch,
        [
            _Resp(302, {"Location": "/next"}, b""),
            _Resp(200, {"Content-Type": "text/html"}, b"<html>ok</html>"),
        ],
    )

    result = await FetchURL.fetch_with_http_get(Params(url="https://public.example.com/start"))

    assert not result.is_error
    assert "redirected text" in result.output
    assert calls == ["https://public.example.com/start", "https://public.example.com/next"]


async def test_redirect_loop_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _install_session(
        monkeypatch,
        [_Resp(302, {"Location": "/again"}, b"") for _ in range(10)],
    )

    result = await FetchURL.fetch_with_http_get(Params(url="https://public.example.com/start"))

    assert result.is_error
    assert "redirect" in result.message.lower()
    assert len(calls) == fetch_module._MAX_REDIRECTS + 1


async def test_redirect_to_blocked_target_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_session(monkeypatch, [_Resp(302, {"Location": "http://127.0.0.1/admin"}, b"")])

    result = await FetchURL.fetch_with_http_get(Params(url="https://public.example.com/start"))

    assert result.is_error
    assert "blocked for security reasons" in result.message


# C1066: trafilatura.extract must not run on the event loop thread.
async def test_html_extraction_runs_off_the_event_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[int] = []

    def _spy(*args: Any, **kwargs: Any) -> str:
        seen.append(threading.get_ident())
        return "extracted"

    monkeypatch.setattr(fetch_module.trafilatura, "extract", _spy)
    _install_session(
        monkeypatch,
        [_Resp(200, {"Content-Type": "text/html"}, b"<html><body>hi</body></html>")],
    )

    result = await FetchURL.fetch_with_http_get(Params(url="https://public.example.com/"))

    assert not result.is_error
    assert seen and seen[0] != threading.get_ident()


# ---------------------------------------------------------------------------
# fake playwright
# ---------------------------------------------------------------------------


class _FakeRoute:
    def __init__(self, url: str) -> None:
        self.request = types.SimpleNamespace(url=url)
        self.continued = False

    async def abort(self) -> None:
        raise AssertionError("should not abort")

    async def continue_(self) -> None:
        self.continued = True


class _FakePage:
    def __init__(self) -> None:
        self.url = "https://public.example.com/"

    async def route(self, pattern: str, handler: Any) -> None:
        self._handler = handler
        await handler(_FakeRoute(self.url))

    async def goto(self, url: str, **kwargs: Any) -> None:
        return None

    async def wait_for_timeout(self, ms: int) -> None:
        return None

    async def content(self) -> str:
        return "<html><body><article><p>hello</p></article></body></html>"


class _FakeBrowser:
    def __init__(self, page: _FakePage, launches: list[dict[str, Any]]) -> None:
        self._page = page
        self._launches = launches

    async def new_context(self, **kwargs: Any) -> Any:
        page = self._page

        class _Ctx:
            async def new_page(self) -> _FakePage:
                return page

        return _Ctx()

    async def close(self) -> None:
        return None


def _install_fake_playwright(
    monkeypatch: pytest.MonkeyPatch, page: _FakePage
) -> list[dict[str, Any]]:
    launches: list[dict[str, Any]] = []
    browser = _FakeBrowser(page, launches)

    class _PW:
        def __init__(self) -> None:
            async def _launch(**kwargs: Any) -> _FakeBrowser:
                launches.append(kwargs)
                return browser

            self.chromium = types.SimpleNamespace(launch=_launch)

    class _CM:
        async def __aenter__(self) -> _PW:
            return _PW()

        async def __aexit__(self, *args: Any) -> bool:
            return False

    fake_pkg = types.ModuleType("playwright")
    fake_pkg.__path__ = []  # type: ignore[attr-defined]
    fake_async_api = types.ModuleType("playwright.async_api")
    fake_async_api.async_playwright = lambda: _CM()  # type: ignore[attr-defined]
    fake_pkg.async_api = fake_async_api  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "playwright", fake_pkg)
    monkeypatch.setitem(sys.modules, "playwright.async_api", fake_async_api)
    return launches


# C2051: Chromium is pinned to the validated addresses of the target host.
async def test_playwright_pins_validated_addresses(monkeypatch: pytest.MonkeyPatch) -> None:
    launches = _install_fake_playwright(monkeypatch, _FakePage())
    monkeypatch.setattr(fetch_module, "_is_safe_url", lambda _url: True)
    monkeypatch.setattr(fetch_module.trafilatura, "extract", lambda *a, **k: "pw text")

    result = await FetchURL._fetch_with_playwright(Params(url="https://public.example.com/"))

    assert not result.is_error
    assert launches
    args = launches[0]["args"]
    assert f"--host-resolver-rules=MAP public.example.com {_PUBLIC_IP}" in args


# C1067: browser-path extraction also runs off the event loop thread.
async def test_playwright_extraction_runs_off_the_event_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_fake_playwright(monkeypatch, _FakePage())
    monkeypatch.setattr(fetch_module, "_is_safe_url", lambda _url: True)
    seen: list[int] = []

    def _spy(*args: Any, **kwargs: Any) -> str:
        seen.append(threading.get_ident())
        return "pw text"

    monkeypatch.setattr(fetch_module.trafilatura, "extract", _spy)

    result = await FetchURL._fetch_with_playwright(Params(url="https://public.example.com/"))

    assert not result.is_error
    assert seen and seen[0] != threading.get_ident()
