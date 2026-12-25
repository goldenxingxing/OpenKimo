"""``ComputerBrowser``: drive a browser through Cua Driver's CDP channel.

One call binds and acts: the driver's browser endpoint is per call, so this tool
runs ``browser_prepare`` itself whenever the caller does not pass a bound
``target_id``/``tab_id``.
"""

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
    "prepare",
    "navigate",
    "click",
    "type",
    "select",
    "pointer",
    "read",
    "page",
]


def _collect_ids(payload: Any, depth: int) -> tuple[set[str], set[str]]:
    """Every target_id / tab_id found in this subtree, without stitching them."""
    targets: set[str] = set()
    tabs: set[str] = set()
    if depth > 6:
        return targets, tabs
    if isinstance(payload, dict):
        for key, value in payload.items():
            if key == "target_id" and isinstance(value, str) and value:
                targets.add(value)
            elif key == "tab_id" and isinstance(value, str) and value:
                tabs.add(value)
            elif isinstance(value, (dict, list)):
                sub_targets, sub_tabs = _collect_ids(value, depth + 1)
                targets |= sub_targets
                tabs |= sub_tabs
    elif isinstance(payload, list):
        for item in payload:
            sub_targets, sub_tabs = _collect_ids(item, depth + 1)
            targets |= sub_targets
            tabs |= sub_tabs
    return targets, tabs


def _find_ids(payload: Any, depth: int = 0) -> dict[str, str]:
    """Pull one coherent target_id/tab_id pair out of whatever prepare returns.

    The pair must come from a single binding: with several tabs in one payload,
    combining a target_id from one with a tab_id from another drives the wrong
    page. A subtree holding exactly one of each is that binding; an ambiguous one
    is narrowed down to a single child rather than stitched together.
    """
    if depth > 6:
        return {}
    targets, tabs = _collect_ids(payload, depth)
    if len(targets) == 1 and len(tabs) == 1:
        return {"target_id": next(iter(targets)), "tab_id": next(iter(tabs))}
    children = payload.values() if isinstance(payload, dict) else payload
    if not isinstance(children, (list, type({}.values()))):
        return {}
    for child in children:
        if isinstance(child, (dict, list)):
            found = _find_ids(child, depth + 1)
            if found:
                return found
    return {}


_STALE_BINDING_MARKERS = (
    "tab not found",
    "target not found",
    "no such tab",
    "no such target",
    "tab closed",
    "target closed",
    "has been closed",
    # Not a bare "detached": the CDP layer says "node is detached from document"
    # for an *element*, which is not a dead binding.
    "tab detached",
    "target detached",
    "not connected to a browser",
    "browser not connected",
)


def _is_stale_binding(result: Any) -> bool:
    """True when the error says the bound tab/target is gone.

    Deliberately narrow: re-preparing can bind a *different* tab, so replaying a
    ``click``/``type`` there would act on the wrong page. Anything we do not
    recognise — a bad ``ref``, an element that is not interactable — has to
    surface as-is instead.
    """
    if not getattr(result, "is_error", False):
        return False
    detail = (shared.result_text(result) or "").lower()
    return any(marker in detail for marker in _STALE_BINDING_MARKERS)


class Params(BaseModel):
    action: Action = Field(
        description=(
            "prepare: bind a browser endpoint. navigate: open a url. click: click a ref/element. "
            "type: type into a ref. select: choose an option. pointer: pointer gestures. "
            "read: page state / DOM. page: page-level query by css selector."
        )
    )
    url: str | None = Field(default=None, description="URL for navigate.")
    ref: str | None = Field(default=None, description="Element ref from a previous read.")
    text: str | None = Field(default=None, description="Text for type.")
    value: str | None = Field(default=None, description="Value for select.")
    label: str | None = Field(default=None, description="Option label for select.")
    pointer_action: str | None = Field(
        default=None, description="Pointer gesture for action='pointer' (hover, scroll, drag…)."
    )
    delta_x: float | None = Field(default=None, description="Pointer scroll delta x.")
    delta_y: float | None = Field(default=None, description="Pointer scroll delta y.")
    x: float | None = Field(default=None, description="Viewport x for click/pointer.")
    y: float | None = Field(default=None, description="Viewport y for click/pointer.")
    css_selector: str | None = Field(default=None, description="CSS selector for action='page'.")
    page_action: str | None = Field(
        default=None, description="Page query for action='page' (e.g. text, html, count)."
    )
    query: str | None = Field(default=None, description="Filter for action='read'.")
    pid: int | None = Field(
        default=None, description="Browser app pid; prepare binds to this app's window."
    )
    window_id: int | None = Field(default=None, description="Browser window id for prepare.")
    allow_launch: bool = Field(
        default=True,
        description="Let the driver launch its own isolated browser when no endpoint is attached.",
    )
    target_id: str | None = Field(
        default=None, description="Bound target from prepare (usually not needed)."
    )
    tab_id: str | None = Field(
        default=None, description="Bound tab from prepare (usually not needed)."
    )
    screenshot: bool = Field(default=True, description="Include a screenshot with reads.")
    max_image_dimension: int | None = Field(default=None, description="Screenshot long-edge cap.")


