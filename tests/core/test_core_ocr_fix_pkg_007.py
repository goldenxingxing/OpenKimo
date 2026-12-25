"""Regressions for the ComputerBrowser fixes (OCR fix package pkg_007).

C0131 approval summaries name the fields the action uses, C0995 coherent
ids + validated prepare, C0996 cache committed only after success,
C0997 explicit half-binding is not an exempt read, C0998 per-action args,
C2039 a gated mutating action is never replayed on a re-bound page.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from kimo_cli.soul.approval import ApprovalResult
from kimo_cli.tools.computer import shared
from kimo_cli.tools.computer.browser import ComputerBrowser, _find_ids
from kimo_cli.tools.computer.browser import Params as BrowserParams


class _Result:
    def __init__(
        self,
        *,
        text: str = "ok",
        error: bool = False,
        structured: Any = None,
    ) -> None:
        self.text = text
        self.is_error = error
        self.images: list[Any] = []
        self.structured_json = json.dumps(structured) if structured is not None else None
        self.raw_json = None


class _StubApproval:
    def __init__(self, approved: bool = True) -> None:
        self.requests: list[str] = []
        self._approved = approved

    async def request(self, sender: str, action: str, description: str) -> ApprovalResult:
        self.requests.append(description)
        return ApprovalResult(self._approved)


def _browser(
    require_approval: bool = False, approval: _StubApproval | None = None
) -> ComputerBrowser:
    tool = object.__new__(ComputerBrowser)
    tool._ids = None
    tool._require_approval = require_approval
    tool._approval = approval  # type: ignore[reportAttributeAccessIssue] - stub, same contract
    tool._capabilities = set()
    tool._max_dim = 768
    return tool


def _fake(after: Any):
    calls: list[tuple[str, dict[str, Any]]] = []
    state = {"n": 0}

    async def fake_call(name: str, args: dict[str, Any]) -> _Result:
        calls.append((name, dict(args)))
        state["n"] += 1
        return after(name, args, state["n"], calls)

    return fake_call, calls


# ---- C0131: the approval prompt names what the action acts on --------------


@pytest.mark.anyio
async def test_page_approval_names_window_and_page_action(monkeypatch: pytest.MonkeyPatch) -> None:
    approval = _StubApproval()
    tool = _browser(require_approval=True, approval=approval)
    fake_call, _calls = _fake(lambda name, args, n, calls: _Result(text="html"))
    monkeypatch.setattr(shared, "call", fake_call)

    await tool(BrowserParams(action="page", window_id=9, page_action="html"))

    assert len(approval.requests) == 1
    prompt = approval.requests[0]
    assert "window_id=9" in prompt, "the window the query touches is shown"
    assert "page_action=html" in prompt, "and what it asks the page for"


@pytest.mark.anyio
async def test_click_approval_does_not_show_an_unrelated_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    approval = _StubApproval()
    tool = _browser(require_approval=True, approval=approval)
    tool._ids = {"target_id": "T", "tab_id": "X"}
    fake_call, _calls = _fake(lambda name, args, n, calls: _Result(text="ok"))
    monkeypatch.setattr(shared, "call", fake_call)

    await tool(BrowserParams(action="click", ref="#1", url="https://not-clicked.example"))

    prompt = approval.requests[0]
    assert "#1" in prompt
    assert "not-clicked.example" not in prompt, "a click does not act on the url field"


# ---- C0995: only one coherent id pair; prepare must be complete & usable ----


def test_ids_from_two_tabs_are_not_stitched_together() -> None:
    payload = {
        "tabs": [
            {"target_id": "T1", "tab_id": "A"},
            {"target_id": "T2", "tab_id": "B"},
        ]
    }

    assert _find_ids(payload) == {"target_id": "T1", "tab_id": "A"}


def test_incomplete_ids_are_not_reported() -> None:
    assert _find_ids({"browser": {"target_id": "T", "tab": {"name": "tab"}}}) == {}


@pytest.mark.anyio
async def test_prepare_without_a_complete_pair_fails_and_caches_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tool = _browser()
    fake_call, _calls = _fake(
        lambda name, args, n, calls: _Result(text="ok", structured={"target_id": "T"})
    )
    monkeypatch.setattr(shared, "call", fake_call)

    out = await tool(BrowserParams(action="prepare"))

    assert out.is_error
    assert tool._ids is None, "half a binding is never cached"


@pytest.mark.anyio
async def test_prepare_is_cached_only_after_the_binding_answers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tool = _browser()

    def after(name: str, args: dict[str, Any], n: int, calls: list[Any]) -> _Result:
        if name == "get_browser_state":
            return _Result(text="target not found", error=True)
        return _Result(text="ok", structured={"target_id": "T", "tab_id": "X"})

    fake_call, calls = _fake(after)
    monkeypatch.setattr(shared, "call", fake_call)

    out = await tool(BrowserParams(action="prepare"))

    assert out.is_error, "a binding the driver cannot serve is not a successful prepare"
    assert [name for name, _ in calls] == ["browser_prepare", "get_browser_state"]
    assert tool._ids is None, "and it is not cached"


# ---- C0996: a failed call leaves the previous binding in place --------------


@pytest.mark.anyio
async def test_a_failed_call_does_not_replace_the_cached_binding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tool = _browser()
    tool._ids = {"target_id": "T", "tab_id": "X"}
    fake_call, _calls = _fake(
        lambda name, args, n, calls: _Result(text="element ref not found", error=True)
    )
    monkeypatch.setattr(shared, "call", fake_call)

    out = await tool(BrowserParams(action="click", ref="#9", target_id="NEW", tab_id="NEW2"))

    assert out.is_error
    assert tool._ids == {"target_id": "T", "tab_id": "X"}, "the working binding survives a failure"


@pytest.mark.anyio
async def test_a_failed_first_call_does_not_cache_a_fresh_prepare(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tool = _browser()

    async def fake_prepare(params: BrowserParams) -> tuple[dict[str, str], None]:
        return {"target_id": "T", "tab_id": "X"}, None

    tool._prepare = fake_prepare  # type: ignore[method-assign]
    fake_call, _calls = _fake(lambda name, args, n, calls: _Result(text="boom", error=True))
    monkeypatch.setattr(shared, "call", fake_call)

    out = await tool(BrowserParams(action="click", ref="#1"))

    assert out.is_error
    assert tool._ids is None, "ids from a call that failed are not trusted for the next one"


@pytest.mark.anyio
async def test_a_successful_call_commits_the_binding(monkeypatch: pytest.MonkeyPatch) -> None:
    tool = _browser()
    fake_call, _calls = _fake(lambda name, args, n, calls: _Result(text="ok"))
    monkeypatch.setattr(shared, "call", fake_call)

    async def fake_prepare(params: BrowserParams) -> tuple[dict[str, str], None]:
        return {"target_id": "T", "tab_id": "X"}, None

    tool._prepare = fake_prepare  # type: ignore[method-assign]

    out = await tool(BrowserParams(action="click", ref="#1"))

    assert not out.is_error
    assert tool._ids == {"target_id": "T", "tab_id": "X"}


# ---- C0997: an explicit half-binding is not an exempt read -----------------


@pytest.mark.anyio
async def test_read_with_only_one_explicit_id_asks_for_approval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    approval = _StubApproval()
    tool = _browser(require_approval=True, approval=approval)
    tool._ids = {"target_id": "T", "tab_id": "X"}

    async def fake_prepare(params: BrowserParams) -> tuple[dict[str, str], None]:
        return {"target_id": "T2", "tab_id": "X"}, None

    tool._prepare = fake_prepare  # type: ignore[method-assign]
    fake_call, _calls = _fake(lambda name, args, n, calls: _Result(text="state"))
    monkeypatch.setattr(shared, "call", fake_call)

    await tool(BrowserParams(action="read", tab_id="Y"))

    assert len(approval.requests) == 1, "half a binding is completed by binding, so it asks"


@pytest.mark.anyio
async def test_read_with_both_explicit_ids_still_needs_no_approval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    approval = _StubApproval()
    tool = _browser(require_approval=True, approval=approval)
    fake_call, _calls = _fake(lambda name, args, n, calls: _Result(text="state"))
    monkeypatch.setattr(shared, "call", fake_call)

    out = await tool(BrowserParams(action="read", target_id="T", tab_id="X"))

    assert not out.is_error
    assert approval.requests == []


# ---- C0998: only the arguments this action consumes are forwarded ----------


@pytest.mark.anyio
async def test_click_does_not_forward_leftover_params(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tool = _browser()
    tool._ids = {"target_id": "T", "tab_id": "X"}
    fake_call, calls = _fake(lambda name, args, n, calls: _Result(text="ok"))
    monkeypatch.setattr(shared, "call", fake_call)

    await tool(
        BrowserParams(action="click", ref="#1", text="leftover", url="https://stale.example")
    )

    assert calls[-1] == ("browser_click", {"target_id": "T", "tab_id": "X", "ref": "#1"})


@pytest.mark.anyio
async def test_coordinate_click_forwards_both_coordinates(monkeypatch: pytest.MonkeyPatch) -> None:
    tool = _browser()
    tool._ids = {"target_id": "T", "tab_id": "X"}
    fake_call, calls = _fake(lambda name, args, n, calls: _Result(text="ok"))
    monkeypatch.setattr(shared, "call", fake_call)

    await tool(BrowserParams(action="click", x=10, y=20))

    assert calls[-1] == ("browser_click", {"target_id": "T", "tab_id": "X", "x": 10, "y": 20})


@pytest.mark.anyio
async def test_navigate_forwards_only_the_url(monkeypatch: pytest.MonkeyPatch) -> None:
    tool = _browser()
    tool._ids = {"target_id": "T", "tab_id": "X"}
    fake_call, calls = _fake(lambda name, args, n, calls: _Result(text="ok"))
    monkeypatch.setattr(shared, "call", fake_call)

    await tool(BrowserParams(action="navigate", url="https://example.com", ref="#7", text="x"))

    assert calls[-1] == (
        "browser_navigate",
        {"target_id": "T", "tab_id": "X", "url": "https://example.com"},
    )


@pytest.mark.anyio
async def test_select_forwards_value_or_label_not_both_leftovers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tool = _browser()
    tool._ids = {"target_id": "T", "tab_id": "X"}
    fake_call, calls = _fake(lambda name, args, n, calls: _Result(text="ok"))
    monkeypatch.setattr(shared, "call", fake_call)

    await tool(BrowserParams(action="select", ref="#3", value="v1", text="leftover"))

    assert calls[-1] == (
        "browser_select",
        {"target_id": "T", "tab_id": "X", "ref": "#3", "value": "v1"},
    )


@pytest.mark.anyio
async def test_pointer_forwards_its_own_arguments(monkeypatch: pytest.MonkeyPatch) -> None:
    tool = _browser()
    tool._ids = {"target_id": "T", "tab_id": "X"}
    fake_call, calls = _fake(lambda name, args, n, calls: _Result(text="ok"))
    monkeypatch.setattr(shared, "call", fake_call)

    await tool(BrowserParams(action="pointer", pointer_action="scroll", delta_y=120, text="stale"))

    assert calls[-1] == (
        "browser_pointer",
        {"target_id": "T", "tab_id": "X", "action": "scroll", "delta_y": 120},
    )


# ---- C2039: a gated mutating action is not replayed on a fresh page -------


@pytest.mark.anyio
async def test_gated_click_stale_binding_surfaces_the_error_instead_of_replaying(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    approval = _StubApproval()
    tool = _browser(require_approval=True, approval=approval)
    tool._ids = {"target_id": "GONE", "tab_id": "GONE"}
    prepared: list[dict[str, Any]] = []

    async def fake_prepare(params: BrowserParams) -> tuple[dict[str, str], None]:
        prepared.append({})
        return {"target_id": "FRESH", "tab_id": "FRESH2"}, None

    tool._prepare = fake_prepare  # type: ignore[method-assign]
    fake_call, calls = _fake(lambda name, args, n, calls: _Result(text="tab closed", error=True))
    monkeypatch.setattr(shared, "call", fake_call)

    out = await tool(BrowserParams(action="click", ref="#1"))

    assert out.is_error, "the click may already have run; its error stands"
    assert prepared == [], "no re-attach to a different page behind the approval"
    assert len(calls) == 1, "the click is not replayed"
    assert tool._ids is None, "the dead binding is dropped so the next call re-binds openly"


@pytest.mark.anyio
async def test_ungated_read_replay_uses_only_the_fresh_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tool = _browser()  # no gate: a stale read may still recover
    tool._ids = {"target_id": "OLD", "tab_id": "OLD_TAB"}

    async def fake_prepare(params: BrowserParams) -> tuple[dict[str, str], None]:
        return {"target_id": "NEW", "tab_id": "NEW_TAB"}, None

    tool._prepare = fake_prepare  # type: ignore[method-assign]
    fake_call, calls = _fake(lambda name, args, n, calls: _Result(text="tab closed", error=n == 1))
    monkeypatch.setattr(shared, "call", fake_call)

    out = await tool(BrowserParams(action="read"))

    assert not out.is_error
    assert calls[-1] == (
        "get_browser_state",
        {
            "target_id": "NEW",
            "tab_id": "NEW_TAB",
            "include_snapshot": True,
            "include_screenshot": True,
            "max_image_dimension": 768,
        },
    )
    assert tool._ids == {"target_id": "NEW", "tab_id": "NEW_TAB"}
