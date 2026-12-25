from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

import aiohttp
from prompt_toolkit import PromptSession
from prompt_toolkit.shortcuts.choice_input import ChoiceInput
from pydantic import SecretStr

from kimo_cli import logger
from kimo_cli.auth.platforms import (
    PLATFORMS,
    ModelInfo,
    Platform,
    get_platform_by_name,
    list_models,
    managed_model_key,
    managed_provider_key,
)
from kimo_cli.config import (
    LLMModel,
    LLMProvider,
    load_config,
    save_config,
)
from kimo_cli.exception import ConfigError
from kimo_cli.ui.shell.console import console
from kimo_cli.ui.shell.slash import registry

if TYPE_CHECKING:
    from kimo_cli.ui.shell import Shell


async def select_platform() -> Platform | None:
    platform_name = await _prompt_choice(
        header="Select a platform (↑↓ navigate, Enter select, Ctrl+C cancel):",
        choices=[platform.name for platform in PLATFORMS],
    )
    if not platform_name:
        console.print("[red]No platform selected[/red]")
        return None

    platform = get_platform_by_name(platform_name)
    if platform is None:
        console.print("[red]Unknown platform[/red]")
        return None
    return platform


async def setup_platform(platform: Platform, config_file: Path | None = None) -> bool:
    result = await _setup_platform(platform)
    if not result:
        # error message already printed
        return False

    try:
        _apply_setup_result(result, config_file=config_file)
    except (ConfigError, OSError) as exc:
        console.print(f"[red]Failed to save config: {exc}[/red]")
        return False
    thinking_label = "on" if result.thinking else "off"
    console.print("[green]✓ Setup complete![/green]")
    console.print(f"  Platform: [bold]{result.platform.name}[/bold]")
    console.print(f"  Model:    [bold]{result.selected_model.id}[/bold]")
    console.print(f"  Thinking: [bold]{thinking_label}[/bold]")
    console.print("  Reloading...")
    return True


class _SetupResult(NamedTuple):
    platform: Platform
    api_key: SecretStr
    selected_model: ModelInfo
    models: list[ModelInfo]
    thinking: bool


async def _setup_platform(platform: Platform) -> _SetupResult | None:
    # enter the API key
    api_key = await _prompt_text("Enter your API key", is_password=True)
    api_key = (api_key or "").strip()
    if not api_key:
        # `if not api_key` alone let a key of spaces through, which is then
        # saved and fails later as an auth error with nothing pointing back
        # here.
        console.print("[yellow]No API key entered; setup cancelled.[/yellow]")
        return None

    # list models
    try:
        with console.status("[cyan]Verifying API key...[/cyan]"):
            models = await list_models(platform, api_key)
    except aiohttp.ClientResponseError as e:
        logger.error("Failed to get models: {error}", error=e)
        console.print(f"[red]Failed to get models: {e.message}[/red]")
        return None
    except Exception as e:
        logger.error("Failed to get models: {error}", error=e)
        console.print(f"[red]Failed to get models: {e}[/red]")
        return None

    # select the model
    if not models:
        console.print("[red]No models available for the selected platform[/red]")
        return None

    model_map = {model.id: model for model in models}
    model_id = await _prompt_choice(
        header="Select a model (↑↓ navigate, Enter select, Ctrl+C cancel):",
        choices=list(model_map),
    )
    if not model_id:
        console.print("[red]No model selected[/red]")
        return None

    selected_model = model_map[model_id]

    # Determine thinking mode based on model capabilities
    capabilities = selected_model.capabilities
    thinking: bool

    if "always_thinking" in capabilities:
        thinking = True
    elif "thinking" in capabilities:
        thinking_selection = await _prompt_choice(
            header="Enable thinking mode? (↑↓ navigate, Enter select, Ctrl+C cancel):",
            choices=["on", "off"],
        )
        if not thinking_selection:
            return None
        thinking = thinking_selection == "on"
    else:
        thinking = False

    return _SetupResult(
        platform=platform,
        api_key=SecretStr(api_key),
        selected_model=selected_model,
        models=models,
        thinking=thinking,
    )


def _apply_setup_result(result: _SetupResult, config_file: Path | None = None) -> None:
    config = load_config(config_file)
    provider_key = managed_provider_key(result.platform.id)
    model_key = managed_model_key(result.platform.id, result.selected_model.id)
    existing_provider = config.providers.get(provider_key)
    config.providers[provider_key] = LLMProvider(
        type="openai_legacy",
        base_url=result.platform.base_url,
        api_key=result.api_key,
        # Re-running setup only rotates credentials / base URL; carry over the
        # user's unrelated provider options instead of discarding them.
        env=existing_provider.env if existing_provider is not None else None,
        custom_headers=(
            existing_provider.custom_headers if existing_provider is not None else None
        ),
        reasoning_key=existing_provider.reasoning_key if existing_provider is not None else None,
        replay_reasoning=(
            existing_provider.replay_reasoning if existing_provider is not None else None
        ),
    )
    for key, model in list(config.models.items()):
        if model.provider == provider_key:
            del config.models[key]
    for model_info in result.models:
        capabilities = model_info.capabilities or None
        config.models[managed_model_key(result.platform.id, model_info.id)] = LLMModel(
            provider=provider_key,
            model=model_info.id,
            display_name=model_info.display_name,
            max_context_size=model_info.context_length,
            capabilities=capabilities,
        )
    config.default_model = model_key
    config.default_thinking = result.thinking

    save_config(config, config_file)


async def _prompt_choice(*, header: str, choices: list[str]) -> str | None:
    if not choices:
        return None

    try:
        return await ChoiceInput(
            message=header,
            options=[(choice, choice) for choice in choices],
            default=choices[0],
        ).prompt_async()
    except (EOFError, KeyboardInterrupt):
        return None


async def _prompt_text(prompt: str, *, is_password: bool = False) -> str | None:
    session = PromptSession[str]()
    try:
        return str(
            await session.prompt_async(
                f" {prompt}: ",
                is_password=is_password,
            )
        ).strip()
    except (EOFError, KeyboardInterrupt):
        return None


@registry.command
def reload(app: Shell, args: str):
    """Reload configuration"""
    from kimo_cli.cli import Reload

    raise Reload
