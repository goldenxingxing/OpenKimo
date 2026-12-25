"""Regression tests for OCR findings in skill_install and ToolResultBuilder."""

from __future__ import annotations

import http.client
import io
import socket
import ssl
from pathlib import Path
from typing import Any

import pytest

from kimo_cli.soul.offload import ToolOutputOffloader
from kimo_cli.tools import skill_install
from kimo_cli.tools.skill_install import (
    _HTTPSRedirectHandler,
    _PinnedHTTPSConnection,
    download_skill_archive,
    validate_skill_url,
)
from kimo_cli.tools.utils import ToolResultBuilder


def _addrinfo(ip: str) -> list[tuple[Any, ...]]:
    family = socket.AF_INET6 if ":" in ip else socket.AF_INET
    sockaddr: tuple[Any, ...] = (ip, 443, 0, 0) if family == socket.AF_INET6 else (ip, 443)
    return [(family, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", sockaddr)]


class _FakeRawSocket:
    def close(self) -> None:
        pass


class _FakeTLSSocket:
    """Just enough socket API for http.client over a canned HTTP response."""

    def __init__(self, response: bytes) -> None:
        self._response = response
        self.sent = bytearray()

    def makefile(self, mode: str) -> io.BytesIO:
        return io.BytesIO(self._response)

    def sendall(self, data: bytes) -> None:
        self.sent.extend(data)

    def close(self) -> None:
        pass


def _http_response(status: str, headers: str, body: bytes = b"") -> bytes:
    head = f"HTTP/1.1 {status}\r\nConnection: close\r\nContent-Length: {len(body)}\r\n{headers}\r\n"
    return head.encode("ascii") + body


# ---------------------------------------------------------------------------
# C20: non-canonical IPv4 literals must be normalized before internal-IP checks
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "host",
    [
        "2130706433",  # pure decimal 127.0.0.1
        "0x7f000001",  # hex 127.0.0.1
        "0X7F000001",
        "0177.0.0.1",  # octal octet
        "017700000001",  # pure octal integer
        "127.1",  # short 2-part form
        "127.0.1",
        "0x7f.1",  # mixed hex/decimal short form
        "0x7f.0.1",
        "0x7f.0.0.1",
        "0xa000001",  # 10.0.0.1
        "0xac100001",  # 172.16.0.1
        "0xc0a80001",  # 192.168.0.1
        "2852039166",  # 169.254.169.254 cloud metadata
    ],
)
def test_c20_validate_rejects_noncanonical_internal_ipv4(host: str) -> None:
    with pytest.raises(ValueError, match="not allowed"):
        validate_skill_url(f"https://{host}/s.zip")


@pytest.mark.parametrize("host", ["0x8080808", "16843009", "8.8.8.8"])
def test_c20_public_ipv4_literals_still_allowed(host: str, monkeypatch) -> None:
    def forbidden_getaddrinfo(*args, **kwargs):
        raise AssertionError("IP literals should not trigger DNS resolution")

    monkeypatch.setattr(socket, "getaddrinfo", forbidden_getaddrinfo)
    assert validate_skill_url(f"https://{host}/s.zip") == f"https://{host}/s.zip"


def test_c20_download_does_not_skip_dns_check_for_digit_only_host(monkeypatch) -> None:
    """Even a digit-only hostname resolving to loopback must never reach open()."""
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: _addrinfo("127.0.0.1"))
    open_calls: list[Any] = []

    class FakeOpener:
        def open(self, *args, **kwargs):
            open_calls.append(args)
            raise AssertionError("opener.open must not be reached")

    monkeypatch.setattr(skill_install.urllib.request, "build_opener", lambda *a, **kw: FakeOpener())
    with pytest.raises(ValueError, match="not allowed"):
        download_skill_archive("https://2130706433/s.zip")
    assert open_calls == []


