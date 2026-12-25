from typing import Annotated, Any, Literal

import typer

from kimo_cli.mcp_store import (
    MCPConfigFileError,
    get_global_mcp_config_file,
    load_mcp_document,
    save_mcp_document,
)

cli = typer.Typer(help="Manage MCP server configurations.")


def _load_mcp_config() -> dict[str, Any]:
    """Load MCP config from global mcp config file."""
    try:
        return load_mcp_document()
    except MCPConfigFileError as e:
        raise typer.BadParameter(str(e)) from e


def _save_mcp_config(config: dict[str, Any]) -> None:
    """Save MCP config to default file."""
    try:
        save_mcp_document(config)
    except (OSError, MCPConfigFileError) as e:
        typer.echo(f"Failed to save MCP config: {e}", err=True)
        raise typer.Exit(code=1) from None


def _get_mcp_server(name: str, *, require_remote: bool = False) -> dict[str, Any]:
    """Get MCP server config by name."""
    config = _load_mcp_config()
    servers = config.get("mcpServers", {})
    if name not in servers:
        typer.echo(f"MCP server '{name}' not found.", err=True)
        raise typer.Exit(code=1)
    server = servers[name]
    if require_remote and "url" not in server:
        typer.echo(f"MCP server '{name}' is not a remote server.", err=True)
        raise typer.Exit(code=1)
    return server


def _parse_key_value_pairs(
    items: list[str], option_name: str, *, separator: str = "=", strip_whitespace: bool = False
) -> dict[str, str]:
    """Parse key/value pairs from CLI options."""
    parsed: dict[str, str] = {}
    for item in items:
        if separator not in item:
            typer.echo(
                f"Invalid {option_name} format: {item} (expected KEY{separator}VALUE).",
                err=True,
            )
            raise typer.Exit(code=1)
        key, value = item.split(separator, 1)
        if strip_whitespace:
            key, value = key.strip(), value.strip()
        if not key:
            typer.echo(f"Invalid {option_name} format: {item} (empty key).", err=True)
            raise typer.Exit(code=1)
        if key in parsed:
            typer.echo(f"Duplicate {option_name} key: {key}.", err=True)
            raise typer.Exit(code=1)
        parsed[key] = value
    return parsed


Transport = Literal["stdio", "http"]


