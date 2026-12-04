"""Regression tests for the sixth batch of reviewed ACP findings.

Covers: list_sessions snapshotting the live session map before awaiting
refresh(), and current_model_id being normalized against the model's
advertised variants instead of blindly combining default_model with
default_thinking.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from kaos.path import KaosPath

from kimo_cli.acp.server import (
    ACPServer,
    _expand_llm_models,
    _ModelIDConv,
    _normalize_model_id_conv,
)
from kimo_cli.config import LLMModel

# --------------------------------------------------------------------- #
# 2: list_sessions must not iterate the live dict across an await
# --------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_list_sessions_snapshots_the_session_map(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kimo_cli.acp import server as acp_server

    server = ACPServer()
    cwd = str(tmp_path)
    work_dir = KaosPath.unsafe_from_local_path(Path(cwd))

    async def fake_list(cls: type, wd: KaosPath) -> list[Any]:
        return []

    monkeypatch.setattr(acp_server.Session, "list", classmethod(fake_list))

    def make_active(session_id: str) -> SimpleNamespace:
        active = SimpleNamespace(
            id=session_id,
            title=f"title-{session_id}",
            updated_at=1.0,
            work_dir=work_dir,
        )

        async def refresh() -> None:
            # A concurrent new/load landing while list_sessions is awaiting:
            # mutating the live dict mid-iteration used to raise
            # `dictionary changed size during iteration`.
            server.sessions[f"late-{session_id}"] = (  # type: ignore[assignment]
                SimpleNamespace(cli=SimpleNamespace(session=active)),
                _ModelIDConv("m", False),
            )

        active.refresh = refresh
        return active

    server.sessions["s1"] = (  # type: ignore[assignment]
        SimpleNamespace(cli=SimpleNamespace(session=make_active("s1"))),
        _ModelIDConv("m", False),
    )

    resp = await server.list_sessions(cwd=cwd)

    assert [s.session_id for s in resp.sessions] == ["s1"]


# --------------------------------------------------------------------- #
# 3: current_model_id only ever names an advertised variant
# --------------------------------------------------------------------- #


def _models() -> dict[str, LLMModel]:
    return {
        "plain": LLMModel(provider="p", model="m-plain", max_context_size=1000),
        "opt": LLMModel(
            provider="p", model="m-opt", max_context_size=1000, capabilities={"thinking"}
        ),
        "always": LLMModel(
            provider="p",
            model="m-always",
            max_context_size=1000,
            capabilities={"always_thinking"},
        ),
    }


def _advertised_ids(models: dict[str, LLMModel], key: str) -> set[str]:
    return {str(info.model_id) for info in _expand_llm_models({key: models[key]})}


@pytest.mark.parametrize(
    ("key", "thinking", "expected"),
    [
        # A plain model never advertises a thinking variant.
        ("plain", True, _ModelIDConv("plain", False)),
        ("plain", False, _ModelIDConv("plain", False)),
        # An opt-in thinking model advertises both variants; keep the flag.
        ("opt", True, _ModelIDConv("opt", True)),
        ("opt", False, _ModelIDConv("opt", False)),
        # An always-thinking model advertises only the thinking variant.
        ("always", False, _ModelIDConv("always", True)),
        ("always", True, _ModelIDConv("always", True)),
        # Unknown model: fall back to the bare key.
        ("missing", True, _ModelIDConv("missing", False)),
    ],
)
def test_normalize_model_id_conv(key: str, thinking: bool, expected: _ModelIDConv) -> None:
    models = _models()
    normalized = _normalize_model_id_conv(models, _ModelIDConv(key, thinking))
    assert normalized == expected
    if key in models:
        # Whatever comes out must be one of the ids _expand_llm_models
        # advertises for that model — that is the whole point.
        assert normalized.to_acp_model_id() in _advertised_ids(models, key)