# ---------------------------------------------------------------------------
# C19: redirects must get the same DNS-resolved internal IP checks
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("ip", ["127.0.0.1", "10.1.2.3", "169.254.169.254", "192.168.1.9", "::1"])
def test_c19_redirect_request_rejects_internal_resolved_ip(ip: str, monkeypatch) -> None:
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: _addrinfo(ip))
    handler = _HTTPSRedirectHandler()
    req = skill_install.urllib.request.Request("https://public.example/s.zip")
    with pytest.raises(ValueError, match="not allowed"):
        handler.redirect_request(
            req,
            io.BytesIO(),
            302,
            "Found",
            http.client.HTTPMessage(),
            "https://rebind.example/s.zip",
        )


def test_c19_redirect_request_rejects_integer_loopback(monkeypatch) -> None:
    def fake_getaddrinfo(host, *a, **kw):
        return _addrinfo("127.0.0.1")

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
    handler = _HTTPSRedirectHandler()
    req = skill_install.urllib.request.Request("https://public.example/s.zip")
    with pytest.raises(ValueError, match="not allowed"):
        handler.redirect_request(
            req, io.BytesIO(), 302, "Found", http.client.HTTPMessage(), "https://2130706433/s.zip"
        )


# ---------------------------------------------------------------------------
# M044 / C19: pin TCP connect to preflight-verified IPs, SNI/Host intact
# ---------------------------------------------------------------------------


def test_m044_connect_is_pinned_to_preflight_ip_despite_dns_rebinding(monkeypatch) -> None:
    """getaddrinfo returns public at preflight, loopback afterwards (rebinding).

    The TCP connect must still go to the preflight-verified IP, with TLS SNI
    and the Host header using the original domain.
    """
    calls: dict[str, Any] = {"dns": 0, "connect": [], "sni": [], "sockets": []}

    def fake_getaddrinfo(host, *a, **kw):
        calls["dns"] += 1
        if calls["dns"] == 1:
            return _addrinfo("93.184.216.34")
        return _addrinfo("127.0.0.1")

    def fake_create_connection(target, *a, **kw):
        calls["connect"].append(target)
        return _FakeRawSocket()

    def fake_wrap_socket(self, sock, server_hostname=None):
        calls["sni"].append(server_hostname)
        tls = _FakeTLSSocket(_http_response("200 OK", "", b"archive-bytes"))
        calls["sockets"].append(tls)
        return tls

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
    monkeypatch.setattr(socket, "create_connection", fake_create_connection)
    monkeypatch.setattr(ssl.SSLContext, "wrap_socket", fake_wrap_socket)

    data = download_skill_archive("https://cdn.example.com/s.zip")

    assert data == b"archive-bytes"
    assert calls["connect"] == [("93.184.216.34", 443)]
    assert calls["sni"] == ["cdn.example.com"]
    assert b"Host: cdn.example.com\r\n" in bytes(calls["sockets"][0].sent)


def test_c19_download_blocks_redirect_to_internal_resolving_domain(monkeypatch) -> None:
    """End-to-end redirect through the real opener must not touch the target."""
    connect_targets: list[tuple[str, int]] = []
    tls_sockets: list[_FakeTLSSocket] = []

    def fake_getaddrinfo(host, *a, **kw):
        host = str(host).strip("[]")
        if host == "start.example.com":
            return _addrinfo("93.184.216.34")
        if host == "evil.example.com":
            return _addrinfo("127.0.0.1")
        raise AssertionError(f"unexpected DNS lookup for {host}")

    def fake_create_connection(target, *a, **kw):
        connect_targets.append(target)
        if target[0] == "127.0.0.1":
            raise AssertionError("connected to loopback via redirect")
        return _FakeRawSocket()

    def fake_wrap_socket(self, sock, server_hostname=None):
        tls = _FakeTLSSocket(
            _http_response(
                "302 Found",
                "Location: https://evil.example.com/steal.zip\r\n",
            )
        )
        tls_sockets.append(tls)
        return tls

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
    monkeypatch.setattr(socket, "create_connection", fake_create_connection)
    monkeypatch.setattr(ssl.SSLContext, "wrap_socket", fake_wrap_socket)

    with pytest.raises(ValueError, match="not allowed"):
        download_skill_archive("https://start.example.com/a.zip")

    assert connect_targets == [("93.184.216.34", 443)]