@cli.command(
    "add",
    epilog="""
    Examples:\n
      \n
      # Add streamable HTTP server:\n
      kimo mcp add --transport http context7 https://mcp.context7.com/mcp --header \"CONTEXT7_API_KEY: ctx7sk-your-key\"\n
      \n
      # Add streamable HTTP server with OAuth authorization:\n
      kimo mcp add --transport http --auth oauth linear https://mcp.linear.app/mcp\n
      \n
      # Add stdio server:\n
      kimo mcp add --transport stdio chrome-devtools -- npx chrome-devtools-mcp@latest
    """.strip(),  # noqa: E501
)
def mcp_add(
    name: Annotated[
        str,
        typer.Argument(help="Name of the MCP server to add."),
    ],
    server_args: Annotated[
        list[str] | None,
        typer.Argument(
            metavar="TARGET_OR_COMMAND...",
            help="For http: server URL. For stdio: command to run (prefix with `--`).",
        ),
    ] = None,
    transport: Annotated[
        Transport,
        typer.Option(
            "--transport",
            "-t",
            help="Transport type for the MCP server. Default: stdio.",
        ),
    ] = "stdio",
    env: Annotated[
        list[str] | None,
        typer.Option(
            "--env",
            "-e",
            help="Environment variables in KEY=VALUE format. Can be specified multiple times.",
        ),
    ] = None,
    header: Annotated[
        list[str] | None,
        typer.Option(
            "--header",
            "-H",
            help="HTTP headers in KEY:VALUE format. Can be specified multiple times.",
        ),
    ] = None,
    auth: Annotated[
        str | None,
        typer.Option(
            "--auth",
            "-a",
            help="Authorization type (e.g., 'oauth').",
        ),
    ] = None,
):
    """Add an MCP server."""
    config = _load_mcp_config()
    server_args = server_args or []

    if transport not in {"stdio", "http"}:
        typer.echo(f"Unsupported transport: {transport}.", err=True)
        raise typer.Exit(code=1)

    if transport == "stdio":
        if not server_args:
            typer.echo(
                "For stdio transport, provide the command to start the MCP server after `--`.",
                err=True,
            )
            raise typer.Exit(code=1)
        if not server_args[0].strip():
            typer.echo("The MCP server command must not be empty.", err=True)
            raise typer.Exit(code=1)
        if header:
            typer.echo("--header is only valid for http transport.", err=True)
            raise typer.Exit(code=1)
        if auth:
            typer.echo("--auth is only valid for http transport.", err=True)
            raise typer.Exit(code=1)
        command, *command_args = server_args
        server_config: dict[str, Any] = {"command": command, "args": command_args}
        if env:
            server_config["env"] = _parse_key_value_pairs(env, "env")
    else:
        if env:
            typer.echo("--env is only supported for stdio transport.", err=True)
            raise typer.Exit(code=1)
        if not server_args:
            typer.echo("URL is required for http transport.", err=True)
            raise typer.Exit(code=1)
        if len(server_args) > 1:
            typer.echo(
                "Multiple targets provided. Supply a single URL for http transport.",
                err=True,
            )
            raise typer.Exit(code=1)
        url = server_args[0].strip()
        if not url or not url.lower().startswith(("http://", "https://")):
            typer.echo(
                "A valid http(s) URL is required for http transport.",
                err=True,
            )
            raise typer.Exit(code=1)
        server_config = {"url": url, "transport": "http"}
        if header:
            server_config["headers"] = _parse_key_value_pairs(
                header, "header", separator=":", strip_whitespace=True
            )
        if auth:
            server_config["auth"] = auth

    if "mcpServers" not in config:
        config["mcpServers"] = {}
    if name in config["mcpServers"]:
        typer.echo(f"Warning: overwriting existing MCP server '{name}'.", err=True)
    config["mcpServers"][name] = server_config
    _save_mcp_config(config)
    typer.echo(f"Added MCP server '{name}' to {get_global_mcp_config_file()}.")


@cli.command("remove")
def mcp_remove(
    name: Annotated[
        str,
        typer.Argument(help="Name of the MCP server to remove."),
    ],
):
    """Remove an MCP server."""
    config = _load_mcp_config()
    servers = config.get("mcpServers", {})
    if name not in servers:
        typer.echo(f"MCP server '{name}' not found.", err=True)
        raise typer.Exit(code=1)
    del servers[name]
    _save_mcp_config(config)
    typer.echo(f"Removed MCP server '{name}' from {get_global_mcp_config_file()}.")


def _has_oauth_tokens(server_url: str) -> bool:
    """Check if OAuth tokens exist for the server."""
    import asyncio

    from kimo_cli.mcp_oauth import has_mcp_oauth_tokens

    async def _check() -> bool:
        return await has_mcp_oauth_tokens(server_url)

    return asyncio.run(_check())


@cli.command("list")
def mcp_list():
    """List all MCP servers."""
    config_file = get_global_mcp_config_file()
    config = _load_mcp_config()
    servers: dict[str, Any] = config.get("mcpServers", {})

    typer.echo(f"MCP config file: {config_file}")
    if not servers:
        typer.echo("No MCP servers configured.")
        return

    for name, server in servers.items():
        if "command" in server:
            cmd = server["command"]
            cmd_args = " ".join(server.get("args", []))
            line = f"{name} (stdio): {cmd} {cmd_args}".rstrip()
        elif "url" in server:
            transport = server.get("transport") or "http"
            if transport == "streamable-http":
                transport = "http"
            line = f"{name} ({transport}): {server['url']}"
            if server.get("auth") == "oauth" and not _has_oauth_tokens(server["url"]):
                line += " [authorization required - run: kimo mcp auth " + name + "]"
        else:
            line = f"{name}: {server}"
        typer.echo(f"  {line}")


