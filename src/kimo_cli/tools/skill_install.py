"""User-approved installation of a skill into OpenKimo's managed layer."""

import asyncio
import http.client
import ipaddress
import json
import socket
import tempfile
import urllib.request
from pathlib import Path
from typing import IO
from urllib.parse import urlparse

from kosong.tooling import BriefDisplayBlock, CallableTool2, ToolError, ToolReturnValue
from pydantic import BaseModel, Field

from kimo_cli.skill.archive import ArchiveLimits, extract_skill_archive
from kimo_cli.skill.manager import SkillManager
from kimo_cli.soul.agent import Runtime


class Params(BaseModel):
    source_url: str = Field(description="HTTPS URL of a ZIP containing one skill.")
    replace: bool = Field(
        default=False,
        description="Replace an existing managed skill with the same name.",
    )


def validate_skill_url(url: str) -> str:
    parsed = urlparse(url)
    if parsed.scheme != "https" or not parsed.hostname:
        raise ValueError("Skill source must be an HTTPS URL")
    if parsed.username or parsed.password:
        raise ValueError("Skill source URL must not contain credentials")
    _reject_internal_host(parsed.hostname)
    return url


_BLOCKED_HOST_SUFFIXES = (".internal", ".local", ".localhost")


def _parse_ip_literal(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        pass
    try:
        # inet_aton also covers integer, hex, octal and short IPv4 forms such
        # as 2130706433, 0x7f000001 and 127.1 that ip_address() rejects.
        return ipaddress.IPv4Address(socket.inet_aton(host))
    except OSError:
        return None


def _is_internal_address(
    address: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> bool:
    """True for any address that is not globally routable.

    ``is_global`` is False for every special-purpose range — private, loopback,
    link-local, reserved, unspecified, and CGNAT/shared space such as
    ``100.64.0.0/10`` (Tailscale and other overlays) — so a hand-picked flag list
    only drifts from the registry. IPv4-mapped IPv6 addresses are judged by
    their IPv4 address.
    """
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        return not address.ipv4_mapped.is_global
    return not address.is_global


def _reject_internal_host(hostname: str) -> None:
    """Refuse hosts that point back into the machine or the local network.

    The installer is agent-driven, and the download is the part that can reach
    hosts the user never sees — the cloud metadata address, a private service
    on the LAN. Those are not skill archives.
    """
    host = hostname.strip("[]").lower()
    if host == "localhost" or host.endswith(_BLOCKED_HOST_SUFFIXES):
        raise ValueError(f"Skill source host is not allowed: {hostname}")
    address = _parse_ip_literal(host)
    if address is not None and _is_internal_address(address):
        raise ValueError(f"Skill source address is not allowed: {hostname}")


def _resolve_allowed_ips(hostname: str) -> list[str]:
    """Resolve a host and return the public IPs verified for connecting."""
    host = hostname.strip("[]").lower()
    literal = _parse_ip_literal(host)
    if literal is not None:
        if _is_internal_address(literal):
            raise ValueError(f"Skill source address is not allowed: {hostname}")
        return [str(literal)]
    try:
        infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise ValueError(f"Could not resolve skill source host: {hostname}") from exc
    if not infos:
        raise ValueError(f"Could not resolve skill source host: {hostname}")
    ips: list[str] = []
    for info in infos:
        address = ipaddress.ip_address(info[4][0])
        if _is_internal_address(address):
            raise ValueError(f"Skill source address is not allowed: {hostname}")
        ips.append(str(address))
    return ips


def _reject_internal_resolved_host(hostname: str) -> None:
    """Resolve a hostname and reject private/internal addresses (SSRF)."""
    _resolve_allowed_ips(hostname)


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """HTTPS connection that only connects to pre-validated IPs.

    ``self.host`` (original domain) is kept for the TLS SNI, certificate check
    and Host header; only the TCP connect target is the verified IP.
    """

    def __init__(
        self,
        host: str,
        *args: object,
        pinned: dict[str, list[str]],
        **kwargs: object,
    ) -> None:
        super().__init__(host, *args, **kwargs)  # type: ignore[arg-type]
        self._pinned = pinned

    def connect(self) -> None:
        key = self.host.lower()
        addresses = self._pinned.get(key)
        if addresses is None:
            addresses = _resolve_allowed_ips(key)
        last_error: OSError | None = None
        for ip in addresses:
            try:
                sock = socket.create_connection((ip, self.port), self.timeout, self.source_address)
            except OSError as exc:
                last_error = exc
                continue
            try:
                self.sock = self._context.wrap_socket(sock, server_hostname=self.host)
            except Exception:
                sock.close()
                raise
            return
        raise last_error if last_error is not None else OSError("No address to connect to")


class _PinnedHTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, pinned: dict[str, list[str]]) -> None:
        super().__init__()
        self._pinned = pinned

    def https_open(self, req: urllib.request.Request):
        return self.do_open(
            _PinnedHTTPSConnection,
            req,
            context=self._context,
            pinned=self._pinned,
        )


class _HTTPSRedirectHandler(urllib.request.HTTPRedirectHandler):
    def __init__(self, pinned: dict[str, list[str]] | None = None) -> None:
        super().__init__()
        self._pinned = pinned if pinned is not None else {}

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: http.client.HTTPMessage,
        newurl: str,
    ) -> urllib.request.Request | None:
        validate_skill_url(newurl)
        hostname = urlparse(newurl).hostname or ""
        self._pinned[hostname.lower()] = _resolve_allowed_ips(hostname)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def download_skill_archive(url: str) -> bytes:
    validate_skill_url(url)
    hostname = (urlparse(url).hostname or "").lower()
    pinned = {hostname: _resolve_allowed_ips(hostname)}
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        _PinnedHTTPSHandler(pinned),
        _HTTPSRedirectHandler(pinned),
    )
    request = urllib.request.Request(url, headers={"User-Agent": "OpenKimo/skill-installer"})
    maximum = ArchiveLimits().max_archive_bytes
    with opener.open(request, timeout=20) as response:
        data = response.read(maximum + 1)
    if len(data) > maximum:
        raise ValueError("Skill archive exceeds size limit")
    return data


