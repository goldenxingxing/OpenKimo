"""Phase 2 batch 2b — C1060 (ToolResultBuilder logical-line truncation) and
C1064 (``_PinnedResolver`` must let the proxy hostname from the environment
resolve, without putting the proxy's IP through the public-IP filter)."""

from __future__ import annotations

import asyncio
import socket

import pytest

from kimo_cli.soul.offload import ToolOutputOffloader
from kimo_cli.tools.utils import ToolResultBuilder
from kimo_cli.tools.web import fetch as fetch_module
from kimo_cli.tools.web.fetch import FetchURL, Params

MARKER = "[...truncated]"


# ---------------------------------------------------------------------------
# C1060 — one logical line arriving over several write() calls
# ---------------------------------------------------------------------------


def test_line_split_across_two_writes_truncates_once_with_one_marker():
    builder = ToolResultBuilder(max_chars=500, max_line_length=20)

    first = builder.write("a" * 15)
    second = builder.write("b" * 15)

    # The first prefix was already emitted; it is not rewritten.
    assert first == 15
    assert second == len(MARKER)
    result = builder.ok()
    assert result.output == "a" * 15 + MARKER
    assert result.output.count(MARKER) == 1
    assert "b" not in result.output
    assert "Output is truncated" in result.message


def test_two_long_writes_on_one_line_emit_a_single_marker_and_drop_the_rest():
    builder = ToolResultBuilder(max_chars=500, max_line_length=20)

    first = builder.write("a" * 30)
    second = builder.write("b" * 30)
    third = builder.write("c" * 5 + "\n")

    assert first == 20  # 6 content chars + marker
    assert second == 0
    assert third == 1  # only the line break survives
    result = builder.ok()
    assert result.output == "aaaaaa" + MARKER + "\n"
    assert result.output.count(MARKER) == 1
    assert builder.n_lines == 1


def test_line_completed_by_a_later_write_is_cut_at_the_whole_line_position():
    builder = ToolResultBuilder(max_chars=500, max_line_length=20)

    first = builder.write("abcde")
    second = builder.write("fghijklmnopqrstuvwxyz\n")

    # Whole line is 27 chars: content budget 20 - marker - "\n" = 5, which the
    # first write already filled exactly.
    assert first == 5
    assert second == len(MARKER) + 1
    result = builder.ok()
    assert result.output == "abcde" + MARKER + "\n"
    assert len(result.output) == 20


def test_separate_short_lines_stay_untouched_across_writes():
    builder = ToolResultBuilder(max_chars=500, max_line_length=20)

    assert builder.write("a" * 15 + "\n") == 16
    assert builder.write("b" * 15 + "\n") == 16

    result = builder.ok()
    assert result.output == "a" * 15 + "\n" + "b" * 15 + "\n"
    assert MARKER not in result.output
    assert "truncated" not in result.message
    assert builder.n_lines == 2


def test_write_counts_immediately_and_truncates_when_the_line_is_completed():
    """write() reports what it emitted; the cut is only known once the line is."""
    builder = ToolResultBuilder(max_chars=500, max_line_length=20)

    assert builder.write("a" * 15) == 15
    assert builder.n_chars == 15
    assert MARKER not in builder.ok().output

    builder2 = ToolResultBuilder(max_chars=500, max_line_length=20)
    builder2.write("a" * 15)
    builder2.write("b" * 15)
    assert builder2.n_chars == 15 + len(MARKER)


def test_offload_keeps_the_original_text_of_a_split_line(tmp_path):
    offloader = ToolOutputOffloader(tmp_path / "offload")
    builder = ToolResultBuilder(
        max_chars=100, max_line_length=20, offloader=offloader, tool_name="Shell"
    )
    chunks = ["h" * 12, "t" * 200 + "\n"]

    for chunk in chunks:
        builder.write(chunk)
    result = builder.ok()

    files = list((tmp_path / "offload").glob("*.txt"))
    assert len(files) == 1
    # The visible buffer carries a marker; the file is the text as written.
    assert files[0].read_bytes() == "".join(chunks).encode("utf-8")
    assert MARKER not in files[0].read_text(encoding="utf-8")
    assert "Full output saved to:" in result.message


def test_offload_keeps_a_long_line_that_was_truncated_within_the_buffer(tmp_path):
    offloader = ToolOutputOffloader(tmp_path / "offload")
    builder = ToolResultBuilder(
        max_chars=500, max_line_length=20, offloader=offloader, tool_name="Shell"
    )
    original = "a" * 30 + "\n"

    builder.write(original)
    builder.ok()

    files = list((tmp_path / "offload").glob("*.txt"))
    assert len(files) == 1
    assert files[0].read_bytes() == original.encode("utf-8")


# ---------------------------------------------------------------------------
# C1064 — proxy hostname from the environment
# ---------------------------------------------------------------------------


def _fake_getaddrinfo(monkeypatch: pytest.MonkeyPatch, address: str) -> list[tuple[str, int]]:
    calls: list[tuple[str, int]] = []

    def fake(host, port, family=0, type=0, proto=0, flags=0):  # noqa: A002
        calls.append((host, int(port or 0)))
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, int(port or 0)))]

    monkeypatch.setattr(socket, "getaddrinfo", fake)
    return calls


