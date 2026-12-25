"""Regression tests for FetchURL SSRF (C22 / SEC4) and size-cap (M045) fixes."""

from __future__ import annotations

import socket
import sys
import types
from typing import Any

import pytest

from kimo_cli.tools.web import fetch as fetch_module
from kimo_cli.tools.web.fetch import FetchURL, Params

_PUBLIC_IP = "93.184.216.34"


def _fake_getaddrinfo(host: str, port: int, *args: Any, **kwargs: Any) -> list[Any]:
    if "internal" in host or "unresolvable" in host:
        if "unresolvable" in host:
            raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (_PUBLIC_IP, port))]


# ---------------------------------------------------------------------------
# C22: _is_safe_url fails closed on DNS failure
# ---------------------------------------------------------------------------


def test_is_safe_url_gaierror_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("KIMO_FETCH_ALLOW_PRIVATE_IPS", raising=False)

    def _raise_gaierror(*args: Any, **kwargs: Any) -> Any:
        raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")

    monkeypatch.setattr(socket, "getaddrinfo", _raise_gaierror)
    assert fetch_module._is_safe_url("https://unresolvable.example/page") is False


def test_is_safe_url_empty_dns_result_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: [])
    assert fetch_module._is_safe_url("https://empty-dns.example/page") is False


def test_is_safe_url_public_dns_still_allowed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("KIMO_FETCH_ALLOW_PRIVATE_IPS", raising=False)
    monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo)
    assert fetch_module._is_safe_url("https://public.example.com/page") is True
    assert fetch_module._is_safe_url("https://internal.example/page") is False


# ---------------------------------------------------------------------------
# M045: HTTP response streaming stops at byte cap instead of reading full body
# ---------------------------------------------------------------------------


class _FakeStreamContent:
    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks
        self.bytes_yielded = 0
        self.chunks_yielded = 0

    async def iter_chunked(self, n: int):
        for chunk in self._chunks:
            # Simulate StreamReader chunking up to n bytes.
            for offset in range(0, len(chunk), n):
                piece = chunk[offset : offset + n]
                self.bytes_yielded += len(piece)
                self.chunks_yielded += 1
                yield piece


class _FakeResponse:
    status = 200
    headers = {"Content-Type": "text/plain; charset=utf-8"}
    charset = "utf-8"

    def __init__(self, content: _FakeStreamContent) -> None:
        self.content = content


class _FakeCM:
    def __init__(self, value: Any) -> None:
        self._value = value

    async def __aenter__(self) -> Any:
        return self._value

    async def __aexit__(self, *args: Any) -> bool:
        return False


class _FakeSession:
    def __init__(self, response: _FakeResponse) -> None:
        self._response = response

    async def __aenter__(self) -> _FakeSession:
        return self

    async def __aexit__(self, *args: Any) -> bool:
        return False

    def get(self, *args: Any, **kwargs: Any) -> _FakeCM:
        return _FakeCM(self._response)