@cli.command("auth")
def mcp_auth(
    name: Annotated[
        str,
        typer.Argument(help="Name of the MCP server to authorize."),
    ],
):
    """Authorize with an OAuth-enabled MCP server."""
    import asyncio

    server = _get_mcp_server(name, require_remote=True)
    if server.get("auth") != "oauth":
        typer.echo(f"MCP server '{name}' does not use OAuth. Add with --auth oauth.", err=True)
        raise typer.Exit(code=1)

    async def _auth() -> None:
        typer.echo(f"Authorizing with '{name}'...")
        typer.echo("A browser window will open for authorization.")

        try:
            import fastmcp

            from kimo_cli.mcp_oauth import prepare_mcp_server_config

            client = fastmcp.Client({"mcpServers": {name: prepare_mcp_server_config(server)}})
            async with client:
                tools = await client.list_tools()
                typer.echo(f"Successfully authorized with '{name}'.")
                typer.echo(f"Available tools: {len(tools)}")
        except ImportError:
            typer.echo("OAuth support not available.", err=True)
            raise typer.Exit(code=1) from None
        except Exception as e:
            typer.echo(f"Authorization failed: {type(e).__name__}: {e}", err=True)
            raise typer.Exit(code=1) from None

    asyncio.run(_auth())


@cli.command("reset-auth")
def mcp_reset_auth(
    name: Annotated[
        str,
        typer.Argument(help="Name of the MCP server to reset authorization."),
    ],
):
    """Reset OAuth authorization for an MCP server (clear cached tokens)."""
    import asyncio

    server = _get_mcp_server(name, require_remote=True)

    async def _reset_auth() -> None:
        from kimo_cli.mcp_oauth import create_mcp_oauth_token_storage

        storage = create_mcp_oauth_token_storage(server["url"])
        await storage.clear()

    try:
        asyncio.run(_reset_auth())
        typer.echo(f"OAuth tokens cleared for '{name}'.")
    except ImportError:
        typer.echo("OAuth support not available.", err=True)
        raise typer.Exit(code=1) from None
    except Exception as e:
        typer.echo(f"Failed to clear tokens: {type(e).__name__}: {e}", err=True)
        raise typer.Exit(code=1) from None


@cli.command("test")
def mcp_test(
    name: Annotated[
        str,
        typer.Argument(help="Name of the MCP server to test."),
    ],
):
    """Test connection to an MCP server and list available tools."""
    import asyncio

    server = _get_mcp_server(name)
    # An OAuth server without tokens logs in during the connect, in the user's
    # browser; the probe's timeout would cut that off mid-login. A stdio server
    # can carry ``auth: oauth`` in a hand-edited mcp.json while having no ``url``
    # at all, so the lookup must not assume one is present.
    server_url = server.get("url")
    needs_login = (
        server.get("auth") == "oauth"
        and isinstance(server_url, str)
        and bool(server_url)
        and not _has_oauth_tokens(server_url)
    )

    async def _test() -> None:
        from kimo_cli.mcp_probe import DEFAULT_PROBE_TIMEOUT_S, probe_mcp_server

        typer.echo(f"Testing connection to '{name}'...")
        result = await probe_mcp_server(
            name, server, timeout_s=None if needs_login else DEFAULT_PROBE_TIMEOUT_S
        )

        if not result.ok:
            typer.echo(f"✗ Connection failed: {result.error}", err=True)
            raise typer.Exit(code=1) from None

        typer.echo(f"✓ Connected to '{name}'")
        typer.echo(f"  Available tools: {len(result.tools)}")
        if result.tools:
            typer.echo("  Tools:")
            for tool in result.tools:
                desc = tool.description
                if len(desc) > 50:
                    desc = desc[:47] + "..."
                typer.echo(f"    - {tool.name}: {desc}")

    asyncio.run(_test())
