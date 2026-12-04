"""``_build_global_config`` treats .env LLM_PROVIDERS as the single source of truth.

The admin panel reads config.toml; Settings removes providers from .env. If a
provider/model was deleted in Settings but its ``[models.X]``/``[providers.X]``
block survives in config.toml (a config migration, a non-Settings writer, or a
failed prune), the old add-only merge resurrected it on every request. These
tests pin the fix: names absent from the env list are neither served nor
written back.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from pydantic import SecretStr

from kimo_cli.config import LLMModel, LLMProvider
from kimo_cli.web.api import config as config_module


def _model(name: str) -> LLMModel:
    return LLMModel(provider=name, model=name, max_context_size=100000)


def _provider(name: str) -> LLMProvider:
    return LLMProvider(type="openai_legacy", base_url="", api_key=SecretStr("k"))


def _cfg(models: dict[str, LLMModel], providers: dict[str, LLMProvider]):
    return SimpleNamespace(
        providers=providers,
        models=models,
        default_model=next(iter(models)),
        default_thinking=True,
        loop_control=SimpleNamespace(compaction_trigger_ratio=0.7),
    )


def test_deleted_models_are_not_served_nor_written_back(monkeypatch: pytest.MonkeyPatch) -> None:
    """'gone' exists only in config.toml (deleted from .env) -> filtered out and
    pruned on write-back; 'new' comes from env -> added and served."""
    env_list = [
        {
            "name": "ds",
            "type": "openai_legacy",
            "model": "ds",
            "api_key": "k",
            "base_url": "",
            "max_context_size": 100000,
            "capabilities": [],
        },
        {
            "name": "new",
            "type": "openai_legacy",
            "model": "new",
            "api_key": "k",
            "base_url": "",
            "max_context_size": 100000,
            "capabilities": [],
        },
    ]
    monkeypatch.setattr(config_module, "parse_llm_providers_env", lambda: env_list)
    cfg = _cfg(
        models={"ds": _model("ds"), "gone": _model("gone")},
        providers={"ds": _provider("ds"), "gone": _provider("gone")},
    )
    monkeypatch.setattr(config_module, "load_config", lambda: cfg)
    saved: list = []
    monkeypatch.setattr(config_module, "save_config", lambda c: saved.append(c))

    gc = config_module._build_global_config()

    assert {m.name for m in gc.models} == {"ds", "new"}
    assert "gone" not in gc.models  # stale not served
    # write-back pruned the stale entry and kept the env ones
    assert saved, "env_models_added should trigger save_config"
    assert "gone" not in saved[0].models
    assert "gone" not in saved[0].providers
    assert {"ds", "new"} <= set(saved[0].models)


def test_no_llm_providers_keeps_plain_config_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without LLM_PROVIDERS (legacy/plain-config mode) nothing is filtered."""
    monkeypatch.setattr(config_module, "parse_llm_providers_env", lambda: [])
    for k in ("OPENAI_API_KEY", "OPENAI_MODEL_NAME"):
        monkeypatch.delenv(k, raising=False)
    cfg = _cfg(
        models={"a": _model("a"), "b": _model("b")},
        providers={"a": _provider("a"), "b": _provider("b")},
    )
    monkeypatch.setattr(config_module, "load_config", lambda: cfg)

    gc = config_module._build_global_config()

    assert {m.name for m in gc.models} == {"a", "b"}


def test_invalid_env_entry_warning_leaks_no_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    """The skip warning must identify the entry without logging its api_key."""
    secret = "sk-secret-12345"
    env_list = [{"name": "bad", "api_key": secret, "model": "m"}]  # missing "type"
    monkeypatch.setattr(config_module, "parse_llm_providers_env", lambda: env_list)
    cfg = _cfg(models={"x": _model("x")}, providers={"x": _provider("x")})
    monkeypatch.setattr(config_module, "load_config", lambda: cfg)
    monkeypatch.setattr(config_module, "save_config", lambda c: None)
    messages: list[str] = []

    class _Logger:
        def warning(self, msg: str, **kw: object) -> None:
            messages.append(msg.format(**kw))

        def info(self, msg: str, **kw: object) -> None:
            pass

    monkeypatch.setattr(config_module, "logger", _Logger())

    config_module._build_global_config()

    assert messages, "the invalid entry must still be reported"
    assert all(secret not in m for m in messages)
    assert "bad" in messages[0]