def test_c19_safe_redirect_follows_with_pinned_ips(monkeypatch) -> None:
    connect_targets: list[tuple[str, int]] = []
    responses = iter(
        [
            _http_response(
                "302 Found",
                "Location: https://cdn.example.com/final.zip\r\n",
            ),
            _http_response("200 OK", "", b"payload"),
        ]
    )

    def fake_getaddrinfo(host, *a, **kw):
        mapping = {
            "start.example.com": "93.184.216.34",
            "cdn.example.com": "93.184.216.33",
        }
        return _addrinfo(mapping[str(host)])

    def fake_create_connection(target, *a, **kw):
        connect_targets.append(target)
        return _FakeRawSocket()

    def fake_wrap_socket(self, sock, server_hostname=None):
        assert server_hostname in {"start.example.com", "cdn.example.com"}
        return _FakeTLSSocket(next(responses))

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
    monkeypatch.setattr(socket, "create_connection", fake_create_connection)
    monkeypatch.setattr(ssl.SSLContext, "wrap_socket", fake_wrap_socket)

    assert download_skill_archive("https://start.example.com/a.zip") == b"payload"
    assert connect_targets == [("93.184.216.34", 443), ("93.184.216.33", 443)]


def test_m044_unpinned_connection_validates_dns_before_connect(monkeypatch) -> None:
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: _addrinfo("127.0.0.1"))
    connect_calls: list[Any] = []
    monkeypatch.setattr(
        socket,
        "create_connection",
        lambda *a, **kw: connect_calls.append(a),
    )
    conn = _PinnedHTTPSConnection("untrusted.example", pinned={})
    with pytest.raises(ValueError, match="not allowed"):
        conn.connect()
    assert connect_calls == []


# ---------------------------------------------------------------------------
# C21: offload file must hold the full output once sink mode begins
# ---------------------------------------------------------------------------


def _read_single_offload(tmp_path: Path) -> bytes:
    files = list((tmp_path / "offload").glob("*.txt"))
    assert len(files) == 1
    return files[0].read_bytes()


def test_c21_offload_keeps_lines_after_sink_created(tmp_path: Path) -> None:
    offloader = ToolOutputOffloader(tmp_path / "offload")
    builder = ToolResultBuilder(
        max_chars=200, max_line_length=40, offloader=offloader, tool_name="Shell"
    )
    chunks = [
        "A" * 60 + "\n",  # truncated long line creates the sink via its tail
        "short\n",  # buffer still has budget, but sink already exists
        "B" * 60 + "\n",
        "C" * 20 + "\nD" * 60 + "\nE" * 15 + "\n",  # multi-line chunk
        "tail-no-newline",  # final unterminated text
    ]
    for chunk in chunks:
        builder.write(chunk)
    result = builder.ok()

    assert _read_single_offload(tmp_path) == "".join(chunks).encode("utf-8")
    assert "Full output saved to:" in result.message


def test_c21_offload_preserves_crlf_and_mixed_boundaries(tmp_path: Path) -> None:
    offloader = ToolOutputOffloader(tmp_path / "offload")
    builder = ToolResultBuilder(
        max_chars=150, max_line_length=45, offloader=offloader, tool_name="Shell"
    )
    text = "x" * 70 + "\r\n" + "y" * 30 + "\n" + "z" * 80 + "\n" + "last" * 20
    builder.write(text)
    builder.write("after" * 10)
    builder.ok()

    assert _read_single_offload(tmp_path) == (text + "after" * 10).encode("utf-8")
