"""Regression tests for W09 OCR fixes (hooks, agent resume, memory op, plan mode, slug)."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import ValidationError

from kimo_cli.hooks import engine as engine_module
from kimo_cli.hooks.engine import HookEngine
from kimo_cli.subagents import AgentTypeDefinition, ToolPolicy
from kimo_cli.tools.agent import AgentTool
from kimo_cli.tools.agent import Params as AgentParams
from kimo_cli.tools.memory import AddOp
from kimo_cli.tools.memory import Params as MemoryParams
from kimo_cli.tools.plan.enter import EnterPlanMode
from kimo_cli.tools.plan.heroes import (
    _slug_cache,
    get_or_create_slug,
    seed_slug_cache,
)
from kimo_cli.wire.types import QuestionRequest, ToolCall

# ---------------------------------------------------------------------------
# C11 — hooks/engine.py: bounded cleanup on caller CancelledError
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_c11_cancelled_dispatch_reaps_uncooperative_callback_within_grace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(engine_module, "_WIRE_HOOK_CANCEL_GRACE_S", 0.05)
    callback_started = asyncio.Event()
    release = asyncio.Event()
    tasks: list[asyncio.Task[Any]] = []

    async def uncooperative(_handle: Any) -> None:
        current = asyncio.current_task()
        assert current is not None
        tasks.append(current)
        callback_started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            # Refuse to finish until the test explicitly releases us.
            await release.wait()

    eng = HookEngine(on_wire_hook=uncooperative)
    dispatch = asyncio.create_task(
        eng._dispatch_wire_hook("w1", "PreToolUse", "Shell", {}, timeout=30)
    )
    await asyncio.wait_for(callback_started.wait(), timeout=1)

    start = time.monotonic()
    try:
        dispatch.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(dispatch, timeout=0.3)
        assert time.monotonic() - start < 0.3
    finally:
        release.set()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)


# ---------------------------------------------------------------------------
# src/kimo_cli/tools/agent/__init__.py:203 — empty resume="" is a new launch
# ---------------------------------------------------------------------------


def _install_explore_type(runtime: Any) -> None:
    if "explore" not in runtime.labor_market.builtin_types:
        runtime.labor_market.add_builtin_type(
            AgentTypeDefinition(
                name="explore",
                description="Explore codebase",
                agent_file=runtime.subagent_store.root / "explore.yaml",
                tool_policy=ToolPolicy(mode="inherit"),
            )
        )


def test_agent_empty_resume_is_not_reported_as_resumed(runtime: Any, monkeypatch: Any) -> None:
    _install_explore_type(runtime)
    captured: list[dict[str, Any]] = []
    monkeypatch.setattr(
        runtime.background_tasks,
        "create_agent_task",
        lambda **kwargs: captured.append(kwargs) or SimpleNamespace(id="task-1"),
    )

    tool = AgentTool(runtime)
    params = AgentParams(
        description="explore code",
        prompt="investigate",
        subagent_type="explore",
        resume="",
    )
    launched = tool._launch_agent_task(
        params, notify_on_terminal=False, require_tool_call_context=False
    )

    assert launched.resumed is False
    assert captured[0]["resumed"] is False
    # A new instance was created and gets its own fresh agent id.
    assert launched.agent_id
    assert runtime.subagent_store.require_instance(launched.agent_id).agent_id == launched.agent_id


@pytest.mark.parametrize("resume_value", ["   ", "\t"])
def test_agent_blank_resume_is_not_reported_as_resumed(
    runtime: Any, monkeypatch: Any, resume_value: str
) -> None:
    _install_explore_type(runtime)
    captured: list[dict[str, Any]] = []
    monkeypatch.setattr(
        runtime.background_tasks,
        "create_agent_task",
        lambda **kwargs: captured.append(kwargs) or SimpleNamespace(id="task-1"),
    )

    tool = AgentTool(runtime)
    params = AgentParams(
        description="explore code",
        prompt="investigate",
        subagent_type="explore",
        resume=resume_value,
    )
    launched = tool._launch_agent_task(
        params, notify_on_terminal=False, require_tool_call_context=False
    )
    assert launched.resumed is False
    assert captured[0]["resumed"] is False


def test_agent_real_resume_id_still_resumes(runtime: Any, monkeypatch: Any) -> None:
    _install_explore_type(runtime)
    from kimo_cli.subagents.models import AgentLaunchSpec

    store = runtime.subagent_store
    store.create_instance(
        agent_id="a1234567",
        description="prior agent",
        launch_spec=AgentLaunchSpec(
            agent_id="a1234567",
            subagent_type="explore",
            model_override=None,
            effective_model=None,
        ),
    )
    captured: list[dict[str, Any]] = []
    monkeypatch.setattr(
        runtime.background_tasks,
        "create_agent_task",
        lambda **kwargs: captured.append(kwargs) or SimpleNamespace(id="task-2"),
    )

    tool = AgentTool(runtime)
    params = AgentParams(
        description="resume explore",
        prompt="continue",
        subagent_type="explore",
        resume="a1234567",
    )
    launched = tool._launch_agent_task(
        params, notify_on_terminal=False, require_tool_call_context=False
    )
    assert launched.resumed is True
    assert launched.agent_id == "a1234567"
    assert captured[0]["resumed"] is True


# ---------------------------------------------------------------------------
# M042 — memory/__init__.py: JSON-string operation dict infers missing op
# ---------------------------------------------------------------------------


def test_m042_json_string_operation_infers_op() -> None:
    raw = {"operation": json.dumps({"content": "hello", "kind": "user", "scope": "persistent"})}
    parsed = MemoryParams.model_validate(raw)
    assert isinstance(parsed.operation, AddOp)
    assert parsed.operation.op == "add"
    assert parsed.operation.content == "hello"


def test_m042_json_string_operation_inference_matches_dict_branch() -> None:
    inner = {"content": "hello", "kind": "user"}
    normalized_json = MemoryParams.normalize_operation({"operation": json.dumps(inner)})
    normalized_dict = MemoryParams.normalize_operation({"operation": dict(inner)})
    assert normalized_json == normalized_dict
    assert normalized_json["operation"]["op"] == "add"


@pytest.mark.parametrize("non_dict_json", ["[1, 2]", "123", '"add"'])
def test_m042_non_dict_json_operation_still_rejected(non_dict_json: str) -> None:
    with pytest.raises(ValidationError):
        MemoryParams.model_validate({"operation": non_dict_json})


def test_m042_op_name_string_still_works() -> None:
    parsed = MemoryParams.model_validate({"operation": "list"})
    assert parsed.operation.op == "list"


# ---------------------------------------------------------------------------
# M043 — plan/enter.py: explicit target state avoids toggle race
# ---------------------------------------------------------------------------


class _FakeSoul:
    def __init__(self) -> None:
        self.plan_mode = False
        self.toggles = 0
        self.sets: list[bool] = []

    async def toggle_plan_mode(self) -> bool:
        self.toggles += 1
        self.plan_mode = not self.plan_mode
        return self.plan_mode

    async def set_plan_mode_from_manual(self, enabled: bool) -> bool:
        self.sets.append(enabled)
        self.plan_mode = enabled
        return self.plan_mode


def _bind_enter_for_soul(tool: EnterPlanMode, soul: _FakeSoul, tmp_path: Path) -> None:
    tool.bind(
        soul.toggle_plan_mode,
        lambda: tmp_path / "plan.md",
        lambda: soul.plan_mode,
    )


def _patch_question_wait(monkeypatch: pytest.MonkeyPatch, wait_side_effect: Any) -> None:
    wire_mock = MagicMock()
    monkeypatch.setattr("kimo_cli.tools.plan.enter.get_wire_or_none", lambda: wire_mock)
    monkeypatch.setattr("kimo_cli.tools.plan.enter.wire_send", lambda msg: None)
    tc = ToolCall(
        id="test-tc",
        function=ToolCall.FunctionBody(name="EnterPlanMode", arguments=None),
    )
    monkeypatch.setattr("kimo_cli.tools.plan.enter.get_current_tool_call_or_none", lambda: tc)
    monkeypatch.setattr(QuestionRequest, "wait", wait_side_effect)


@pytest.mark.asyncio
async def test_m043_yes_does_not_toggle_off_when_plan_mode_enabled_during_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    soul = _FakeSoul()

    async def manual_switch_during_wait(*_args: Any, **_kwargs: Any) -> dict[str, str]:
        # Simulate user manually switching plan mode ON via hotkey / RPC while
        # the confirmation dialog is still waiting.
        soul.plan_mode = True
        return {"q": "Yes"}

    _patch_question_wait(monkeypatch, manual_switch_during_wait)
    tool = EnterPlanMode()
    _bind_enter_for_soul(tool, soul, tmp_path)

    result = await tool(tool.params())

    assert not result.is_error
    assert soul.plan_mode is True
    assert soul.toggles == 0
    assert soul.sets == [True]


@pytest.mark.asyncio
async def test_m043_plain_toggle_fallback_skips_when_already_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = {"on": False, "toggles": 0}

    async def plain_toggle() -> bool:
        state["toggles"] += 1
        state["on"] = not state["on"]
        return state["on"]

    async def manual_switch_during_wait(*_args: Any, **_kwargs: Any) -> dict[str, str]:
        state["on"] = True
        return {"q": "Yes"}

    _patch_question_wait(monkeypatch, manual_switch_during_wait)
    tool = EnterPlanMode()
    tool.bind(plain_toggle, lambda: tmp_path / "plan.md", lambda: state["on"])

    result = await tool(tool.params())

    assert not result.is_error
    assert state["on"] is True
    assert state["toggles"] == 0


@pytest.mark.asyncio
async def test_m043_normal_yes_enables_plan_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    soul = _FakeSoul()
    _patch_question_wait(monkeypatch, AsyncMock(return_value={"q": "Yes"}))
    tool = EnterPlanMode()
    _bind_enter_for_soul(tool, soul, tmp_path)

    result = await tool(tool.params())

    assert not result.is_error
    assert soul.plan_mode is True


# ---------------------------------------------------------------------------
# C18 — plan/heroes.py: cache hit is not sole uniqueness criterion
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _clean_slug_cache() -> Any:
    _slug_cache.clear()
    yield
    _slug_cache.clear()


def test_c18_concurrent_sessions_never_share_slug_before_first_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("kimo_cli.tools.plan.heroes.PLANS_DIR", tmp_path)
    # Force deterministic identical draws so old code hands both sessions the
    # same slug because neither .md file exists on disk yet.
    monkeypatch.setattr("kimo_cli.tools.plan.heroes.secrets.choice", lambda pool: pool[0])

    slug_a = get_or_create_slug("session-a")
    slug_b = get_or_create_slug("session-b")

    assert slug_a != slug_b
    path_a = tmp_path / f"{slug_a}.md"
    path_a.write_text("plan A", encoding="utf-8")
    assert not (tmp_path / f"{slug_b}.md").exists()
    assert get_or_create_slug("session-a") == slug_a


def test_c18_cache_hit_rechecks_conflict_and_updates_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("kimo_cli.tools.plan.heroes.PLANS_DIR", tmp_path)
    seed_slug_cache("session-a", "shared-slug")
    seed_slug_cache("session-b", "shared-slug")

    resolved_b = get_or_create_slug("session-b")

    assert resolved_b != "shared-slug"
    assert _slug_cache["session-b"] == resolved_b
    assert _slug_cache["session-a"] == "shared-slug"


def test_c18_cache_hit_keeps_own_plan_file_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("kimo_cli.tools.plan.heroes.PLANS_DIR", tmp_path)
    first = get_or_create_slug("session-own")
    (tmp_path / f"{first}.md").write_text("# Plan", encoding="utf-8")
    assert get_or_create_slug("session-own") == first
