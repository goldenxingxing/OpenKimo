"""``ComputerAct``: drive the UI with a batch of actions (and verify the effect)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Literal, cast, override

from kosong.tooling import CallableTool2, ToolReturnValue
from pydantic import BaseModel, Field, model_validator

from kimo_cli.soul.agent import Runtime
from kimo_cli.soul.approval import Approval
from kimo_cli.tools import SkipThisTool
from kimo_cli.tools.display import ShellDisplayBlock
from kimo_cli.tools.utils import load_desc

from . import shared


class Params(BaseModel):
    steps: list[dict[str, Any]] | None = Field(
        default=None,
        description=(
            "Ordered actions for one run_steps batch: each {tool, args} where tool is one of "
            "click, double_click, right_click, set_value, type_text, press_key, hotkey, scroll, "
            "drag, move_cursor. Name the element with role+name (optionally nth) instead of an "
            "element_token whenever possible; add expect to assert the effect."
        ),
    )
    script: str | None = Field(
        default=None,
        description="Alternatively, a JavaScript body run once with run_script (loops, branches).",
    )
    observe: bool = Field(
        default=True,
        description="Read the target window again in the same call and return it with the result.",
    )
    delivery_mode: Literal["background", "foreground"] | None = Field(
        default=None,
        description=(
            "Steps only (ignored with script). background never moves the pointer or focus; "
            "foreground activates the window. Omit to use the [computer] delivery_mode "
            "setting (default background)."
        ),
    )
    foreground_fallback: bool = Field(
        default=False,
        description=(
            "Steps only (ignored with script). Retry once in foreground when the app ignores "
            "background input (Electron)."
        ),
    )
    delay_ms: int | None = Field(default=None, description="Pause between steps, 0-2000 ms.")
    app: str | None = Field(default=None, description="Default app for steps that name no window.")
    pid: int | None = Field(default=None, description="Default pid for steps that name no window.")
    window_id: int | None = Field(
        default=None, description="Default window id for steps that name no window."
    )
    max_image_dimension: int | None = Field(
        default=None, description="Long-edge cap for the observation screenshot."
    )
    timeout_ms: int | None = Field(
        default=None, description="Wall-clock limit for script mode, 100-120000 ms."
    )

    @model_validator(mode="after")
    def _one_of(self) -> Params:
        if bool(self.steps) == bool(self.script):
            raise ValueError("steps 与 script 必须二选一")
        return self


class ComputerAct(CallableTool2[Params]):
    name: str = "ComputerAct"
    params: type[Params] = Params

    def __init__(self, runtime: Runtime, approval: Approval) -> None:
        settings = shared.settings(runtime)
        if not settings.enabled or not shared.is_available():
            raise SkipThisTool()
        # ``ModelCapability`` is a Literal alias; the tool layer speaks plain strings.
        capabilities = (
            cast("set[str]", set(runtime.llm.capabilities)) if runtime.llm else set[str]()
        )
        super().__init__(description=load_desc(Path(__file__).parent / "act.md"))
        self._approval = approval
        self._capabilities = capabilities
        self._max_dim = settings.max_image_dimension
        self._require_approval = settings.require_approval
        self._delivery_mode = settings.delivery_mode

    async def _maybe_approve(self, params: Params) -> ToolReturnValue | None:
        if not self._require_approval:
            return None
        summary = (
            shared.describe_steps(params.steps)
            if params.steps
            else f"run_script: {(params.script or '')[:120]}"
        )
        # The summary is a label only: the approval must show everything that runs.
        display = (
            [
                ShellDisplayBlock(
                    language="json",
                    command=json.dumps(params.steps, ensure_ascii=False, indent=2),
                )
            ]
            if params.steps
            else [ShellDisplayBlock(language="javascript", command=params.script or "")]
        )
        result = await self._approval.request(
            self.name, "computer use", f"操作电脑：{summary}", display=display
        )
        if not result:
            return result.rejection_error()
        return None

    @override
    async def __call__(self, params: Params) -> ToolReturnValue:
        if params.script and (params.delivery_mode is not None or params.foreground_fallback):
            return shared.fail(
                "delivery_mode 与 foreground_fallback 仅对 steps 生效，script 模式不支持"
            )
        if err := await self._maybe_approve(params):
            return err
        try:
            if params.script:
                args: dict[str, Any] = {"script": params.script}
                if params.timeout_ms:
                    args["timeout_ms"] = params.timeout_ms
                result = await shared.call("run_script", args)
                summary = f"run_script ({len(params.script)} chars)"
            else:
                steps = list(params.steps or [])
                delivery_mode = params.delivery_mode or self._delivery_mode
                args = {"steps": steps, "delivery_mode": delivery_mode}
                if params.app:
                    args["app"] = params.app
                if params.pid is not None:
                    args["pid"] = params.pid
                if params.window_id is not None:
                    args["window_id"] = params.window_id
                if params.foreground_fallback:
                    args["foreground_fallback"] = True
                if params.delay_ms is not None:
                    args["delay_ms"] = params.delay_ms
                if params.observe:
                    args["observe"] = {
                        "include_screenshot": True,
                        "max_image_dimension": params.max_image_dimension or self._max_dim,
                    }
                result = await shared.call("run_steps", args)
                summary = shared.describe_steps(steps)
        except Exception as e:  # pragma: no cover - defensive
            return shared.fail(f"执行失败：{e}")

        # Never hand secure-field values to the model; the driver may not mask them.
        text = shared.clip_tree(shared.mask_secure_rows(shared.result_text(result)))
        head = f"操作：{summary}\n\n"
        if getattr(result, "is_error", False):
            return shared.fail(head + text, brief="Computer action failed", output=head + text)
        return shared.ok(
            text=head + text,
            message=f"computer act: {summary}",
            images=list(getattr(result, "images", None) or []),
            capabilities=self._capabilities,
            max_dim=params.max_image_dimension or self._max_dim,
            brief=summary[:80],
        )