@pytest.fixture
def _patch_http_session(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(
        fetch_module,
        "_resolve_safe_addresses",
        lambda url, **kwargs: ("public.example.com", [_PUBLIC_IP]),
    )

    def _install(response: _FakeResponse) -> None:
        monkeypatch.setattr(fetch_module, "new_client_session", lambda **kw: _FakeSession(response))

    return _install


async def test_http_fetch_stops_reading_at_max_bytes(
    monkeypatch: pytest.MonkeyPatch, _patch_http_session: Any
) -> None:
    monkeypatch.setattr(fetch_module, "MAX_FETCH_BYTES", 256 * 1024)
    # 5 MB total body in 64 KiB chunks, valid HTML text in the prefix.
    chunk = b"<p>bounded prefix content</p>\n" * 2048
    total_chunks = 80
    content = _FakeStreamContent([chunk for _ in range(total_chunks)])
    _patch_http_session(_FakeResponse(content))

    result = await FetchURL.fetch_with_http_get(Params(url="https://public.example.com/"))

    assert not result.is_error
    assert "bounded prefix content" in result.output
    # Must have stopped long before consuming the whole body.
    assert content.bytes_yielded < 1024 * 1024
    assert content.chunks_yielded < total_chunks * 4


async def test_http_fetch_bad_charset_and_binary_errors_tolerated(
    monkeypatch: pytest.MonkeyPatch, _patch_http_session: Any
) -> None:
    monkeypatch.setattr(fetch_module, "MAX_FETCH_BYTES", 4096)
    content = _FakeStreamContent([b"\xff\xfe broken utf8 body \x80" * 50])
    response = _FakeResponse(content)
    response.charset = "not-a-real-charset"  # type: ignore[assignment]
    _patch_http_session(response)

    result = await FetchURL.fetch_with_http_get(Params(url="https://public.example.com/"))
    # Decoding errors must not raise; result is either extracted or clean tool error.
    assert isinstance(result.is_error, bool)


# ---------------------------------------------------------------------------
# M045 + SEC4-FETCH-PW-SSRF: Playwright route guard + bounded page.content
# ---------------------------------------------------------------------------


class _FakeRoute:
    def __init__(self, url: str, resource_type: str = "document", body: bytes = b"") -> None:
        self.request = types.SimpleNamespace(url=url, resource_type=resource_type)
        self.body_bytes = body
        self.aborted = False
        self.continued = False
        self.fulfilled_body: bytes | None = None

    async def abort(self) -> None:
        self.aborted = True

    async def continue_(self) -> None:
        self.continued = True

    async def fetch(self) -> Any:
        route_self = self

        class _Resp:
            async def body(self) -> bytes:
                return route_self.body_bytes

        return _Resp()

    async def fulfill(self, *, response: Any, body: bytes) -> None:
        self.fulfilled_body = body


class _FakePage:
    def __init__(self, goto_urls: list[str]) -> None:
        self.url = goto_urls[0] if goto_urls else "https://public.example.com/"
        self._goto_urls = goto_urls
        self._handler: Any = None
        self.routes: list[_FakeRoute] = []

    async def route(self, pattern: str, handler: Any) -> None:
        assert pattern == "**/*"
        self._handler = handler

    async def goto(self, url: str, **kwargs: Any) -> None:
        if self._handler is None:
            return
        for target in self._goto_urls:
            body = (
                b"<html><body><article><p>"
                + b"Safe public content. " * 100
                + b"</p></article></body></html>"
            )
            route = _FakeRoute(target, body=body)
            self.routes.append(route)
            await self._handler(route)

    async def wait_for_timeout(self, ms: int) -> None:
        return None

    async def content(self) -> str:
        return "<html><body><article><p>Safe public content.</p></article></body></html>"


class _FakeBrowser:
    def __init__(self, page: _FakePage) -> None:
        self._page = page
        self.closed = False

    async def new_context(self, **kwargs: Any) -> Any:
        page = self._page

        class _Ctx:
            async def new_page(self) -> _FakePage:
                return page

        return _Ctx()

    async def close(self) -> None:
        self.closed = True


class _FakePlaywrightCM:
    def __init__(self, page: _FakePage) -> None:
        self._page = page

    async def __aenter__(self) -> Any:
        browser = _FakeBrowser(self._page)

        class _P:
            chromium = types.SimpleNamespace()

        async def _launch(**kwargs: Any) -> _FakeBrowser:
            return browser

        p = _P()
        p.chromium.launch = _launch  # type: ignore[attr-defined]
        return p

    async def __aexit__(self, *args: Any) -> bool:
        return False


def _install_fake_playwright(monkeypatch: pytest.MonkeyPatch, page: _FakePage) -> None:
    fake_pkg = types.ModuleType("playwright")
    fake_pkg.__path__ = []  # type: ignore[attr-defined]
    fake_async_api = types.ModuleType("playwright.async_api")
    fake_async_api.async_playwright = lambda: _FakePlaywrightCM(page)  # type: ignore[attr-defined]
    fake_pkg.async_api = fake_async_api  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "playwright", fake_pkg)
    monkeypatch.setitem(sys.modules, "playwright.async_api", fake_async_api)


