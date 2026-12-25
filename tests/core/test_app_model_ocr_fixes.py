"""OCR regression tests for KimoCLI.create explicit model validation."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from kimo_cli.app import KimoCLI
from kimo_cli.config import LLMModel
from kimo_cli.exception import ConfigError


@pytest.mark.asyncio
async def test_explicit_unknown_model_name_raises_config_error_at_startup(
    session, config, monkeypatch
) -> None:
    config.models = {
        "known-a": LLMModel(provider="p", model="a", max_context_size=1000),
        "known-b": LLMModel(provider="p", model="b", max_context_size=1000),
    }
    config.default_model = "known-a"

    with (
        patch("kimo_cli.app.Runtime.create") as runtime_create,
        pytest.raises(ConfigError) as exc_info,
    ):
        await KimoCLI.create(session, config=config, model_name="typo-model")

    msg = str(exc_info.value)
    assert "typo-model" in msg
    assert "known-a" in msg and "known-b" in msg
    runtime_create.assert_not_called()


@pytest.mark.asyncio
async def test_unset_model_name_without_default_model_still_uses_placeholder_path(
    session, config
) -> None:
    """When neither model_name nor default_model is set, legacy placeholder startup remains."""
    config.models = {}
    config.default_model = ""

    with (
        patch("kimo_cli.app.Runtime.create") as runtime_create,
        patch("kimo_cli.app.load_agent", side_effect=RuntimeError("stop after model selection")),
    ):
        runtime_create.side_effect = RuntimeError("reached runtime create")
        with pytest.raises(RuntimeError, match="reached runtime create"):
            await KimoCLI.create(session, config=config, model_name=None)