def test_prune_reselects_a_default_pointing_at_a_deleted_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """default_model='gone' would fail Config validation on the next load."""
    env_list = [
        {
            "name": "ds",
            "type": "openai_legacy",
            "model": "ds",
            "api_key": "k",
            "base_url": "",
            "max_context_size": 100000,
            "capabilities": [],
        },
    ]
    monkeypatch.setattr(config_module, "parse_llm_providers_env", lambda: env_list)
    cfg = _cfg(
        models={"gone": _model("gone"), "ds": _model("ds")},
        providers={"gone": _provider("gone"), "ds": _provider("ds")},
    )
    assert cfg.default_model == "gone"
    monkeypatch.setattr(config_module, "load_config", lambda: cfg)
    saved: list = []
    monkeypatch.setattr(config_module, "save_config", lambda c: saved.append(c))

    config_module._build_global_config()

    assert saved
    assert saved[0].default_model == "ds"  # reselected, still valid
    assert saved[0].default_model in saved[0].models


def test_deletion_only_prune_is_saved_too(monkeypatch: pytest.MonkeyPatch) -> None:
    """Nothing added, one stale model removed: the prune must still hit disk."""
    env_list = [
        {
            "name": "ds",
            "type": "openai_legacy",
            "model": "ds",
            "api_key": "k",
            "base_url": "",
            "max_context_size": 100000,
            "capabilities": [],
        },
    ]
    monkeypatch.setattr(config_module, "parse_llm_providers_env", lambda: env_list)
    cfg = _cfg(
        models={"ds": _model("ds"), "gone": _model("gone")},
        providers={"ds": _provider("ds"), "gone": _provider("gone")},
    )
    monkeypatch.setattr(config_module, "load_config", lambda: cfg)
    saved: list = []
    monkeypatch.setattr(config_module, "save_config", lambda c: saved.append(c))

    config_module._build_global_config()

    assert saved, "a deletion-only prune must be persisted"
    assert "gone" not in saved[0].models
    assert "gone" not in saved[0].providers


def test_prune_does_not_take_a_still_referenced_provider_down_with_a_model_alias(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stale model named like a provider key must not delete that provider.

    The old prune popped providers by stale *model* name; here 'shared' is both
    a stale model alias and the provider key that 'keep' still references, so
    removing it would orphan 'keep' and fail Config validation.
    """
    env_list = [
        {
            "name": "keep",
            "type": "openai_legacy",
            "model": "keep",
            "api_key": "k",
            "base_url": "",
            "max_context_size": 100000,
            "capabilities": [],
        },
    ]
    monkeypatch.setattr(config_module, "parse_llm_providers_env", lambda: env_list)
    keep = LLMModel(provider="shared", model="keep", max_context_size=100000)
    alias = LLMModel(provider="shared", model="shared", max_context_size=100000)
    cfg = _cfg(
        models={"keep": keep, "shared": alias},
        providers={"shared": _provider("shared")},
    )
    monkeypatch.setattr(config_module, "load_config", lambda: cfg)
    saved: list = []
    monkeypatch.setattr(config_module, "save_config", lambda c: saved.append(c))

    gc = config_module._build_global_config()

    assert saved
    assert "shared" not in saved[0].models  # stale model alias pruned
    assert "shared" in saved[0].providers  # provider key survives: still referenced
    assert {m.name for m in gc.models} == {"keep"}
