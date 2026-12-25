"""``ComputerApp``: app/window lifecycle, virtual display, menus, clipboard."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal, cast, override

from kosong.tooling import CallableTool2, ToolReturnValue
from pydantic import BaseModel, Field

from kimo_cli.soul.agent import Runtime
from kimo_cli.soul.approval import Approval
from kimo_cli.tools import SkipThisTool
from kimo_cli.tools.utils import load_desc

from . import shared

Action = Literal[
    "launch",
    "kill",
    "front",
    "frame",
    "display",
    "menu",
    "clipboard_read",
    "clipboard_write",
]


class Params(BaseModel):
    action: Action = Field(
        description=(
            "launch: start an app. kill: quit it. front: raise a window. frame: move/resize a "
            "window. display: create/list/remove an agent virtual display. menu: invoke a menu "
            "item by path. clipboard_read / clipboard_write: text clipboard."
        )
    )
    app: str | None = Field(default=None, description="App name for launch, e.g. 'Calculator'.")
    bundle_id: str | None = Field(
        default=None, description="Bundle id for launch, e.g. 'com.apple.calculator'."
    )
    pid: int | None = Field(default=None, description="Target pid for kill/front/frame/menu.")
    window_id: int | None = Field(default=None, description="Target window for front/frame/menu.")
    x: float | None = Field(default=None, description="Window origin x (frame).")
    y: float | None = Field(default=None, description="Window origin y (frame).")
    width: float | None = Field(default=None, description="Window width (frame) or display width.")
    height: float | None = Field(
        default=None, description="Window height (frame) or display height."
    )
    display_action: Literal["create", "list", "remove"] | None = Field(
        default=None, description="For action='display': what to do (default create)."
    )
    display_id: int | None = Field(
        default=None, description="For action='display', remove: its id."
    )
    name: str | None = Field(default=None, description="Display name (display) or text label.")
    path: list[str] | None = Field(
        default=None, description="Menu path for action='menu', e.g. ['File', 'Save']."
    )
    text: str | None = Field(default=None, description="Text for clipboard_write.")


class ComputerApp(CallableTool2[Params]):
    name: str = "ComputerApp"
    params: type[Params] = Params

    def __init__(self, runtime: Runtime, approval: Approval) -> None:
        settings = shared.settings(runtime)
        if not settings.enabled or not shared.is_available():
            raise SkipThisTool()
        # ``ModelCapability`` is a Literal alias; the tool layer speaks plain strings.
        capabilities = (
            cast("set[str]", set(runtime.llm.capabilities)) if runtime.llm else set[str]()
        )
        super().__init__(description=load_desc(Path(__file__).parent / "app.md"))
        self._approval = approval
        self._capabilities = capabilities
        self._max_dim = settings.max_image_dimension
        self._require_approval = settings.require_approval

    def _args(self, params: Params) -> dict[str, Any] | ToolReturnValue:
        # Driving OpenKimo's own process can close the very session the agent runs in.
        # ComputerObserve refuses own windows; the pid-targeted actions here must too.
        if params.pid is not None and params.pid in shared.own_pids():
            return shared.fail(
                f"{params.action} 不能作用于 OpenKimo 自身进程（pid={params.pid}）",
                brief="Own process",
            )
        match params.action:
            case "launch":
                if not params.app and not params.bundle_id:
                    return shared.fail("launch 需要 app 或 bundle_id", brief="Missing app")
                args: dict[str, Any] = {}
                if params.app:
                    args["name"] = params.app
                if params.bundle_id:
                    args["bundle_id"] = params.bundle_id
                return args
            case "kill":
                if params.pid is None:
                    return shared.fail("kill 需要 pid", brief="Missing pid")
                return {"pid": params.pid}
            case "front":
                if params.pid is None:
                    return shared.fail("front 需要 pid", brief="Missing pid")
                args = {"pid": params.pid}
                if params.window_id is not None:
                    args["window_id"] = params.window_id
                return args
            case "frame":
                if None in (
                    params.pid,
                    params.window_id,
                    params.x,
                    params.y,
                    params.width,
                    params.height,
                ):
                    return shared.fail(
                        "frame 需要 pid、window_id、x、y、width、height", brief="Missing frame args"
                    )
                return {
                    "pid": params.pid,
                    "window_id": params.window_id,
                    "x": params.x,
                    "y": params.y,
                    "width": params.width,
                    "height": params.height,
                }
            case "display":
                if (params.display_action or "create") == "remove" and params.display_id is None:
                    return shared.fail("display remove 需要 display_id", brief="Missing display_id")
                args = {"action": params.display_action or "create"}
                if params.width is not None:
                    args["width"] = params.width
                if params.height is not None:
                    args["height"] = params.height
                if params.name:
                    args["name"] = params.name
                if params.display_id is not None:
                    args["display_id"] = params.display_id
                return args
            case "menu":
                if params.pid is None or params.window_id is None or not params.path:
                    return shared.fail(
                        'menu 需要 pid、window_id、path（如 ["File", "Save"]）',
                        brief="Missing menu args",
                    )
                return {"pid": params.pid, "window_id": params.window_id, "path": params.path}
            case "clipboard_read":
                return {"include_text": True}
            case _:
                if params.text is None:
                    return shared.fail("clipboard_write 需要 text", brief="Missing text")
                return {"text": params.text}

    @override
    async def __call__(self, params: Params) -> ToolReturnValue:
        args = self._args(params)
        if isinstance(args, ToolReturnValue):
            return args

        if self._require_approval:
            target = params.app or params.pid or params.name or ""
            result = await self._approval.request(
                self.name, "computer use", f"操作电脑（{params.action}）：{target}"
            )
            if not result:
                return result.rejection_error()

        tool = {
            "launch": "launch_app",
            "kill": "kill_app",
            "front": "bring_to_front",
            "frame": "set_window_frame",
            "display": "agent_display",
            "menu": "invoke_menu",
            "clipboard_read": "clipboard_read",
            "clipboard_write": "clipboard_write",
        }[params.action]

        try:
            result = await shared.call(tool, args)
        except Exception as e:  # pragma: no cover - defensive
            return shared.fail(f"{params.action} 失败：{e}")
        if err := shared.check_result(result, what=params.action):
            return err
        text = shared.clip_tree(shared.result_text(result))
        return shared.ok(
            text=text,
            message=f"computer {params.action} ok",
            images=list(getattr(result, "images", None) or []),
            capabilities=self._capabilities,
            max_dim=self._max_dim,
            brief=f"{params.action} ok",
        )
