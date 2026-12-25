"""OpenKimo Agent Tracing Visualizer application."""

from __future__ import annotations

from pathlib import Path
from typing import Any, cast

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from kimo_cli.utils.server import (
    find_available_port,
    format_url,
    get_network_addresses,
    is_local_host,
    print_banner,
)
from kimo_cli.vis.api import sessions_router, statistics_router, system_router
from kimo_cli.web.api.open_in import router as open_in_router
from kimo_cli.web.auth import DEFAULT_ALLOWED_ORIGIN_REGEX, is_loopback_client

STATIC_DIR = Path(__file__).parent / "static"
GZIP_MINIMUM_SIZE = 1024
GZIP_COMPRESSION_LEVEL = 6
DEFAULT_PORT = 5495
_ENV_RESTRICT_OPEN_IN = "KIMO_VIS_RESTRICT_OPEN_IN"
#: Set by ``run_vis_server`` for a non-loopback bind.  On a shared-network
#: deployment GETs stay open for viewing, but every write/import/delete route
#: is restricted to loopback peers unless the operator explicitly overrides
#: the flag.
_ENV_RESTRICT_REMOTE_WRITES = "KIMO_VIS_RESTRICT_REMOTE_WRITES"


def create_app() -> FastAPI:
    """Create the FastAPI application for the tracing visualizer."""
    import os

    restrict_open_in = os.environ.get(_ENV_RESTRICT_OPEN_IN, "").strip().lower() in {
        "1",
        "true",
    }
    restrict_remote_writes = os.environ.get(_ENV_RESTRICT_REMOTE_WRITES, "").strip().lower() in {
        "1",
        "true",
    }

    application = FastAPI(
        title="OpenKimo Agent Tracing Visualizer",
        docs_url=None,
        separate_input_output_schemas=False,
    )

    application.add_middleware(
        cast(Any, GZipMiddleware),
        minimum_size=GZIP_MINIMUM_SIZE,
        compresslevel=GZIP_COMPRESSION_LEVEL,
    )

    application.add_middleware(
        cast(Any, CORSMiddleware),
        # A wildcard origin plus credentials lets any site the user visits
        # read these responses — with a cookie present Starlette echoes the
        # request's Origin back, and without one it answers ``*``.  Both
        # let an unrelated page read the traces (and drive ``/api/open-in``)
        # of a local server.  The visualizer is served from this same
        # origin, and the dev server proxies ``/api`` to it, so only local
        # origins ever need to be allowed.
        allow_origin_regex=DEFAULT_ALLOWED_ORIGIN_REGEX.pattern,
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    application.state.restrict_open_in = restrict_open_in
    application.state.restrict_remote_writes = restrict_remote_writes

    @application.middleware("http")
    async def reject_cross_site_writes(request: Request, call_next: Any) -> Any:
        # CORS only hides cross-origin responses from scripts; a "simple"
        # cross-site POST (multipart/form-data, e.g. session import) is still
        # delivered and executed.  Reject state-changing cross-site requests
        # before they reach any route.  Non-browser clients send neither
        # header and keep working.
        if request.method not in {"GET", "HEAD", "OPTIONS"}:
            fetch_site = request.headers.get("sec-fetch-site", "").strip().lower()
            origin = request.headers.get("origin")
            if fetch_site == "cross-site" or (
                origin is not None and DEFAULT_ALLOWED_ORIGIN_REGEX.match(origin) is None
            ):
                return JSONResponse(
                    {"detail": "Cross-origin requests are not allowed"},
                    status_code=403,
                )
        return await call_next(request)

    @application.middleware("http")
    async def restrict_remote_writes_to_loopback(request: Request, call_next: Any) -> Any:
        # A non-loopback bind exposes the visualizer to the network.  Reading
        # traces stays possible (that is the point of --network), but import
        # and delete mutate the local installation, so only loopback clients
        # may call them.  A loopback browser on the bind host keeps working.
        if (
            restrict_remote_writes
            and request.method not in {"GET", "HEAD", "OPTIONS"}
            and not is_loopback_client(request)
        ):
            return JSONResponse(
                {
                    "detail": (
                        "Write operations are restricted to loopback clients when the "
                        "visualizer is exposed on a non-loopback address"
                    )
                },
                status_code=403,
            )
        return await call_next(request)

    application.include_router(sessions_router)
    application.include_router(statistics_router)
    application.include_router(system_router)
    if not restrict_open_in:
        application.include_router(open_in_router)

    @application.get("/healthz")
    async def health_probe() -> dict[str, Any]:  # pyright: ignore[reportUnusedFunction]
        return {"status": "ok"}

    if STATIC_DIR.exists():
        application.mount("/", StaticFiles(directory=STATIC_DIR, html=True), name="static")

    return application


def run_vis_server(
    host: str = "127.0.0.1",
    port: int = DEFAULT_PORT,
    reload: bool = False,
    open_browser: bool = True,
) -> None:
    """Run the visualizer web server."""
    import os
    import threading
    import webbrowser

    import uvicorn

    actual_port = find_available_port(host, port)
    if actual_port != port:
        print(f"\nPort {port} is in use, using port {actual_port} instead")

    public_mode = not is_local_host(host)

    # Disable open-in API when exposed to the network (security).  Local mode
    # leaves an explicit user opt-out intact instead of overwriting it with "0".
    # A non-loopback bind also restricts write/import/delete routes to loopback
    # clients at the app level (see create_app); loopback binds leave an
    # explicit operator setting untouched.
    if public_mode:
        os.environ[_ENV_RESTRICT_OPEN_IN] = "1"
        os.environ[_ENV_RESTRICT_REMOTE_WRITES] = "1"

    # Build display hosts (same logic as kimo web)
    display_hosts: list[tuple[str, str]] = []
    if host == "0.0.0.0":
        display_hosts.append(("Local", "localhost"))
        for addr in get_network_addresses():
            display_hosts.append(("Network", addr))
    else:
        label = "Local" if is_local_host(host) else "Network"
        display_hosts.append((label, host))

    # Browser should open localhost
    browser_host = "localhost" if host == "0.0.0.0" else host
    browser_url = format_url(browser_host, actual_port)

    banner_lines = [
        "<center>██╗  ██╗██╗███╗   ███╗██╗    ██╗   ██╗██╗███████╗",
        "<center>██║ ██╔╝██║████╗ ████║██║    ██║   ██║██║██╔════╝",
        "<center>█████╔╝ ██║██╔████╔██║██║    ██║   ██║██║███████╗",
        "<center>██╔═██╗ ██║██║╚██╔╝██║██║    ╚██╗ ██╔╝██║╚════██║",
        "<center>██║  ██╗██║██║ ╚═╝ ██║██║     ╚████╔╝ ██║███████║",
        "<center>╚═╝  ╚═╝╚═╝╚═╝     ╚═╝╚═╝      ╚═══╝  ╚═╝╚══════╝",
        "",
        "<center>AGENT TRACING VISUALIZER (Technical Preview)",
        "",
        "<hr>",
        "",
    ]

    for label, host_addr in display_hosts:
        banner_lines.append(f"<nowrap>  ➜  {label:8} {format_url(host_addr, actual_port)}")

    banner_lines.append("")
    banner_lines.append("<hr>")
    banner_lines.append("")

    if not public_mode:
        banner_lines.extend(
            [
                "<nowrap>  Tips:",
                "<nowrap>    • Use -n / --network to share on LAN",
                "",
            ]
        )
    else:
        banner_lines.extend(
            [
                "<nowrap>  This feature is in Technical Preview and may be unstable.",
                "<nowrap>  Please report issues at https://github.com/goldenxingxing/OpenKimo/issues.",
                "",
            ]
        )

    print_banner(banner_lines)

    if open_browser:

        def open_browser_after_delay() -> None:
            import time

            time.sleep(1.5)
            webbrowser.open(browser_url)

        thread = threading.Thread(target=open_browser_after_delay, daemon=True)
        thread.start()

    uvicorn.run(
        "kimo_cli.vis.app:create_app",
        factory=True,
        host=host,
        port=actual_port,
        reload=reload,
        log_level="info",
        timeout_graceful_shutdown=3,
    )


__all__ = ["create_app", "run_vis_server"]
