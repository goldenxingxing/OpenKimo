"""Regression tests for V104: legacy LLM_PROVIDER matches provider type as well as key."""

from __future__ import annotations

import copy

import pytest
from pydantic import SecretStr

from kimo_cli.config import Config, LLMModel, LLMProvider
from kimo_cli.web.api import config as config_module


def _make_config() -> Config:
    return Config(
        default_model="",
        providers={
            "claude": LLMProvider(
                type="anthropic", base_url="", api_key=SecretStr("anthropic-key")
            ),
            "openai": LLMProvider(
                type="openai_legacy", base_url="", api_key=SecretStr("openai-key")
            ),
        },
        models={
            # Listed first so fallback `next(iter(config.models))` picks it.
            "claude-sonnet": LLMModel(
                provider="claude", model="claude-sonnet", max_context_size=200000
            ),
            "gpt-4o": LLMModel(provider="openai", model="gpt-4o", max_context_size=128000),
        },
    )


@pytest.fixture(autouse=True)
def _clean_legacy_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in (
        "LLM_PROVIDERS",
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "LLM_DEFAULT_PROVIDER",
        "LLM_PROVIDER",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(config_module, "parse_llm_providers_env", lambda: [])
    monkeypatch.setattr(config_module, "save_config", lambda _c: None)


@pytest.mark.parametrize(
    ("llm_provider", "expected"),
    [
        ("openai_legacy", "gpt-4o"),  # documented provider type value
        ("openai", "gpt-4o"),  # provider key still matches
        ("anthropic", "claude-sonnet"),
        ("", "claude-sonnet"),  # unset falls back to first model
        ("nonexistent_type", "claude-sonnet"),  # no match falls back to first
    ],
)
def test_legacy_llm_provider_matches_type_and_key(
    monkeypatch: pytest.MonkeyPatch,
    llm_provider: str,
    expected: str,
) -> None:
    cfg = _make_config()
    monkeypatch.setattr(config_module, "load_config", lambda: copy.deepcopy(cfg))
    if llm_provider:
        monkeypatch.setenv("LLM_PROVIDER", llm_provider)

    gc = config_module._build_global_config()

    assert gc.default_model == expected
