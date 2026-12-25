"""``ComputerObserve``: read the desktop, one window, or the app/window lists."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Literal, cast, override

from kosong.tooling import CallableTool2, ToolReturnValue
from pydantic import BaseModel, Field

from kimo_cli.soul.agent import Runtime
from kimo_cli.tools import SkipThisTool
from kimo_cli.tools.utils import load_desc

from . import shared

MAX_IDENTICAL_FRAMES = 4
"""How many identical reads in a row may omit the screenshot.

Compaction and the image-stripping self-heal can remove the earlier image from
context, and then "identical to #N" points at a frame the model can no longer
see. After this many repeats the frame is sent again, so a stale cache can only
blind the model for a bounded number of reads. The value trades that recovery
window against token savings: the immediate re-read is always free, which is
where most of the win is.
"""


class Params(BaseModel):
    action: Literal["window", "desktop", "apps", "windows", "status"] = Field(
        default="window",
        description=(
            "window: one window's accessibility tree (+ screenshot). desktop: whole screen. "
            "apps: running/installed apps. windows: window list. "
            "status: permission + driver health."
        ),
    )
    app: str | None = Field(
        default=None,
        description="App name or bundle id, e.g. 'Calculator' / 'com.apple.calculator'.",
    )
    pid: int | None = Field(default=None, description="Target process id (alternative to app).")
    window_id: int | None = Field(
        default=None,
        description="Window id from action='windows'. Pass it to keep reading the same window.",
    )
    query: str | None = Field(
        default=None,
        description="Substring filter on the accessibility tree; keeps big windows small.",
    )
    since: str | None = Field(
        default=None,
        description="A snapshot_id from an earlier read; only the changes are returned.",
    )
    screenshot: bool = Field(
        default=True, description="Include a screenshot (needs Screen Recording permission)."
    )
    max_image_dimension: int | None = Field(
        default=None,
        description="Long-edge pixel cap for the screenshot (default from config, 768).",
    )
    zoom: list[float] | None = Field(
        default=None,
        description="[x1, y1, x2, y2] window-local crop returned instead of the whole window.",
    )
    max_elements: int | None = Field(default=None, description="Cap the number of tree rows.")


class ComputerObserve(CallableTool2[Params]):
    name: str = "ComputerObserve"
    params: type[Params] = Params

    def __init__(self, runtime: Runtime) -> None:
        settings = shared.settings(runtime)
        if not settings.enabled or not shared.is_available():
            raise SkipThisTool()
        # ``ModelCapability`` is a Literal alias; the tool layer speaks plain strings.
        capabilities = (
            cast("set[str]", set(runtime.llm.capabilities)) if runtime.llm else set[str]()
        )
        super().__init__(description=load_desc(Path(__file__).parent / "observe.md"))
        self._capabilities = capabilities
        self._max_dim = settings.max_image_dimension
        # Frame identity per target: the driver returns no frame id, so the only
        # cheap way to tell "nothing moved" is the encoded bytes. A repeat costs a
        # whole image of context and lets the model re-decide on a frame it has
        # already seen, so a repeat is reported as text instead (freefall's frame
        # gate; pixel diffing would need the raw frame, which the driver does not
        # hand back).
        self._frames: dict[str, tuple[int, bytes, int]] = {}
        self._frame_seq = 0

    def _with_frame(self, key: str, text: str, images: list[Any] | None) -> tuple[str, list[Any]]:
        """Tag the frame with a sequence number, and drop it when unchanged.

        The driver hands back ``ImageContent`` objects, not bytes, so the compare
        goes through ``shared._image_bytes``; an image we cannot decode is never
        suppressed (a duplicate is better than a blind model).

        Suppression is capped: compaction and the image-stripping self-heal can
        drop the earlier image from the model's context, and "identical to #N"
        would then point at a frame it can no longer see. After
        ``MAX_IDENTICAL_FRAMES`` repeats the screenshot is sent again.
        """
        self._frame_seq += 1
        frames = list(images or [])
        if not frames:
            return text, []
        payload = shared._image_bytes(frames[0])
        if payload is None:
            # Cannot compare this frame, so nothing may be compared against the
            # one cached for this key either: the model's last frame is this
            # undecodable one, and an old digest would suppress the *previous*
            # picture as "identical" when it is not what was last sent.
            self._frames.pop(key, None)
            return text, frames
        digest = hashlib.blake2b(payload, digest_size=16).digest()
        previous = self._frames.get(key)
        if previous is not None and previous[1] == digest and previous[2] < MAX_IDENTICAL_FRAMES:
            self._frames[key] = (previous[0], digest, previous[2] + 1)
            return (
                f"{text}\n[frame #{self._frame_seq}: identical to #{previous[0]}, "
                "screenshot not resent — act on what you already saw, or read again "
                "after the screen changes]",
                [],
            )
        self._frames[key] = (self._frame_seq, digest, 0)
        return f"{text}\n[frame #{self._frame_seq}]", frames

    async def _resolve_window(self, params: Params) -> tuple[int, int] | ToolReturnValue:
        """Pick the pid/window_id to read, or return a tool error listing candidates."""
        if params.pid is not None and params.window_id is not None:
            # This short circuit used to skip the own-window filter entirely, so a
            # pid/window pair copied from ``action='windows'`` could read our own UI.
            if params.pid in shared.own_pids():
                return shared.fail(
                    f"pid={params.pid} 属于 OpenKimo 自己的窗口，不能读取。"
                    "请从 action='windows' 的列表里换一个其它应用的窗口。",
                    brief="Own window",
                )
            return params.pid, params.window_id

        args: dict[str, Any] = {}
        if params.pid is not None:
            args["pid"] = params.pid
        if params.app is not None:
            args["app"] = params.app
        if not args and params.window_id is None:
            return shared.fail(
                "请提供 app、pid 或 window_id 之一（先 action='windows' 看候选）。",
                brief="Missing target",
            )
        result = await shared.call("list_windows", args)
        if err := shared.check_result(result, what="list_windows"):
            return err
        data = shared.structured(result) or {}
        raw_windows = list(data.get("windows") or [])
        # Never resolve to one of OpenKimo's own windows: the model would drive
        # its own UI, and can close the session it is working in. The unfiltered
        # list is kept so an explicit id can be reported as "ours" instead of
        # "closed" (that sent the model back to the same list).
        all_windows = [w for w in raw_windows if not shared.is_own_window(w)]
        windows = [w for w in all_windows if int(w.get("layer") or 0) == 0]
        if params.window_id is not None:
            # Match against the unfiltered list: ``action='windows'`` returns the
            # driver's list as-is, so an id the model just copied from there can
            # belong to a non-zero-layer window. Reporting it as "closed" sent
            # the model back to the same list to pick the same id again.
            picked = [w for w in all_windows if int(w.get("window_id") or 0) == params.window_id]
            if not picked:
                # An explicit id that no longer exists must not degrade into
                # "some other window of that app": the caller believes it read
                # the window it asked for.
                if any(int(w.get("window_id") or 0) == params.window_id for w in raw_windows):
                    return shared.fail(
                        f"window_id={params.window_id} 属于 OpenKimo 自己的窗口，不能读取。"
                        "请从 action='windows' 的列表里换一个其它应用的窗口。",
                        brief="Own window",
                    )
                return shared.fail(
                    f"没有找到 window_id={params.window_id} 的窗口（可能已关闭或被重新创建），"
                    "请先 action='windows' 重新选择。",
                    brief="Window not found",
                )
            windows = picked
        on_screen = [w for w in windows if w.get("is_on_screen")]
        pool = on_screen or windows
        if len(pool) == 1:
            return int(pool[0]["pid"]), int(pool[0]["window_id"])
        if not pool:
            return shared.fail(
                f"没有找到 {params.app or params.pid} 的窗口（可能未启动或已最小化到 Dock）。",
                brief="No window",
            )
        rows = "\n".join(
            f"- window_id={w.get('window_id')} pid={w.get('pid')} {w.get('app_name')} "
            f"title={w.get('title')!r} bounds={w.get('bounds')} on_screen={w.get('is_on_screen')}"
            for w in pool[:20]
        )
        return shared.fail(
            f"匹配到 {len(pool)} 个窗口，请用 window_id 指定一个：\n{rows}",
            brief="Multiple windows",
        )

    @override
    async def __call__(self, params: Params) -> ToolReturnValue:
        try:
            match params.action:
                case "apps":
                    result = await shared.call("list_apps", {})
                    if err := shared.check_result(result, what="list_apps"):
                        return err
                    text = shared.clip_tree(shared.result_text(result))
                    return shared.ok(
                        text=text,
                        message=f"listed apps ({len(text)} chars)",
                        capabilities=self._capabilities,
                        brief="Listed apps",
                    )

                case "windows":
                    args: dict[str, Any] = {}
                    if params.pid is not None:
                        args["pid"] = params.pid
                    if params.app is not None:
                        args["app"] = params.app
                    result = await shared.call("list_windows", args)
                    if err := shared.check_result(result, what="list_windows"):
                        return err
                    text = shared.clip_tree(shared.result_text(result))
                    data = shared.structured(result) or {}
                    own = sum(1 for w in (data.get("windows") or []) if shared.is_own_window(w))
                    if own:
                        text += f"\n（其中 {own} 个是 OpenKimo 自己的窗口：不要操作它们）"
                    return shared.ok(
                        text=text,
                        message=f"listed windows ({len(text)} chars)",
                        capabilities=self._capabilities,
                        brief="Listed windows",
                    )

                case "status":
                    status = await shared.permission_status()
                    granted = bool(status.get("accessibility")) and bool(
                        status.get("screen_recording")
                    )
                    text = json.dumps(status, ensure_ascii=False, indent=1)
                    if not granted:
                        text += "\n\n" + shared.PERMISSION_HELP
                    return shared.ok(
                        text=text,
                        message="computer-use permission status",
                        capabilities=self._capabilities,
                        brief="Permission status",
                    )

                case "desktop":
                    # The pinned driver's get_desktop_state takes no
                    # include_screenshot (GetDesktopStateInput = session,
                    # screenshot_out_file, max_image_dimension), so the capture
                    # always happens; dropping the images is all this tool can do.
                    args = {"max_image_dimension": params.max_image_dimension or self._max_dim}
                    result = await shared.call("get_desktop_state", args)
                    if err := shared.check_result(result, what="get_desktop_state"):
                        return err
                    text = shared.clip_tree(shared.result_text(result))
                    images = (
                        list(getattr(result, "images", None) or []) if params.screenshot else []
                    )
                    text, images = self._with_frame("desktop", text, images)
                    return shared.ok(
                        text=text,
                        message="captured the desktop",
                        images=images,
                        capabilities=self._capabilities,
                        max_dim=params.max_image_dimension or self._max_dim,
                        brief="Desktop captured",
                    )

                case _:
                    return await self._window(params)
        except Exception as e:  # pragma: no cover - defensive
            return shared.fail(f"观察失败：{e}")

    async def _window(self, params: Params) -> ToolReturnValue:
        resolved = await self._resolve_window(params)
        if isinstance(resolved, ToolReturnValue):
            return resolved
        pid, window_id = resolved

        if params.zoom:
            if len(params.zoom) != 4:
                return shared.fail("zoom 需要 4 个数：[x1, y1, x2, y2]", brief="Bad zoom")
            x1, y1, x2, y2 = params.zoom
            result = await shared.call(
                "zoom",
                {"pid": pid, "window_id": window_id, "x1": x1, "y1": y1, "x2": x2, "y2": y2},
            )
            if err := shared.check_result(result, what="zoom"):
                return err
            text, images = self._with_frame(
                f"zoom:{pid}:{window_id}:{x1},{y1},{x2},{y2}",
                shared.result_text(result),
                list(getattr(result, "images", None) or []) if params.screenshot else [],
            )
            return shared.ok(
                text=text,
                message=f"zoomed window {window_id}",
                images=images,
                capabilities=self._capabilities,
                max_dim=params.max_image_dimension or self._max_dim,
                brief="Zoomed",
            )

        args: dict[str, Any] = {
            "pid": pid,
            "window_id": window_id,
            "include_accessibility_tree": True,
            "include_screenshot": params.screenshot,
            "screenshot_format": "jpeg",
            "max_image_dimension": params.max_image_dimension or self._max_dim,
        }
        if params.query:
            args["query"] = params.query
        if params.since:
            args["since"] = params.since
        if params.max_elements:
            args["max_elements"] = params.max_elements

        result = await shared.call("get_window_state", args)
        if err := shared.check_result(result, what="get_window_state"):
            return err
        text = shared.clip_tree(shared.mask_secure_rows(shared.result_text(result)))
        header = text.split("\n", 1)[0] if text else ""
        if "elements=0" in header:
            text += (
                "\n\n注意：该窗口没有可读元素。最常见原因是 OpenKimo 没有「辅助功能」权限——"
                "先用 action='status' 确认；未授权时只能截图，无法点击/输入。"
            )
        text, images = self._with_frame(
            f"window:{pid}:{window_id}", text, list(getattr(result, "images", None) or [])
        )
        return shared.ok(
            text=text,
            message=f"read window {window_id} ({len(text)} chars)",
            images=images,
            capabilities=self._capabilities,
            max_dim=params.max_image_dimension or self._max_dim,
            brief=f"Observed window {window_id}",
        )
