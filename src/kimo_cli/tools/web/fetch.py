import asyncio
import inspect
import ipaddress
import os
import socket
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any, cast, override
from urllib.parse import urljoin, urlparse

import aiohttp
import trafilatura
from kosong.tooling import CallableTool2, ToolReturnValue
from pydantic import BaseModel, Field

from kimo_cli.config import Config
from kimo_cli.soul.agent import Runtime
from kimo_cli.tools.utils import ToolResultBuilder, load_desc
from kimo_cli.utils.aiohttp import new_client_session
from kimo_cli.utils.logging import logger

# URLs that are blocked to prevent SSRF attacks
_BLOCKED_HOSTS = {
    "localhost",
    "127.0.0.1",
    "0.0.0.0",
    "[::1]",
}

# Hard cap on the response bytes read into memory and decoded/parsed (5 MiB).
# aiohttp's ``response.content`` yields bytes after Content-Encoding decoding, so
# bounding what we accumulate here also bounds gzip inflation.
MAX_FETCH_BYTES = 5 * 1024 * 1024
_FETCH_CHUNK_SIZE = 64 * 1024
_MAX_REDIRECTS = 5
_ALLOWED_SCHEMES = ("http", "https")


# Always blocked, even when KIMO_FETCH_ALLOW_PRIVATE_IPS is enabled.
_BLOCKED_ALWAYS_NETWORKS: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] = (
    ipaddress.ip_network("0.0.0.0/8"),
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("224.0.0.0/4"),
    ipaddress.ip_network("240.0.0.0/4"),
    ipaddress.ip_network("255.255.255.255/32"),
    ipaddress.ip_network("::/128"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fe80::/10"),
    ipaddress.ip_network("ff00::/8"),
)

# Non-public ranges that are still reachable in controlled environments (for
# example transparent proxies using 198.18.0.0/15 fake-IP DNS). They stay
# blocked by default and require the explicit KIMO_FETCH_ALLOW_PRIVATE_IPS
# switch to pass.
_BLOCKED_PRIVATE_NETWORKS: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] = (
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("100.64.0.0/10"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.0.0.0/24"),
    ipaddress.ip_network("192.0.2.0/24"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("198.18.0.0/15"),
    ipaddress.ip_network("198.51.100.0/24"),
    ipaddress.ip_network("203.0.113.0/24"),
    ipaddress.ip_network("100::/64"),
    ipaddress.ip_network("2001:db8::/32"),
    ipaddress.ip_network("fc00::/7"),
)


def _env_flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes", "on"}


def _allow_private_ips_from_env() -> bool:
    return _env_flag("KIMO_FETCH_ALLOW_PRIVATE_IPS")


def _is_blocked_ip(
    ip: ipaddress.IPv4Address | ipaddress.IPv6Address,
    *,
    allow_private: bool | None = None,
) -> bool:
    """Return True if the IP is unsafe for server-side fetching.

    Use an explicit IANA-style range table instead of bare ``ip.is_private``:
    Python classifies 198.18.0.0/15 (transparent-proxy fake-IP DNS) as private,
    and its special-purpose classification has changed across versions.
    """
    mapped = getattr(ip, "ipv4_mapped", None)
    if mapped is not None:
        ip = mapped
    if any(ip in network for network in _BLOCKED_ALWAYS_NETWORKS):
        return True
    if allow_private is None:
        allow_private = _allow_private_ips_from_env()
    if allow_private:
        return False
    return any(ip in network for network in _BLOCKED_PRIVATE_NETWORKS)


def _parse_http_target(url: str) -> tuple[str, str, int] | None:
    """Validate scheme/port of an http(s) URL and return ``(scheme, host, port)``."""
    parsed = urlparse(url)
    scheme = parsed.scheme.lower()
    if scheme not in _ALLOWED_SCHEMES:
        return None
    host = parsed.hostname or ""
    if not host:
        return None
    try:
        port = parsed.port
    except ValueError:
        # Out-of-range or non-numeric port.
        return None
    if port is None:
        port = 443 if scheme == "https" else 80
    elif not 1 <= port <= 65535:
        return None
    return scheme, host, port


def _is_safe_url(url: str) -> bool:
    """Check if a URL is safe to fetch (not SSRF-prone).

    Kept as a standalone predicate (rather than delegating to
    ``_resolve_safe_addresses``) because the Playwright path has no connector to
    pin addresses onto; the two call sites stay independently patchable.
    """
    try:
        target = _parse_http_target(url)
        if target is None:
            return False
        _, host, port = target
        # Block localhost and private IPs
        if host.lower() in _BLOCKED_HOSTS:
            return False
        try:
            ip = ipaddress.ip_address(host)
            if _is_blocked_ip(ip, allow_private=_allow_private_ips_from_env()):
                return False
        except ValueError:
            # Not an IP, check DNS resolution
            try:
                addr = socket.getaddrinfo(host, port)
                if not addr:
                    return False
                for _, _, _, _, sockaddr in addr:
                    if _is_blocked_ip(
                        ipaddress.ip_address(sockaddr[0]),
                        allow_private=_allow_private_ips_from_env(),
                    ):
                        return False
            except socket.gaierror:
                # Fail closed: an unresolvable host must not be judged safe.
                return False
        return True
    except Exception:
        return False


def _resolve_safe_addresses(
    url: str,
    *,
    allow_private_ips: bool | None = None,
) -> tuple[str, list[str]] | None:
    """Validate a URL and return the exact addresses that may be connected to.

    Returning the addresses (instead of just a yes/no verdict) is what closes the
    DNS-rebinding window: the caller pins the connector to this list, so the name
    is never resolved a second time between the check and the connect.

    Returns:
        ``(hostname, addresses)`` if the URL is safe to fetch, ``None`` otherwise.
    """
    try:
        target = _parse_http_target(url)
        if target is None:
            return None
        _, host, port = target
        if host.lower() in _BLOCKED_HOSTS:
            return None
        try:
            ip = ipaddress.ip_address(host)
            if _is_blocked_ip(ip, allow_private=allow_private_ips):
                return None
            # An IP literal is connected to directly; aiohttp never resolves it.
            return host, [str(ip)]
        except ValueError:
            try:
                addr = socket.getaddrinfo(host, port)
            except socket.gaierror:
                # No addresses to pin: the caller reports a clear resolution error
                # instead of letting the pinned resolver raise an internal OSError.
                return host, []
            addresses: list[str] = []
            for _, _, _, _, sockaddr in addr:
                resolved = ipaddress.ip_address(sockaddr[0])
                if _is_blocked_ip(resolved, allow_private=allow_private_ips):
                    return None
                addresses.append(str(resolved))
            return host, addresses
    except Exception:
        return None


_PROXY_ENV_KEYS = ("http_proxy", "https_proxy", "all_proxy")


def _proxy_hostnames_from_env() -> set[str]:
    """Hostnames of the proxies configured through the environment.

    ``trust_env=True`` makes aiohttp send the request through the proxy named by
    ``http_proxy`` / ``https_proxy`` / ``all_proxy`` (both variable-name cases
    are read). The connector then resolves the *proxy's* hostname, which is not
    the URL's host, so the pinned resolver has to let it through to ordinary DNS
    resolution or every proxied request fails.
    """
    hosts: set[str] = set()
    for key in _PROXY_ENV_KEYS:
        for name in (key, key.upper()):
            raw = os.environ.get(name, "").strip()
            if not raw:
                continue
            try:
                parsed = urlparse(raw if "://" in raw else f"http://{raw}")
                host = parsed.hostname
            except ValueError:
                continue
            if host:
                hosts.add(host.lower())
    return hosts


class _PinnedResolver(aiohttp.abc.AbstractResolver):
    """Resolver that only ever returns addresses validated before the request.

    Without it, ``_is_safe_url`` and the TLS connection each perform their own
    ``getaddrinfo``: an attacker-controlled name with a short TTL can answer
    "public IP" to the check and "127.0.0.1" to the connect.

    The one exception is the proxy hostname from the environment (see
    ``_proxy_hostnames_from_env``): it is resolved normally, because it is not
    the name the SSRF check validated. Only an exact match against that
    hostname is let through.
    """

    def __init__(self, host: str, addresses: list[str]) -> None:
        self._host = host.lower()
        self._addresses = addresses

    @override
    async def resolve(
        self, host: str, port: int = 0, family: int = socket.AF_INET
    ) -> list[aiohttp.abc.ResolveResult]:
        name = host.lower()
        if name == self._host:
            if not self._addresses:
                raise OSError(f"Refusing to resolve unexpected host: {host}")
            return self._pinned(host, port, family)
        if name in _proxy_hostnames_from_env():
            return await self._resolve_proxy(host, port, family)
        raise OSError(f"Refusing to resolve unexpected host: {host}")

    def _pinned(self, host: str, port: int, family: int) -> list[aiohttp.abc.ResolveResult]:
        results: list[aiohttp.abc.ResolveResult] = []
        for address in self._addresses:
            ip = ipaddress.ip_address(address)
            if family == socket.AF_INET and ip.version != 4:
                continue
            if family == socket.AF_INET6 and ip.version != 6:
                continue
            results.append(
                {
                    "hostname": host,
                    "host": address,
                    "port": port,
                    "family": socket.AF_INET if ip.version == 4 else socket.AF_INET6,
                    "proto": 0,
                    "flags": 0,
                }
            )
        if not results:
            raise OSError(f"No address of the requested family for {host}: {self._addresses}")
        return results

    @staticmethod
    async def _resolve_proxy(host: str, port: int, family: int) -> list[aiohttp.abc.ResolveResult]:
        """Resolve a proxy hostname with the system resolver.

        No public-IP filtering on purpose: a corporate proxy is routinely an
        RFC1918 or loopback address. The SSRF check belongs to the URL being
        fetched, not to the proxy that carries the request.
        """
        loop = asyncio.get_running_loop()
        infos = await loop.getaddrinfo(host, port, family=family, type=socket.SOCK_STREAM)
        results: list[aiohttp.abc.ResolveResult] = []
        seen: set[tuple[int, str]] = set()
        for fam, _type, _proto, _canonname, sockaddr in infos:
            address = str(sockaddr[0])
            if (fam, address) in seen:
                continue
            seen.add((fam, address))
            results.append(
                {
                    "hostname": host,
                    "host": address,
                    "port": port,
                    "family": fam,
                    "proto": 0,
                    "flags": 0,
                }
            )
        if not results:
            raise OSError(f"No address of the requested family for proxy {host}")
        return results

    @override
    async def close(self) -> None:
        return None


class Params(BaseModel):
    url: str = Field(description="The URL to fetch content from.")


# Modern browser headers to reduce bot detection
_BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept": (
        "text/html,application/xhtml+xml,application/xml;q=0.9,"
        "image/avif,image/webp,image/apng,*/*;q=0.8"
    ),
    "Accept-Language": "en-US,en;q=0.9",
    "Accept-Encoding": "gzip, deflate",
    "DNT": "1",
    "Connection": "keep-alive",
    "Upgrade-Insecure-Requests": "1",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
    "Cache-Control": "max-age=0",
}


