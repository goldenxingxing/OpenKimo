"""Regression tests for OCR pkg_004: web config API fixes.

Covers C1221 (ratio persist + live push serialization), C1222 (OverflowError
from YAML `.inf`), C1223 (GET must not write config in restricted mode) and
C2090 (env_provider_names only from validated, merged entries).
"""

from __future__ import annotations

import asyncio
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
        default_model=next(iter(models), ""),
        default_thinking=True,
        loop_control=SimpleNamespace(compaction_trigger_ratio=0.7),
    )


def _env_entry(**overrides: object) -> dict[str, object]:
    entry: dict[str, object] = {
        "name": "good",
        "type": "openai_legacy",
        "model": "good",
        "api_key": "k",
        "base_url": "",
        "max_context_size": 100000,
        "capabilities": [],
    }
    entry.update(overrides)
    return entry


# --- C2090: env_provider_names comes only from validated, merged entries ---


def test_invalid_env_entry_does_not_prune_working_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        config_module,
        "parse_llm_providers_env",
        lambda: [{"name": "bad", "type": "not_a_provider", "model": "m", "api_key": "k"}],
    )
    cfg = _cfg(models={"other": _model("other")}, providers={"other": _provider("other")})
    monkeypatch.setattr(config_module, "load_config", lambda: cfg)
    saved: list = []
    monkeypatch.setattr(config_module, "save_config", lambda c: saved.append(c))

    gc = config_module._build_global_config()

    assert {m.name for m in gc.models} == {"other"}
    assert "other" in cfg.models
    assert saved == [], "a read must not wipe and persist config.toml"


def test_entry_skipped_for_missing_fields_does_not_reserve_its_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        config_module,
        "parse_llm_providers_env",
        lambda: [
            _env_entry(name="good", model="good"),
            # Missing `type` -> skipped by validation.
            {"name": "stale", "model": "m", "api_key": "k"},
        ],
    )
    cfg = _cfg(
        models={"good": _model("good"), "stale": _model("stale")},
        providers={"good": _provider("good"), "stale": _provider("stale")},
    )
    monkeypatch.setattr(config_module, "load_config", lambda: cfg)
    monkeypatch.setattr(config_module, "save_config", lambda c: None)

    gc = config_module._build_global_config()

    assert {m.name for m in gc.models} == {"good"}
    assert "stale" not in cfg.models


# --- C1222: int(max_context_size) overflow degrades to the default ----------


def test_infinite_max_context_size_degrades_to_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        config_module,
        "parse_llm_providers_env",
        lambda: [_env_entry(name="new", model="new", max_context_size=float("inf"))],
    )
    cfg = _cfg(models={}, providers={})
    cfg.default_model = ""
    monkeypatch.setattr(config_module, "load_config", lambda: cfg)
    monkeypatch.setattr(config_module, "save_config", lambda c: None)

    gc = config_module._build_global_config()  # must not raise OverflowError

    (model,) = gc.models
    assert model.name == "new"
    assert model.max_context_size == 1000000


# --- C1223: restricted-mode GET returns the snapshot without writing --------


@pytest.mark.asyncio
async def test_get_global_config_does_not_persist_when_writes_are_restricted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config_module, "_ensure_config_access", lambda r: None)
    monkeypatch.setattr(config_module, "parse_llm_providers_env", lambda: [_env_entry()])
    cfg = _cfg(models={}, providers={})
    cfg.default_model = ""
    monkeypatch.setattr(config_module, "load_config", lambda: cfg)
    saved: list = []
    monkeypatch.setattr(config_module, "save_config", lambda c: saved.append(c))

    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(restrict_sensitive_apis=True))
    )
    gc = await config_module.get_global_config(request)  # type: ignore[arg-type]

    assert {m.name for m in gc.models} == {"good"}
    assert saved == [], "GET must not save/prune config.toml in restricted mode"


@pytest.mark.asyncio
async def test_get_global_config_still_merges_into_config_when_allowed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config_module, "_ensure_config_access", lambda r: None)
    monkeypatch.setattr(config_module, "parse_llm_providers_env", lambda: [_env_entry()])
    cfg = _cfg(models={}, providers={})
    cfg.default_model = ""
    monkeypatch.setattr(config_module, "load_config", lambda: cfg)
    saved: list = []
    monkeypatch.setattr(config_module, "save_config", lambda c: saved.append(c))

    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(restrict_sensitive_apis=False))
    )
    gc = await config_module.get_global_config(request)  # type: ignore[arg-type]

    assert {m.name for m in gc.models} == {"good"}
    assert len(saved) == 1, "unrestricted GET keeps the previous merge-save behavior"


# --- C1221: persist + push is one critical section --------------------------


@pytest.mark.asyncio
async def test_concurrent_ratio_patches_push_the_persisted_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[tuple[str, float]] = []

    monkeypatch.setattr(config_module, "_ensure_config_access", lambda r: None)
    monkeypatch.setattr(config_module, "_ensure_sensitive_apis_allowed", lambda r: None)
    monkeypatch.setattr(config_module, "get_effective_model_names", lambda: set())

    def fake_load():
        return SimpleNamespace(
            providers={},
            models={},
            default_model="",
            default_thinking=False,
            loop_control=SimpleNamespace(compaction_trigger_ratio=0.7),
        )

    def fake_save(config) -> None:  # noqa: ANN001
        events.append(("save", config.loop_control.compaction_trigger_ratio))

    monkeypatch.setattr(config_module, "load_config", fake_load)
    monkeypatch.setattr(config_module, "save_config", fake_save)
    monkeypatch.setattr(
        config_module,
        "_build_global_config",
        lambda *a, **kw: config_module.GlobalConfig(
            default_model="", default_thinking=False, compaction_trigger_ratio=0.7, models=[]
        ),
    )

    class _SlowRunner:
        async def apply_compaction_ratio(self, ratio: float) -> list[str]:
            events.append(("push", ratio))
            # Yield long enough that an unserialized second PATCH could save
            # and push out of order.
            await asyncio.sleep(0.05)
            return []

    async def patch(ratio: float) -> None:
        await config_module.update_global_config(
            config_module.UpdateGlobalConfigRequest(compaction_trigger_ratio=ratio),
            SimpleNamespace(),
            runner=_SlowRunner(),  # type: ignore[arg-type]
        )

    await asyncio.gather(patch(0.6), patch(0.8))

    assert [kind for kind, _ in events] == ["save", "push", "save", "push"], events
    last_saved: float | None = None
    for kind, ratio in events:
        if kind == "save":
            last_saved = ratio
        else:
            assert ratio == last_saved, events