async def test_playwright_route_aborts_private_redirect_before_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("KIMO_FETCH_ALLOW_PRIVATE_IPS", raising=False)
    monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo)

    page = _FakePage(
        [
            "https://public.example.com/start",
            "https://internal.example/metadata",
        ]
    )
    _install_fake_playwright(monkeypatch, page)

    result = await FetchURL._fetch_with_playwright(Params(url="https://public.example.com/start"))

    # Initial public document continues, redirect target aborted before fetch.
    assert len(page.routes) == 2
    first, redirect = page.routes
    assert not first.aborted
    assert first.continued
    assert redirect.aborted
    assert not redirect.continued
    assert redirect.fulfilled_body is None
    # Post-goto page.url remained public in this fake, so fetch succeeds.
    assert not result.is_error


async def test_playwright_route_aborts_non_http_scheme_and_dns_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _raise_gaierror(host: str, *args: Any, **kwargs: Any) -> Any:
        if host == "public.example.com":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (_PUBLIC_IP, 443))]
        raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")

    monkeypatch.setattr(socket, "getaddrinfo", _raise_gaierror)
    page = _FakePage(["https://public.example.com/"])
    _install_fake_playwright(monkeypatch, page)

    result = await FetchURL._fetch_with_playwright(Params(url="https://public.example.com/"))
    assert not result.is_error

    for bad_url in ("file:///etc/passwd", "http://unresolvable.invalid/x"):
        bad_route = _FakeRoute(bad_url, resource_type="subresource")
        await page._handler(bad_route)
        assert bad_route.aborted


async def test_playwright_truncates_oversized_page_content(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(fetch_module, "MAX_FETCH_BYTES", 1024)
    monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo)

    page = _FakePage(["https://public.example.com/"])

    async def _huge_content() -> str:
        return "<html><body><p>" + "A" * 500_000 + "</p></body></html>"

    page.content = _huge_content  # type: ignore[assignment]
    _install_fake_playwright(monkeypatch, page)

    seen_lengths: list[int] = []
    real_extract = fetch_module.trafilatura.extract

    def _spy_extract(html: str, **kwargs: Any) -> str | None:
        seen_lengths.append(len(html))
        return real_extract(html, **kwargs)

    monkeypatch.setattr(fetch_module.trafilatura, "extract", _spy_extract)
    await FetchURL._fetch_with_playwright(Params(url="https://public.example.com/"))

    assert seen_lengths == [1024]


async def test_playwright_aborts_unsafe_subresource_requests() -> None:
    bad_routes = [
        _FakeRoute("http://127.0.0.1:8080/secret", resource_type="image"),
        _FakeRoute("http://169.254.169.254/latest/meta-data", resource_type="script"),
        _FakeRoute("ftp://example.com/file", resource_type="document"),
        _FakeRoute("data:text/html,<script>1</script>", resource_type="document"),
    ]
    for route in bad_routes:
        await fetch_module._playwright_route_handler(route)
        assert route.aborted
        assert not route.continued


async def test_playwright_route_registration_failure_does_not_goto(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo)
    page = _FakePage(["https://public.example.com/"])

    async def _failing_route(pattern: str, handler: Any) -> None:
        raise RuntimeError("route registration failed")

    page.route = _failing_route  # type: ignore[assignment]
    _install_fake_playwright(monkeypatch, page)

    result = await FetchURL._fetch_with_playwright(Params(url="https://public.example.com/"))
    assert result.is_error
    assert page.routes == []


async def test_playwright_without_route_method_still_rechecks_final_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo)
    page = _FakePage(["https://internal.example/after-goto"])
    # Simulate a minimal mock without a route method.
    page.route = None  # type: ignore[assignment]
    _install_fake_playwright(monkeypatch, page)

    result = await FetchURL._fetch_with_playwright(Params(url="https://public.example.com/"))
    assert result.is_error
    assert "redirected to a blocked target" in result.message
