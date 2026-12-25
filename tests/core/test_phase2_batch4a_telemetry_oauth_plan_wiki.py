"""Regressions for phase2 batch4a.

C0775/C0972 per-session telemetry identity, C0940 plan-mode pending activation
committed only after append, C1988 OAuth 401 rebuilds the chat provider, and
C1016 wiki_remote_roots producer.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from kaos.local import local_kaos
from kaos.path import KaosPath
from kosong.chat_provider import APIStatusError
from kosong.tooling.empty import EmptyToolset
from pydantic import SecretStr

import kimo_cli.telemetry as telemetry_mod
from kimo_cli.auth.oauth import OAuthManager
from kimo_cli.config import Config, LLMModel, LLMProvider, OAuthRef
from kimo_cli.llm import LLM
from kimo_cli.metadata import WorkDirMeta
from kimo_cli.session import Session
from kimo_cli.session_state import SessionState
from kimo_cli.soul.agent import Agent, Runtime
from kimo_cli.soul.context import Context
from kimo_cli.soul.kimosoul import KimoSoul
from kimo_cli.tools.file import managed_wiki
from kimo_cli.wire.file import WireFile


class _Sink:
    def __init__(self) -> None:
        self.events: list[dict[str, object]] = []
        self.flushed = 0
        self.cleared = False

    def accept(self, event: dict[str, object]) -> None:
        self.events.append(event)

    async def flush(self) -> None:
        self.flushed += 1

    def flush_sync(self) -> None:
        self.flushed += 1

    def clear_buffer(self) -> None:
        self.cleared = True


@pytest.fixture(autouse=True)
def _reset_telemetry(monkeypatch: pytest.MonkeyPatch):
    telemetry_mod._event_queue.clear()
    telemetry_mod._device_id.set(None)
    telemetry_mod._session_id.set(None)
    telemetry_mod._sink.set(None)
    monkeypatch.setattr(telemetry_mod, "_disabled", False)
    yield
    telemetry_mod._event_queue.clear()
    telemetry_mod._device_id.set(None)
    telemetry_mod._session_id.set(None)
    telemetry_mod._sink.set(None)


# ---------------------------------------------------------------------------
# C0775 / C0972 — telemetry identity and sink are isolated per session
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_concurrent_sessions_do_not_overwrite_each_others_telemetry() -> None:
    sink_a = _Sink()
    sink_b = _Sink()

    async def run_session(name: str, sink: _Sink) -> None:
        telemetry_mod.set_context(device_id=f"device-{name}", session_id=f"session-{name}")
        telemetry_mod.attach_sink(sink)
        await asyncio.sleep(0)
        telemetry_mod.track("probe", which=name)

    await asyncio.gather(run_session("a", sink_a), run_session("b", sink_b))

    assert [e["event"] for e in sink_a.events] == ["probe"]
    assert [e["session_id"] for e in sink_a.events] == ["session-a"]
    assert [e["device_id"] for e in sink_a.events] == ["device-a"]
    assert [e["session_id"] for e in sink_b.events] == ["session-b"]
    assert [e["device_id"] for e in sink_b.events] == ["device-b"]


@pytest.mark.asyncio
async def test_captured_scope_can_be_reentered_from_another_task() -> None:
    sink = _Sink()
    telemetry_mod.set_context(device_id="device-a", session_id="session-a")
    telemetry_mod.attach_sink(sink)
    scope = telemetry_mod.capture_scope()

    async def work_in_foreign_context() -> None:
        # Simulate a task that did not inherit the session's context values.
        telemetry_mod._device_id.set(None)
        telemetry_mod._session_id.set(None)
        telemetry_mod._sink.set(None)
        telemetry_mod.track("outside_scope")
        with telemetry_mod.use_scope(scope):
            telemetry_mod.track("inside_scope")
        telemetry_mod.track("after_scope")

    await asyncio.create_task(work_in_foreign_context())

    assert [e["event"] for e in sink.events] == ["inside_scope"]
    assert sink.events[0]["session_id"] == "session-a"
    assert sink.events[0]["device_id"] == "device-a"
    # Events outside the scope had no sink, so they queued instead of leaking.
    assert [e["event"] for e in telemetry_mod._event_queue] == [
        "outside_scope",
        "after_scope",
    ]


# ---------------------------------------------------------------------------
# C0940 — plan-mode pending activation commits only after append succeeds
# ---------------------------------------------------------------------------


def _make_soul(runtime: Runtime, tmp_path: Path) -> KimoSoul:
    agent = Agent(
        name="Test Agent",
        system_prompt="Test system prompt.",
        toolset=EmptyToolset(),
        runtime=runtime,
    )
    return KimoSoul(agent, context=Context(file_backend=tmp_path / "history.jsonl"))


@pytest.mark.asyncio
async def test_pending_plan_activation_survives_failed_append_and_commits_once(
    runtime: Runtime,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("kimo_cli.tools.plan.heroes.PLANS_DIR", tmp_path)
    soul = _make_soul(runtime, tmp_path)
    soul._set_plan_mode(True, source="manual")
    assert soul.pending_plan_activation_injection is True

    original_append = soul._context.append_message

    async def failing_append(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("disk full")

    monkeypatch.setattr(soul._context, "append_message", failing_append)
    with pytest.raises(RuntimeError, match="disk full"):
        await soul._deliver_dynamic_injections()
    # The reminder was not delivered, so it must still be pending.
    assert soul._pending_plan_activation_injection is True

    monkeypatch.setattr(soul._context, "append_message", original_append)
    await soul._deliver_dynamic_injections()
    assert soul._pending_plan_activation_injection is False
    assert len(soul.context.history) == 1
    assert "Plan mode is active." in soul.context.history[0].extract_text(" ")

    # The one-shot reminder is not delivered a second time.
    await soul._deliver_dynamic_injections()
    assert len(soul.context.history) == 1


# ---------------------------------------------------------------------------
# C1988 — 401 rebuilds the chat provider with the refreshed token
# ---------------------------------------------------------------------------


def _oauth_config(runtime: Runtime) -> tuple[LLMProvider, LLMModel]:
    provider = LLMProvider(
        type="openai_legacy",
        base_url="https://api.test/v1",
        api_key=SecretStr(""),
        oauth=OAuthRef(storage="file", key="oauth/openai"),
    )
    model = LLMModel(provider="managed:openai", model="gpt-4o", max_context_size=1000)
    runtime.config.providers[model.provider] = provider
    runtime.config.models["openai/gpt-4o"] = model
    return provider, model


@pytest.mark.asyncio
async def test_auth_refresh_rebuilds_chat_provider_with_new_token(
    runtime: Runtime,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider_cfg, model_cfg = _oauth_config(runtime)
    old_provider = SimpleNamespace(name="old", thinking_effort="high")
    new_provider = SimpleNamespace(name="new", thinking_effort="high")
    runtime.llm = LLM(
        chat_provider=old_provider,  # type: ignore[arg-type]
        max_context_size=1000,
        capabilities=set(),
        model_config=model_cfg,
        provider_config=provider_cfg,
    )
    soul = _make_soul(runtime, tmp_path)
    runtime.oauth.ensure_fresh = AsyncMock()
    created: list[dict[str, object]] = []

    def fake_create_llm(
        provider: LLMProvider,
        model: LLMModel,
        *,
        thinking: bool | None = None,
        session_id: str | None = None,
        oauth: OAuthManager | None = None,
    ) -> LLM:
        created.append(
            {
                "provider": provider,
                "model": model,
                "thinking": thinking,
                "session_id": session_id,
                "oauth": oauth,
            }
        )
        return LLM(
            chat_provider=new_provider,  # type: ignore[arg-type]
            max_context_size=1000,
            capabilities=set(),
            model_config=model,
            provider_config=provider,
        )

    monkeypatch.setattr("kimo_cli.llm.create_llm", fake_create_llm)

    seen: list[object] = []

    async def operation() -> str:
        seen.append(runtime.llm.chat_provider)
        if len(seen) == 1:
            raise APIStatusError(401, "expired token")
        return "ok"

    result = await soul._run_with_connection_recovery("step", operation, chat_provider=old_provider)

    assert result == "ok"
    assert seen == [old_provider, new_provider]
    assert runtime.llm.chat_provider is new_provider
    assert created[0]["thinking"] is True
    assert created[0]["session_id"] == runtime.session.id
    assert created[0]["oauth"] is runtime.oauth


# ---------------------------------------------------------------------------
# C1016 — wiki_remote_roots has a config producer and reaches Runtime
# ---------------------------------------------------------------------------


def test_config_wiki_remote_roots_defaults_to_empty_and_parses_values() -> None:
    assert Config().wiki_remote_roots == []
    assert Config(wiki_remote_roots=["/srv/wiki"]).wiki_remote_roots == ["/srv/wiki"]


def test_runtime_wiki_remote_roots_default_and_subagent_copy(runtime: Runtime) -> None:
    assert runtime.wiki_remote_roots == ()
    runtime.wiki_remote_roots = ("/srv/wiki",)
    subagent = runtime.copy_for_subagent(agent_id="a1", subagent_type="mocker")
    assert subagent.wiki_remote_roots == ("/srv/wiki",)


def test_remote_managed_target_uses_configured_roots(runtime: Runtime, tmp_path: Path) -> None:
    manager = SimpleNamespace(layout=SimpleNamespace(root=tmp_path / "wiki"))
    runtime.wiki_remote_roots = ("/srv/wiki",)

    inside = managed_wiki._is_remote_managed_target(
        KaosPath("/srv/wiki/draft/a.md"),
        runtime,
        manager,  # type: ignore[arg-type]
    )
    outside = managed_wiki._is_remote_managed_target(
        KaosPath("/srv/other/a.md"),
        runtime,
        manager,  # type: ignore[arg-type]
    )

    assert inside is True
    assert outside is False


@pytest.mark.asyncio
async def test_runtime_create_propagates_wiki_remote_roots(
    config: Config,
    environment,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import kimo_cli.soul.agent as agent_module

    wiki_root = tmp_path / "shared-data" / "users" / "default" / "wiki"
    monkeypatch.setenv("OPENKIMO_WIKI_ROOT", str(wiki_root))
    monkeypatch.setattr(agent_module, "list_directory", AsyncMock(return_value=""))
    monkeypatch.setattr(agent_module, "load_agents_md", AsyncMock(return_value=None))
    monkeypatch.setattr(agent_module.Environment, "detect", AsyncMock(return_value=environment))
    monkeypatch.setattr(agent_module, "resolve_skills_roots", AsyncMock(return_value=[]))
    monkeypatch.setattr(agent_module, "discover_skills_from_roots", AsyncMock(return_value=[]))
    monkeypatch.setattr(agent_module, "index_skills", lambda _skills: {})
    monkeypatch.setattr(agent_module, "format_skills_for_prompt", lambda _skills: None)
    config.wiki_remote_roots = ["/srv/wiki", "  ", "/srv/wiki2"]

    work_dir = tmp_path / "workspace"
    work_dir.mkdir(parents=True)
    session_root = tmp_path / "sessions" / "s"
    session_root.mkdir(parents=True)
    session = Session(
        id="remote-roots-session",
        work_dir=KaosPath.unsafe_from_local_path(work_dir),
        work_dir_meta=WorkDirMeta(path=str(work_dir), kaos=local_kaos.name),
        context_file=session_root / "context.jsonl",
        wire_file=WireFile(path=session_root / "wire.jsonl"),
        state=SessionState(),
        title="Test Session",
        updated_at=0.0,
        storage_dir=session_root,
    )

    created = await Runtime.create(
        config, OAuthManager(config), llm=None, session=session, yolo=False
    )
    try:
        assert created.wiki_remote_roots == ("/srv/wiki", "/srv/wiki2")
    finally:
        if created.wiki is not None:
            created.wiki.close()
