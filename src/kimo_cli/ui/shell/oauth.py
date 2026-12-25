from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from kimo_cli.auth.platforms import is_managed_provider_key, parse_managed_provider_key
from kimo_cli.cli import Reload
from kimo_cli.config import LLMModel, load_config, save_config
from kimo_cli.exception import ConfigError
from kimo_cli.soul.kimosoul import KimoSoul
from kimo_cli.ui.shell.console import console
from kimo_cli.ui.shell.setup import select_platform, setup_platform
from kimo_cli.ui.shell.slash import ensure_kimo_soul, registry

if TYPE_CHECKING:
    from kimo_cli.ui.shell import Shell


def current_model_key(soul: KimoSoul) -> str | None:
    """Key of the running model under ``config.models``, if it is still listed.

    A background model refresh can drop the running model from ``config.models``
    while the session keeps using it. ``default_model`` is not a substitute for
    it: that model belongs to some other provider. See :func:`current_provider_key`.
    """
    config = soul.runtime.config
    curr_model_cfg = soul.runtime.llm.model_config if soul.runtime.llm else None
    if curr_model_cfg is not None:
        for name, model_cfg in config.models.items():
            if model_cfg == curr_model_cfg:
                return name
        return None
    return config.default_model or None


def current_provider_key(soul: KimoSoul) -> str | None:
    """Provider this session is logged in to.

    The running model's own provider answers even when that model was removed
    from ``config.models``; ``default_model`` only answers when there is no
    active runtime model at all. Using ``default_model`` as a fallback would
    log out whichever provider happens to be the default.
    """
    config = soul.runtime.config
    curr_model_cfg = soul.runtime.llm.model_config if soul.runtime.llm else None
    if curr_model_cfg is not None:
        return curr_model_cfg.provider or None
    default_cfg = config.models.get(config.default_model) if config.default_model else None
    return default_cfg.provider if default_cfg is not None else None


@registry.command(aliases=["setup"])
async def login(app: Shell, args: str) -> None:
    """Login or setup a platform."""
    soul = ensure_kimo_soul(app)
    if soul is None:
        return
    platform = await select_platform()
    if platform is None:
        return
    config_file = soul.runtime.config.source_file
    if config_file is None:
        console.print(
            "[yellow]Login persistence requires a config file; "
            "restart without --config (use --config-file) instead.[/yellow]"
        )
        return
    ok = await setup_platform(platform, config_file=config_file)
    if not ok:
        return
    from kimo_cli.telemetry import track

    track("login", provider=platform.id)
    await asyncio.sleep(1)
    console.clear()
    raise Reload


@registry.command
async def logout(app: Shell, args: str) -> None:
    """Logout from the current platform."""
    soul = ensure_kimo_soul(app)
    if soul is None:
        return
    config = soul.runtime.config
    if not config.is_from_default_location:
        console.print(
            "[red]Logout requires the default config file; "
            "restart without --config/--config-file.[/red]"
        )
        return
    provider_key = current_provider_key(soul)
    if not provider_key:
        console.print("[yellow]No model selected; nothing to logout.[/yellow]")
        return
    if not is_managed_provider_key(provider_key):
        console.print("[yellow]Current provider is not managed; nothing to logout.[/yellow]")
        return
    platform_id = parse_managed_provider_key(provider_key)
    if not platform_id:
        console.print("[yellow]Current provider is not managed; nothing to logout.[/yellow]")
        return

    # Apply the removals to a fresh copy read from disk: saving the runtime
    # Config would write environment-injected keys/models into config.toml and
    # discard changes made to the file since this session started.
    try:
        disk_config = load_config()
    except (ConfigError, OSError) as exc:
        console.print(f"[red]Failed to load config: {exc}[/red]")
        return

    removed_provider = disk_config.providers.pop(provider_key, None)
    removed_models: dict[str, LLMModel] = {}
    prev_default = disk_config.default_model
    for key, model in list(disk_config.models.items()):
        if model.provider != provider_key:
            continue
        removed_models[key] = disk_config.models.pop(key)
        if disk_config.default_model == key:
            disk_config.default_model = ""
    try:
        save_config(disk_config)
    except (ConfigError, OSError) as exc:
        if removed_provider is not None:
            disk_config.providers[provider_key] = removed_provider
        disk_config.models.update(removed_models)
        disk_config.default_model = prev_default
        console.print(f"[red]Failed to save config: {exc}[/red]")
        return
    console.print("[green]✓[/green] Logged out successfully.")

    from kimo_cli.telemetry import track

    track("logout")
    await asyncio.sleep(1)
    console.clear()
    raise Reload