async def _read_response_text_bounded(response: Any) -> str:
    """Stream at most ``MAX_FETCH_BYTES`` of (decoded) response body into memory."""
    content = getattr(response, "content", None)
    iter_chunked = cast(
        "Callable[[int], AsyncIterator[bytes]] | None",
        getattr(content, "iter_chunked", None),
    )
    if callable(iter_chunked):
        buf = bytearray()
        async for chunk in iter_chunked(_FETCH_CHUNK_SIZE):
            if not chunk:
                continue
            remaining = MAX_FETCH_BYTES - len(buf)
            if len(chunk) >= remaining:
                buf.extend(chunk[:remaining])
                break
            buf.extend(chunk)
        charset = getattr(response, "charset", None) or "utf-8"
        try:
            return bytes(buf).decode(charset, errors="replace")
        except (LookupError, ValueError):
            return bytes(buf).decode("utf-8", errors="replace")
    # Fallback for minimal mocks without a stream interface.
    return (await response.text())[:MAX_FETCH_BYTES]


def _host_resolver_rules(host: str, addresses: list[str]) -> str:
    """Chromium ``--host-resolver-rules`` value pinning ``host`` to ``addresses``.

    Chromium resolves names itself; passing the validated addresses makes the
    browser connect to exactly the addresses that were checked, instead of
    resolving the name again (DNS rebinding).
    """
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        # An IP literal is already connected to directly.
        return ""
    return ", ".join(f"MAP {host} {address}" for address in addresses)


