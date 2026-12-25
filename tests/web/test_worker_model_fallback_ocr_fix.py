"""Regression tests: stale session_config.json model falls back instead of bricking worker."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from kimo_cli.config import LLMModel
from kimo_cli.web.runner import worker as worker_mod


def _model(name: str) -> LLMModel:
    return LLMModel(provider="prov", model=name, max_context_size=128_000)


@pytest.mark.parametrize(
    ("override", "expected"),
    [
        ({"model": "still-configured"}, "still-configured"),
        ({"model": "deleted-model"}, None),
        ({}, None),
        ({"model": ""}, None),
        ({"model": 123}, None),
    ],
)
def test_resolve_session_model_override(override: dict[str, Any], expected: str | None) -> None:
    fake_cfg = SimpleNamespace(
        models={"still-configured": _model("x")}, default_model="still-configured"
    )
    with patch.object(worker_mod, "load_config", return_value=fake_cfg):
        assert worker_mod.resolve_session_model_override(override) == expected


@pytest.mark.asyncio
async def test_run_worker_falls_back_to_default_when_persisted_model_removed(
    tmp_path,
) -> None:
    session_id = uuid4()
    session_dir = tmp_path / "sess"
    session_dir.mkdir()
    (session_dir / "session_config.json").write_text(
        '{"model": "deleted-old-model", "thinking": true}', encoding="utf-8"
    )
    fake_session = SimpleNamespace(
        dir=session_dir, work_dir=tmp_path, wire_file=SimpleNamespace(lease=None)
    )
    fake_kimo = SimpleNamespace(run_wire_stdio=AsyncMock(), close=AsyncMock(), _resolved_model=None)
    cfg_with_default = SimpleNamespace(
        default_model="current-default",
        models={"current-default": _model("current-default")},
    )

    with (
        patch.object(
            worker_mod,
            "load_session_by_id",
            return_value=SimpleNamespace(kimo_cli_session=fake_session),
        ),
        patch.object(
            worker_mod,
            "get_global_mcp_config_file",
            return_value=tmp_path / "nonexistent-mcp.json",
        ),
        patch.object(worker_mod, "claim_session_lease", return_value=MagicMock()),
        patch.object(worker_mod, "load_config", return_value=cfg_with_default),
        patch.object(worker_mod, "KimoCLI") as kimo_cls,
    ):
        kimo_cls.create = AsyncMock(return_value=fake_kimo)
        await worker_mod.run_worker(session_id)

    kimo_cls.create.assert_awaited_once()
    kwargs = kimo_cls.create.await_args.kwargs
    # None makes KimoCLI.create use config.default_model (no KeyError/ConfigError)
    assert kwargs["model_name"] is None
    assert kwargs["thinking"] is True


@pytest.mark.asyncio
async def test_create_uses_default_model_when_session_model_none(session, config) -> None:
    """End-to-end check that model_name=None with default_model selects default cleanly."""
    from pydantic import SecretStr

    from kimo_cli.app import KimoCLI
    from kimo_cli.config import LLMProvider

    config.models = {"current-default": _model("current-default")}
    config.providers["prov"] = LLMProvider(
        type="openai_legacy",
        base_url="https://example.com/v1",
        api_key=SecretStr("sk-test"),
    )
    config.default_model = "current-default"

    with (
        patch(
            "kimo_cli.app.Runtime.create",
            side_effect=RuntimeError("reached runtime create"),
        ) as runtime_create,
        pytest.raises(RuntimeError, match="reached runtime create"),
    ):
        await KimoCLI.create(session, config=config, model_name=None)

    runtime_create.assert_called_once()