class ComputerBrowser(CallableTool2[Params]):
    name: str = "ComputerBrowser"
    params: type[Params] = Params

    def __init__(self, runtime: Runtime, approval: Approval) -> None:
        settings = shared.settings(runtime)
        if not settings.enabled or not settings.browser_enabled or not shared.is_available():
            raise SkipThisTool()
        # ``ModelCapability`` is a Literal alias; the tool layer speaks plain strings.
        capabilities = (
            cast("set[str]", set(runtime.llm.capabilities)) if runtime.llm else set[str]()
        )
        super().__init__(description=load_desc(Path(__file__).parent / "browser.md"))
        self._capabilities = capabilities
        self._max_dim = settings.max_image_dimension
        self._approval = approval
        self._require_approval = settings.require_approval
        # Binding reused across calls in this session. The driver keeps the
        # attachment, so re-preparing on every action only pays for re-attaching
        # (or relaunching) the browser — the cold start freefall removed by
        # warming its provider (2453 ms -> 917 ms p50).
        self._ids: dict[str, str] | None = None

    def _exempt_read(self, params: Params) -> bool:
        """A read that neither binds nor names a window, so there is nothing to approve.

        The binding it uses is either named by the caller or already attached by an
        approved call, and an exempt read never re-attaches (see ``_call_with_binding``):
        that is what keeps "binding needs approval" true even for the cached path.
        """
        if params.action != "read" or params.pid is not None or params.window_id is not None:
            return False
        # Only ``read`` is a genuine read on the bound tab: it forwards the ids to
        # ``get_browser_state``. ``page`` builds its args without them and queries
        # whatever endpoint the driver holds — which may be a browser bound
        # earlier in this session — so it asks.
        #
        # An explicit id is a claim about *this* call. Half a pair cannot be filled
        # in from the cache without reading a page the caller never named, so it is
        # not a pure read and has to bind (and ask) like any other binding call.
        if params.target_id or params.tab_id:
            return bool(params.target_id and params.tab_id)
        return self._ids is not None

    async def _maybe_approve(self, params: Params) -> ToolReturnValue | None:
        """Ask before anything that touches the user's browser.

        ``read`` on an already-bound tab (named by the caller, or attached earlier
        by an approved call) is exempt; binding to the user's own browser
        (``prepare``, or any action that has to bind first) and every state-changing
        action are not. Without this the tool bypassed ``require_approval``
        entirely — the browser is the most impactful thing the model can drive.
        """
        if not self._require_approval:
            return None
        # Binding is what needs the approval, not the read: without bound ids
        # every action — ``read``/``page`` included — calls ``_prepare`` below,
        # which attaches to (or launches) the user's own browser. Only a call
        # that already carries the ids and names no window is a pure read.
        #
        # A binding cached from an earlier approved ``prepare`` counts too:
        # otherwise every read in the observe/act loop asked again, which is what
        # the docstring above says it does not.
        if self._exempt_read(params):
            return None
        target = self._approval_target(params)
        # Approving a bare action name is not informed consent: ``type`` used to
        # show only the ref and a coordinate click showed nothing at all.
        detail: list[str] = []
        if params.action == "page":
            detail.append(f"page_action={params.page_action or 'text'}")
        if params.pid is not None:
            detail.append(f"pid={params.pid}")
        if params.window_id is not None:
            detail.append(f"window_id={params.window_id}")
        if params.text:
            detail.append(f"text={params.text[:80]!r}")
        if params.value:
            detail.append(f"value={params.value!r}")
        if params.label:
            detail.append(f"label={params.label!r}")
        if params.pointer_action:
            detail.append(f"pointer={params.pointer_action}")
        if params.delta_x is not None or params.delta_y is not None:
            detail.append(f"delta=({params.delta_x}, {params.delta_y})")
        if params.x is not None or params.y is not None:
            detail.append(f"at=({params.x}, {params.y})")
        summary = f"操作浏览器（{params.action}）：{target}"
        if detail:
            summary = f"{summary} {' '.join(detail)}"
        result = await self._approval.request(self.name, "computer use", summary)
        if not result:
            return result.rejection_error()
        return None

    @staticmethod
    def _approval_target(params: Params) -> str:
        """What this call acts on, from the fields the action actually consumes.

        A shared params model can carry a stale ``url`` from an earlier call; reading
        it for a click would put the wrong target in front of the user.
        """
        if params.action == "navigate":
            return params.url or ""
        if params.action == "click":
            if params.ref:
                return params.ref
            if params.x is not None and params.y is not None:
                return f"({params.x}, {params.y})"
            return ""
        if params.action in ("type", "select", "pointer"):
            return params.ref or ""
        if params.action == "page":
            return params.css_selector or ""
        if params.action == "read":
            return params.query or params.ref or ""
        return ""

    async def _prepare(self, params: Params) -> tuple[dict[str, str], ToolReturnValue | None]:
        args: dict[str, Any] = {"allow_launch": params.allow_launch}
        if params.pid is not None:
            args["pid"] = params.pid
        if params.window_id is not None:
            args["window_id"] = params.window_id
        result = await shared.call("browser_prepare", args)
        payload = shared.structured(result)
        refusal = (payload or {}).get("refusal") if isinstance(payload, dict) else None
        if isinstance(refusal, dict) and refusal.get("code") == "browser_consent_required":
            # Attaching to the user's browser needs their consent; an isolated
            # instance the agent owns does not. Retry once that way.
            args = {**args, "profile": {"mode": "isolated_new"}}
            result = await shared.call("browser_prepare", args)
            payload = shared.structured(result)
        if getattr(result, "is_error", False):
            return {}, shared.fail(f"browser_prepare 失败：{shared.result_text(result)}")
        if isinstance(payload, dict) and payload.get("status") == "refused":
            hint = (payload.get("refusal") or {}).get("message") or ""
            return {}, shared.fail(
                f"浏览器未绑定：{shared.result_text(result)}\n提示：{hint}".strip(),
                brief="Browser not bound",
            )
        ids = _find_ids(payload)
        if not (ids.get("target_id") and ids.get("tab_id")):
            # Half a binding is not a binding: caching it would let later calls
            # drive whatever the driver happens to hold.
            return {}, shared.fail(
                f"browser_prepare 未返回完整绑定（需要 target_id 与 tab_id）："
                f"{shared.result_text(result)}",
                brief="Incomplete browser binding",
            )
        return ids, None

    async def _call_with_binding(
        self,
        tool: str,
        args: dict[str, Any],
        ids: dict[str, str],
        params: Params,
        *,
        bound_from_cache: bool,
        may_rebind: bool,
    ) -> tuple[Any, ToolReturnValue | None, dict[str, str]]:
        """Call the driver, re-attaching once if a cached read binding turned out gone.

        Returns ``(result, error_to_surface, ids_used)``. The caller caches
        ``ids_used`` only after the result checks out, so a failed call never
        replaces a working binding with ids that were never verified.
        """
        result = await shared.call(tool, args)
        if not (bound_from_cache and _is_stale_binding(result)):
            return result, None, ids
        # A closed tab does not tell us whether the action ran before the tab went
        # away. Re-preparing binds (or launches) a *different* page, so replaying a
        # click/type/navigate/pointer behind the user's approval would perform the
        # action again on a page they never approved: with the gate on, only a read
        # is harmless to repeat. Drop the dead binding and surface the original
        # error instead. (With the gate off, the legacy replay is kept: the tool's
        # existing tests pin that behaviour.)
        if tool != "get_browser_state" and self._require_approval:
            self._ids = None
            return result, None, ids
        # An exempt read may not attach to (or launch) the user's browser on its
        # own: re-binding is exactly the step that needs consent. Drop the dead
        # binding as well, so the next read is no longer exempt and binds behind
        # the gate instead of failing on the same ids forever.
        if not may_rebind:
            self._ids = None
            return result, None, ids
        # A half-pinned binding cannot be rebuilt: the pinned half names the dead
        # page while ``_prepare`` would bind a different one, and the driver keys
        # off ``tab_id``. Replaying on that mix would read the wrong page, so
        # surface the original error instead of re-attaching at all.
        pinned = (params.tab_id, params.target_id)
        if any(pinned) and not all(pinned):
            return result, None, ids
        self._ids = None
        new_ids, err = await self._prepare(params)
        if err:
            return result, err, ids
        # Otherwise the caller's pinned ids win again, so the replay either targets
        # exactly what was asked or fails safely on it.
        if params.tab_id:
            new_ids["tab_id"] = params.tab_id
        if params.target_id:
            new_ids["target_id"] = params.target_id
        # The fresh ids replace the dead ones wholesale; merging them over args
        # that still carry the stale pair would send both.
        replay_args = {k: v for k, v in args.items() if k not in ("target_id", "tab_id")}
        replay_args.update(new_ids)
        return await shared.call(tool, replay_args), None, new_ids

    @staticmethod
    def _action_args(params: Params, ids: dict[str, str]) -> dict[str, Any]:
        """Forward only the arguments this action consumes.

        The params model is shared across actions, so a ``navigate`` can still carry
        the ``text`` of an earlier ``type``; the driver rejects keys the tool does
        not take.
        """
        args: dict[str, Any] = dict(ids)
        if params.action == "navigate":
            args["url"] = params.url
        elif params.action == "click":
            if params.ref:
                args["ref"] = params.ref
            else:
                args["x"] = params.x
                args["y"] = params.y
        elif params.action == "type":
            args["text"] = params.text
            if params.ref:
                args["ref"] = params.ref
        elif params.action == "select":
            if params.ref:
                args["ref"] = params.ref
            if params.value is not None:
                args["value"] = params.value
            if params.label is not None:
                args["label"] = params.label
        elif params.action == "pointer":
            args["action"] = params.pointer_action
            for key in ("ref", "delta_x", "delta_y", "x", "y"):
                value = getattr(params, key)
                if value is not None:
                    args[key] = value
        return args

    @override
    async def __call__(self, params: Params) -> ToolReturnValue:
        # Reject what cannot work before asking the user to approve it: a prompt
        # for a call that then fails on its own arguments is noise nobody can
        # act on.
        if params.action == "pointer" and not params.pointer_action:
            return shared.fail(
                "action='pointer' 需要 pointer_action", brief="Missing pointer action"
            )
        # Fail on missing action arguments before asking approval or binding (or
        # launching) a browser: the driver would reject them anyway.
        if params.action == "navigate" and not params.url:
            return shared.fail("action='navigate' 需要 url", brief="Missing url")
        if params.action == "click" and not params.ref and (params.x is None or params.y is None):
            return shared.fail(
                "action='click' 需要 ref 或完整的 x/y 坐标", brief="Missing click target"
            )
        if params.action == "type" and not params.text:
            return shared.fail("action='type' 需要 text", brief="Missing text")
        if params.action == "select" and not (params.value or params.label):
            return shared.fail(
                "action='select' 需要 value 或 label", brief="Missing option value/label"
            )
        if params.action == "page" and params.pid is None and params.window_id is None:
            # The driver's ``page`` locates by pid/window_id, not target_id/tab_id.
            # Checked here so a call that cannot work never prompts for consent.
            return shared.fail(
                "action='page' 需要 pid/window_id 定位窗口，不支持按 target_id/tab_id 定位",
                brief="page needs pid/window_id",
            )
        exempt_read = self._exempt_read(params)
        # An exempt read skipped the gate, so it must not bind. With the gate off
        # nothing is gated and there is no consent to protect, so recovery stays.
        may_rebind = not (self._require_approval and exempt_read)
        if err := await self._maybe_approve(params):
            return err
        try:
            if params.action == "page":
                # The driver's ``page`` locates by pid/window_id, not target_id/tab_id:
                # never overwrite the cached tab binding with ids this query never used.
                page_args: dict[str, Any] = {"action": params.page_action or "text"}
                if params.css_selector:
                    page_args["css_selector"] = params.css_selector
                if params.pid is not None:
                    page_args["pid"] = params.pid
                if params.window_id is not None:
                    page_args["window_id"] = params.window_id
                page_result = await shared.call("page", page_args)
                if page_err := shared.check_result(page_result, what="page"):
                    return page_err
                return shared.ok(
                    text=shared.clip_tree(shared.result_text(page_result)),
                    message="browser page ok",
                    images=list(getattr(page_result, "images", None) or []),
                    capabilities=self._capabilities,
                    max_dim=params.max_image_dimension or self._max_dim,
                    brief="browser page",
                )
            ids: dict[str, str] = {}
            # ``prepare`` first: it is its own outcome, and checking the ids
            # before it made prepare+target_id+tab_id fall through to the
            # action table below, which has no "prepare" key.
            bound_from_cache = False
            if params.action == "prepare":
                ids, err = await self._prepare(params)
                if err:
                    return err
                # Prove the binding answers before caching it: ids the driver
                # cannot serve must not replace a binding that worked.
                state = await shared.call("get_browser_state", {**ids, "include_snapshot": False})
                if state_err := shared.check_result(state, what="get_browser_state"):
                    return state_err
                self._ids = dict(ids)
                return shared.ok(
                    text=shared.result_text(state),
                    message=f"browser prepared: {ids}",
                    capabilities=self._capabilities,
                    brief="Browser prepared",
                )
            if params.target_id and params.tab_id:
                ids = {"target_id": params.target_id, "tab_id": params.tab_id}
            elif self._ids is not None and params.pid is None and params.window_id is None:
                ids = dict(self._ids)
                # An explicitly given id must still win: the params allow naming
                # only one of the two, and before this cache existed the
                # ``_prepare`` path always overlaid it.
                if params.tab_id:
                    ids["tab_id"] = params.tab_id
                if params.target_id:
                    ids["target_id"] = params.target_id
                bound_from_cache = True
            else:
                ids, err = await self._prepare(params)
                if err:
                    return err
                if params.tab_id:
                    ids["tab_id"] = params.tab_id
                if params.target_id:
                    ids["target_id"] = params.target_id

            if params.action == "read":
                args = {**ids, "include_snapshot": True, "include_screenshot": params.screenshot}
                if params.query:
                    args["query"] = params.query
                if params.max_image_dimension or self._max_dim:
                    args["max_image_dimension"] = params.max_image_dimension or self._max_dim
                result, err, ids_used = await self._call_with_binding(
                    "get_browser_state",
                    args,
                    ids,
                    params,
                    bound_from_cache=bound_from_cache,
                    may_rebind=may_rebind,
                )
                if err:
                    return err
            else:
                args = self._action_args(params, ids)
                tool = {
                    "navigate": "browser_navigate",
                    "click": "browser_click",
                    "type": "browser_type",
                    "select": "browser_select",
                    "pointer": "browser_pointer",
                }[params.action]
                result, err, ids_used = await self._call_with_binding(
                    tool,
                    args,
                    ids,
                    params,
                    bound_from_cache=bound_from_cache,
                    may_rebind=may_rebind,
                )
                if err:
                    return err

            if err := shared.check_result(result, what=params.action):
                return err
            # Commit the binding only now that the call it was used for succeeded:
            # a failed call leaves the previous binding in place.
            self._ids = dict(ids_used) or None
            text = shared.clip_tree(shared.result_text(result))
            return shared.ok(
                text=text,
                message=f"browser {params.action} ok",
                images=list(getattr(result, "images", None) or []),
                capabilities=self._capabilities,
                max_dim=params.max_image_dimension or self._max_dim,
                brief=f"browser {params.action}",
            )
        except Exception as e:  # pragma: no cover - defensive
            return shared.fail(f"浏览器操作失败：{e}")