async def _playwright_route_handler(route: Any) -> None:
    """Abort unsafe requests before they leave Chromium; continue safe ones."""
    request = getattr(route, "request", None)
    url = getattr(request, "url", "") or ""
    scheme = urlparse(url).scheme.lower()
    if scheme not in ("http", "https") or not await asyncio.to_thread(_is_safe_url, url):
        await route.abort()
        return
    await route.continue_()


class FetchURL(CallableTool2[Params]):
    name: str = "FetchURL"
    description: str = load_desc(Path(__file__).parent / "fetch.md", {})
    params: type[Params] = Params

    def __init__(self, config: Config, runtime: Runtime):
        super().__init__()

    @override
    async def __call__(self, params: Params) -> ToolReturnValue:
        return await self.fetch_with_http_get(params)

    @staticmethod
    async def fetch_with_http_get(params: Params) -> ToolReturnValue:
        builder = ToolResultBuilder(max_line_length=None)
        # SSRF protection: block localhost, private IPs, and link-local addresses.
        # The resolved addresses are pinned onto the connector below so the name is
        # not resolved again at connect time (DNS rebinding).
        allow_private_ips = _allow_private_ips_from_env()
        resp_text: str | None = None
        current_url = params.url
        try:
            # Fetching arbitrary web pages can take a while on large/slow sites.
            fetch_timeout = aiohttp.ClientTimeout(total=180, sock_read=60, sock_connect=15)
            for hop in range(_MAX_REDIRECTS + 1):
                # Re-validate and re-pin every hop: a redirect target is just as
                # untrusted as the URL the model passed in.
                resolved = await asyncio.to_thread(
                    _resolve_safe_addresses,
                    current_url,
                    allow_private_ips=allow_private_ips,
                )
                if resolved is None:
                    return builder.error(
                        "URL blocked for security reasons (localhost/private IP)",
                        brief="Blocked URL",
                    )
                host, addresses = resolved
                if not addresses:
                    return builder.error(
                        f"Failed to resolve host '{host}'. "
                        "The domain may be misspelled or unreachable.",
                        brief="Host resolution failed",
                    )
                async with (
                    new_client_session(
                        timeout=fetch_timeout,
                        resolver=_PinnedResolver(host, addresses),
                        trust_env=True,
                    ) as session,
                    session.get(
                        current_url,
                        headers=_BROWSER_HEADERS.copy(),
                        allow_redirects=False,
                    ) as response,
                ):
                    if 300 <= response.status < 400:
                        location = response.headers.get(aiohttp.hdrs.LOCATION, "").strip()
                        if not location:
                            return builder.error(
                                f"Failed to fetch URL. Status: {response.status} redirect "
                                "without a Location header.",
                                brief=f"HTTP {response.status} redirect",
                            )
                        if hop >= _MAX_REDIRECTS:
                            return builder.error(
                                f"Failed to fetch URL: too many redirects (last status "
                                f"{response.status}, last target: {current_url}).",
                                brief="Too many redirects",
                            )
                        next_url = urljoin(current_url, location)
                        logger.info(
                            "FetchURL following redirect: status={status}, from={src}, to={dst}",
                            status=response.status,
                            src=current_url,
                            dst=next_url,
                        )
                        current_url = next_url
                        continue

                    if response.status >= 400:
                        logger.warning(
                            "FetchURL HTTP error: status={status}, url={url}",
                            status=response.status,
                            url=current_url,
                        )
                        # Fallback to Playwright for 403 (bot detection)
                        if response.status == 403:
                            logger.info(
                                "FetchURL falling back to Playwright for {url}", url=current_url
                            )
                            return await FetchURL._fetch_with_playwright(Params(url=current_url))
                        return builder.error(
                            (
                                f"Failed to fetch URL. Status: {response.status}. "
                                "This may indicate the page is not accessible or the "
                                "server is down."
                            ),
                            brief=f"HTTP {response.status} error",
                        )

                    resp_text = await _read_response_text_bounded(response)

                    content_type = response.headers.get(aiohttp.hdrs.CONTENT_TYPE, "").lower()
                    if content_type.startswith(("text/plain", "text/markdown")):
                        builder.write(resp_text)
                        return builder.ok("The returned content is the full content of the page.")
                    break
        except TimeoutError:
            logger.warning("FetchURL timed out: url={url}", url=params.url)
            return builder.error(
                "Failed to fetch URL: request timed out. The server may be slow or unreachable.",
                brief="Request timed out",
            )
        except aiohttp.ClientError as e:
            logger.warning("FetchURL network error: {error}, url={url}", error=e, url=params.url)
            return builder.error(
                (
                    f"Failed to fetch URL due to network error: {e}. "
                    "This may indicate the URL is invalid or the server is unreachable."
                ),
                brief="Network error",
            )

        if not resp_text:
            return builder.ok(
                "The response body is empty.",
                brief="Empty response body",
            )

        extracted_text = await asyncio.to_thread(
            trafilatura.extract,
            resp_text,
            include_comments=True,
            include_tables=True,
            include_formatting=False,
            output_format="txt",
            with_metadata=True,
        )

        if not extracted_text:
            return builder.error(
                (
                    "Failed to extract meaningful content from the page. "
                    "This may indicate the page content is not suitable for text extraction, "
                    "or the page requires JavaScript to render its content."
                ),
                brief="No content extracted",
            )

        builder.write(extracted_text)
        return builder.ok("The returned content is the main text content extracted from the page.")

    @staticmethod
    async def _fetch_with_playwright(params: Params) -> ToolReturnValue:
        """Fallback fetch using Playwright + Chromium for bot-protected sites."""
        builder = ToolResultBuilder(max_line_length=None)
        if not await asyncio.to_thread(_is_safe_url, params.url):
            return builder.error(
                "URL blocked for security reasons (localhost/private IP)",
                brief="Blocked URL",
            )
        resolved = await asyncio.to_thread(_resolve_safe_addresses, params.url)
        if resolved is None:
            return builder.error(
                "URL blocked for security reasons (localhost/private IP)",
                brief="Blocked URL",
            )
        host, addresses = resolved
        if not addresses:
            return builder.error(
                f"Failed to resolve host '{host}'. The domain may be misspelled or unreachable.",
                brief="Host resolution failed",
            )
        try:
            from playwright.async_api import async_playwright
        except ImportError:
            return builder.error(
                "Playwright is not available. Cannot fetch bot-protected pages.",
                brief="Playwright not installed",
            )

        try:
            async with async_playwright() as p:
                # try/finally around everything after launch: goto() has a 30s
                # timeout and content() can fail too, and the broad except
                # below caught those without ever closing the browser. Each
                # failed fetch left a Chromium subprocess behind until the
                # process exited.
                launch_args = [
                    "--no-sandbox",
                    "--disable-setuid-sandbox",
                    "--disable-dev-shm-usage",
                    "--disable-blink-features=AutomationControlled",
                ]
                resolver_rules = _host_resolver_rules(host, addresses)
                if resolver_rules:
                    launch_args.append(f"--host-resolver-rules={resolver_rules}")
                browser = await p.chromium.launch(
                    headless=True,
                    args=launch_args,
                )
                try:
                    context = await browser.new_context(
                        user_agent=_BROWSER_HEADERS["User-Agent"],
                        viewport={"width": 1920, "height": 1080},
                    )
                    page = await context.new_page()
                    # Validate every request before it leaves the browser (covers
                    # redirects and subresources, not just the post-goto URL).
                    route_fn = getattr(page, "route", None)
                    if callable(route_fn):
                        maybe_awaitable = route_fn("**/*", _playwright_route_handler)
                        if inspect.isawaitable(maybe_awaitable):
                            await maybe_awaitable
                    await page.goto(
                        params.url,
                        wait_until="domcontentloaded",
                        timeout=30000,
                    )
                    # goto() follows redirects, and Chromium resolves the
                    # target itself. A public URL can bounce to a private or
                    # metadata address, so check where we actually landed.
                    if not await asyncio.to_thread(_is_safe_url, page.url):
                        return builder.error(
                            "URL redirected to a blocked target (localhost/private IP)",
                            brief="Blocked URL",
                        )
                    # Wait a moment for any lazy-loaded content
                    await page.wait_for_timeout(2000)
                    content = (await page.content())[:MAX_FETCH_BYTES]
                finally:
                    await browser.close()
        except Exception as e:
            logger.warning(
                "FetchURL Playwright fallback failed: {error}, url={url}",
                error=e,
                url=params.url,
            )
            message = str(e)
            if "Executable doesn't exist" in message:
                # The browser binary playwright wants is not where it is
                # looking. The env var names the install the launcher set up
                # (or <unset> when the bundled browsers directory went
                # missing) — without it, self-diagnosing this on a user's
                # machine is guesswork.
                browsers_path = os.environ.get("PLAYWRIGHT_BROWSERS_PATH", "<unset>")
                return builder.error(
                    (
                        "Browser fallback unavailable: the Playwright browser binary is missing. "
                        f"PLAYWRIGHT_BROWSERS_PATH={browsers_path}; "
                        f"playwright looked for: {message}. "
                        "Causes, in order of likelihood: the install is missing "
                        "runtime/playwright-browsers (repair/reinstall the app), the app was "
                        "running before that directory existed (restart the app), or the bundled "
                        "chromium does not match the installed playwright version (version "
                        "mismatch after a pip install in the user overlay)."
                    ),
                    brief="Playwright browser binary missing",
                )
            return builder.error(
                f"Failed to fetch URL via browser fallback: {e}",
                brief="Browser fetch failed",
            )

        if not content:
            return builder.ok(
                "The page content is empty.",
                brief="Empty page content",
            )

        extracted_text = await asyncio.to_thread(
            trafilatura.extract,
            content,
            include_comments=True,
            include_tables=True,
            include_formatting=False,
            output_format="txt",
            with_metadata=True,
        )

        if not extracted_text:
            return builder.error(
                (
                    "Failed to extract meaningful content from the page. "
                    "The page may require interaction or specific browser features."
                ),
                brief="No content extracted via browser",
            )

        builder.write(extracted_text)
        return builder.ok("The returned content was fetched via browser automation.")