async def test_pinned_resolver_lets_the_proxy_hostname_resolve(monkeypatch):
    # A corporate proxy on a private address, exactly the case that must not be
    # run through the public-IP filter.
    monkeypatch.setenv("http_proxy", "http://proxy.corp.example:3128")
    monkeypatch.setenv("HTTPS_PROXY", "http://user:pass@Secure-Proxy.Internal:8443")
    calls = _fake_getaddrinfo(monkeypatch, "10.20.30.40")

    resolver = fetch_module._PinnedResolver("example.com", ["93.184.216.34"])

    results = await resolver.resolve("proxy.corp.example", 3128, socket.AF_UNSPEC)
    assert [entry["host"] for entry in results] == ["10.20.30.40"]
    assert results[0]["port"] == 3128
    assert results[0]["hostname"] == "proxy.corp.example"

    results_v6_family = await resolver.resolve("secure-proxy.internal", 8443, socket.AF_INET)
    assert [entry["host"] for entry in results_v6_family] == ["10.20.30.40"]
    assert calls == [("proxy.corp.example", 3128), ("secure-proxy.internal", 8443)]
    await resolver.close()


async def test_pinned_resolver_still_pins_the_target_and_refuses_other_hosts(monkeypatch):
    monkeypatch.setenv("https_proxy", "http://proxy.corp.example:3128")
    calls = _fake_getaddrinfo(monkeypatch, "10.20.30.40")

    resolver = fetch_module._PinnedResolver("example.com", ["93.184.216.34"])

    # The URL's own host is still answered from the validated, pinned list.
    results = await resolver.resolve("example.com", 443, socket.AF_INET)
    assert [entry["host"] for entry in results] == ["93.184.216.34"]
    assert calls == []

    # Only an exact match against a proxy hostname is allowed through.
    for host in ("evil.test", "proxy.corp.example.evil.test", "corp.example"):
        with pytest.raises(OSError, match="unexpected host"):
            await resolver.resolve(host, 443, socket.AF_INET)
    assert calls == []


async def test_pinned_resolver_ignores_proxy_env_when_none_is_set(monkeypatch):
    for name in (
        "http_proxy",
        "https_proxy",
        "all_proxy",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
    ):
        monkeypatch.delenv(name, raising=False)
    calls = _fake_getaddrinfo(monkeypatch, "10.20.30.40")

    resolver = fetch_module._PinnedResolver("example.com", ["93.184.216.34"])

    with pytest.raises(OSError, match="unexpected host"):
        await resolver.resolve("proxy.corp.example", 3128, socket.AF_INET)
    assert calls == []


async def _start_http_proxy() -> tuple[asyncio.AbstractServer, int, list[bytes]]:
    """A raw TCP server that answers like an HTTP proxy and records requests."""
    received: list[bytes] = []

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            data = await reader.readuntil(b"\r\n\r\n")
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError):
            data = b""
        received.append(data)
        body = b"proxied ok"
        writer.write(
            b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: "
            + str(len(body)).encode()
            + b"\r\nConnection: close\r\n\r\n"
            + body
        )
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    return server, port, received


async def test_fetch_goes_through_the_env_proxy_with_a_pinned_resolver(monkeypatch):
    for name in (
        "https_proxy",
        "all_proxy",
        "no_proxy",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "NO_PROXY",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(
        fetch_module,
        "_resolve_safe_addresses",
        lambda _url, **kwargs: ("example.com", ["93.184.216.34"]),
    )
    server, port, received = await _start_http_proxy()
    monkeypatch.setenv("http_proxy", f"http://proxy.test:{port}")

    real_getaddrinfo = socket.getaddrinfo
    resolved_hosts: list[str] = []

    def fake_getaddrinfo(host, port_, *args, **kwargs):  # noqa: A002
        resolved_hosts.append(host)
        if host == "proxy.test":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", int(port_)))]
        return real_getaddrinfo(host, port_, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
    try:
        result = await FetchURL.fetch_with_http_get(Params(url="http://example.com/"))
    finally:
        server.close()
        await server.wait_closed()

    assert not result.is_error, result.message
    assert "proxied ok" in result.output
    assert received, "the proxy must have received the request"
    assert received[0].startswith(b"GET http://example.com/ HTTP/1.1")
    # The proxy hostname was resolved normally; the target never was.
    assert "proxy.test" in resolved_hosts
    assert "example.com" not in resolved_hosts


async def test_fetch_without_proxy_env_keeps_the_target_pinned(monkeypatch):
    for name in (
        "http_proxy",
        "https_proxy",
        "all_proxy",
        "no_proxy",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "NO_PROXY",
    ):
        monkeypatch.delenv(name, raising=False)
    calls = _fake_getaddrinfo(monkeypatch, "10.20.30.40")

    resolver = fetch_module._PinnedResolver("example.com", ["93.184.216.34"])
    results = await resolver.resolve("example.com", 80, socket.AF_UNSPEC)

    assert [entry["host"] for entry in results] == ["93.184.216.34"]
    assert calls == []