def inspect_archive_name(data: bytes) -> str:
    with tempfile.TemporaryDirectory(prefix="openkimo-skill-inspect-") as directory:
        return extract_skill_archive(data, Path(directory)).name


class InstallSkill(CallableTool2[Params]):
    name: str = "InstallSkill"
    description: str = (
        "Install one skill from an HTTPS ZIP URL into OpenKimo's shared managed "
        "skill library. Always requires user approval before changing the library."
    )
    params: type[Params] = Params

    def __init__(self, runtime: Runtime) -> None:
        super().__init__()
        self._runtime = runtime

    async def __call__(self, params: Params) -> ToolReturnValue:
        try:
            validate_skill_url(params.source_url)
        except Exception as exc:
            return ToolError(message=str(exc), brief="Skill validation failed")

        # Approve before any network access. The download is the step that can
        # reach hosts the user never sees — the cloud metadata address, a
        # service on the LAN — so it must not happen on the agent's say-so.
        # A replace is destructive and its target name is only known after the
        # download, so the prompt has to say a replacement was requested.
        description = (
            f"Download and install a skill from {params.source_url} into "
            "OpenKimo's managed skill library"
        )
        if params.replace:
            description += (
                ", REPLACING any existing or builtin skill whose name matches the one "
                "declared by the archive"
            )
        result = await self._runtime.approval.request(
            self.name,
            "skill.install",
            description,
        )
        if not result:
            return result.rejection_error()

        try:
            data = await asyncio.to_thread(download_skill_archive, params.source_url)
        except Exception as exc:
            return ToolError(message=str(exc), brief="Skill download failed")

        try:
            installed = await asyncio.to_thread(
                SkillManager().install_archive,
                data,
                replace=params.replace,
            )
        except FileExistsError as exc:
            skill_name = (
                exc.args[0] if exc.args else await asyncio.to_thread(inspect_archive_name, data)
            )
            return ToolError(
                message=f"Skill '{skill_name}' already exists. Retry with replace=true.",
                brief="Skill already exists",
            )
        except Exception as exc:
            return ToolError(message=str(exc), brief="Skill installation failed")

        return ToolReturnValue(
            is_error=False,
            output=json.dumps({"name": installed.name, "installed": True}),
            message="",
            display=[BriefDisplayBlock(text=f"Installed skill: {installed.name}")],
        )
