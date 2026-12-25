"""The parts of computer use we own, with no driver and no TCC involved.

Frame dedup, secure-field masking, the own-window filter and the browser binding
cache are all in our layer; the driver is faked so these run anywhere.
"""

from __future__ import annotations

import base64
import json
import sys
from typing import Any

import psutil
import pytest

from kimo_cli.soul.approval import ApprovalResult
from kimo_cli.tools.computer import shared
from kimo_cli.tools.computer.browser import ComputerBrowser
from kimo_cli.tools.computer.browser import Params as BrowserParams
from kimo_cli.tools.computer.observe import MAX_IDENTICAL_FRAMES, ComputerObserve
from kimo_cli.tools.computer.observe import Params as ObserveParams


class _Result:
    """Stand-in for the driver's ToolResult."""

    def __init__(
        self,
        *,
        text: str = "ok",
        error: bool = False,
        # The driver hands back ``ImageContent`` objects; ``bytes`` also arrives on
        # some paths, so the fake accepts both rather than narrowing to one.
        images: list[Any] | None = None,
        structured: Any = None,
    ) -> None:
        self.text = text
        self.is_error = error
        self.images = images or []
        self.structured_json = json.dumps(structured) if structured is not None else None
        self.raw_json = None


def _observe() -> ComputerObserve:
    tool = object.__new__(ComputerObserve)
    tool._frames = {}
    tool._frame_seq = 0
    return tool


def _browser() -> ComputerBrowser:
    tool = object.__new__(ComputerBrowser)
    tool._ids = None
    tool._require_approval = False
    tool._approval = None  # type: ignore[reportAttributeAccessIssue] - never consulted
    tool._capabilities = set()
    tool._max_dim = 768
    return tool


# ---- frame dedup ----------------------------------------------------------


def test_an_identical_frame_is_not_resent() -> None:
    tool = _observe()
    frame = b"\xff\xd8\xff\xe0fake-jpeg"

    text, images = tool._with_frame("window:1:2", "tree", [frame])
    assert images == [frame]
    assert text.endswith("[frame #1]")

    text, images = tool._with_frame("window:1:2", "tree", [frame])
    assert images == []
    assert "identical to #1" in text
    assert "screenshot not resent" in text


def test_a_changed_frame_is_sent_again() -> None:
    tool = _observe()
    tool._with_frame("window:1:2", "tree", [b"a"])
    text, images = tool._with_frame("window:1:2", "tree", [b"b"])

    assert images == [b"b"]
    assert text.endswith("[frame #2]")


def test_targets_keep_separate_frames() -> None:
    """Two windows showing the same pixels are still two different reads."""
    tool = _observe()
    tool._with_frame("window:1:2", "tree", [b"same"])

    _, images = tool._with_frame("window:1:3", "tree", [b"same"])
    assert images == [b"same"]


def test_a_read_without_a_screenshot_is_never_deduped() -> None:
    tool = _observe()
    text, images = tool._with_frame("window:1:2", "tree", [])
    assert (text, images) == ("tree", [])


# ---- secure fields and own windows ---------------------------------------


def test_secure_rows_are_removed() -> None:
    text = (
        'AXWindow "Sign in"\n'
        'AXTextField "Email" value="a@b.c"\n'
        'AXSecureTextField "Password" value="hunter2"\n'
        'AXButton "Continue"'
    )

    masked = shared.mask_secure_rows(text)

    assert "hunter2" not in masked
    assert "AXSecureTextField" not in masked
    assert "a@b.c" in masked
    assert 'AXButton "Continue"' in masked
    assert "[secure fields omitted]" in masked


def test_masking_is_a_noop_without_secure_rows() -> None:
    text = 'AXWindow "Inbox"\nAXButton "Send"'
    assert shared.mask_secure_rows(text) is text


def test_our_own_windows_are_recognised(monkeypatch: pytest.MonkeyPatch) -> None:
    import os

    # ``own_pids`` memoises the developer's real process tree; reset it so this
    # result neither leaks into the faked-ancestor tests nor inherits from them.
    monkeypatch.setattr(shared, "_own_pids", None)
    assert shared.is_own_window({"pid": os.getpid()})
    assert not shared.is_own_window({"pid": 999_999})
    assert not shared.is_own_window({})


class _Ancestor:
    def __init__(self, pid: int, exe: str) -> None:
        self.pid = pid
        self._exe = exe

    def exe(self) -> str:
        return self._exe


def _fake_ancestors(monkeypatch: pytest.MonkeyPatch, ancestors: list[tuple[int, str]]) -> None:
    class _Process:
        def parents(self) -> list[_Ancestor]:
            return [_Ancestor(pid, exe) for pid, exe in ancestors]

    monkeypatch.setattr(psutil, "Process", lambda: _Process())
    monkeypatch.setattr(shared, "_own_pids", None)


def test_the_host_bundle_comes_from_our_own_executable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A user-set ``KIMO_AGENT_NAME`` must not switch the own-window filter off."""
    monkeypatch.setattr(
        sys, "executable", "/Applications/OpenKimo.app/Contents/Resources/runtimes/x/bin/python"
    )
    monkeypatch.setenv("KIMO_AGENT_NAME", "Kimo")
    _fake_ancestors(
        monkeypatch,
        [
            (4242, "/Applications/OpenKimo.app/Contents/MacOS/OpenKimo"),
            (4243, "/Applications/Ghostty.app/Contents/MacOS/ghostty"),
        ],
    )

    pids = shared.own_pids()

    assert 4242 in pids, "the hosting .app must be filtered out"
    assert 4243 not in pids, "the terminal the CLI runs in must stay drivable"


def test_a_branded_bundle_does_not_swallow_a_longer_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``Kimo.app`` is a substring of ``OpenKimo.app``: the match must be a component."""
    monkeypatch.setattr(
        sys, "executable", "/Applications/Kimo.app/Contents/Resources/runtimes/x/bin/python"
    )
    _fake_ancestors(
        monkeypatch,
        [
            (5001, "/Applications/OpenKimo.app/Contents/MacOS/OpenKimo"),
            (5002, "/Applications/Kimo.app/Contents/MacOS/Kimo"),
        ],
    )

    pids = shared.own_pids()

    assert 5002 in pids
    assert 5001 not in pids, "a foreign app whose name merely contains ours is not us"


def test_a_dev_interpreter_falls_back_to_the_brand_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Not inside a bundle: ``KIMO_AGENT_NAME`` is the only clue left."""
    monkeypatch.setattr(sys, "executable", "/usr/local/bin/python3")
    monkeypatch.setenv("KIMO_AGENT_NAME", "Branded")
    _fake_ancestors(
        monkeypatch,
        [
            (7001, "/Applications/Branded.app/Contents/MacOS/Branded"),
            (7002, "/Applications/OpenKimo.app/Contents/MacOS/OpenKimo"),
        ],
    )

    pids = shared.own_pids()

    assert 7001 in pids, "the branded bundle is still us"
    assert 7002 not in pids


# ---- browser binding cache ------------------------------------------------


@pytest.mark.anyio
async def test_the_browser_binding_is_reused_across_calls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tool = _browser()
    prepared: list[dict[str, Any]] = []

    async def fake_prepare(params: BrowserParams) -> tuple[dict[str, str], None]:
        prepared.append({})
        return {"target_id": "T1", "tab_id": "TAB"}, None

    tool._prepare = fake_prepare  # type: ignore[method-assign]

    seen: list[dict[str, Any]] = []

    async def fake_call(name: str, args: dict[str, Any]) -> _Result:
        seen.append(dict(args))
        return _Result(text="state")

    monkeypatch.setattr(shared, "call", fake_call)

    await tool(BrowserParams(action="read"))
    await tool(BrowserParams(action="read"))

    assert len(prepared) == 1, "the second call must reuse the binding"
    assert seen[0]["target_id"] == seen[1]["target_id"] == "T1"


@pytest.mark.anyio
async def test_a_stale_binding_is_re_prepared_once(monkeypatch: pytest.MonkeyPatch) -> None:
    tool = _browser()
    tool._ids = {"target_id": "GONE", "tab_id": "GONE"}
    prepared: list[dict[str, Any]] = []

    async def fake_prepare(params: BrowserParams) -> tuple[dict[str, str], None]:
        prepared.append({})
        return {"target_id": "FRESH", "tab_id": "FRESH2"}, None

    tool._prepare = fake_prepare  # type: ignore[method-assign]

    calls: list[dict[str, Any]] = []

    async def fake_call(name: str, args: dict[str, Any]) -> _Result:
        calls.append(dict(args))
        # The cached binding fails once; the retry on the fresh one succeeds.
        return _Result(text="tab closed", error=len(calls) == 1)

    monkeypatch.setattr(shared, "call", fake_call)

    out = await tool(BrowserParams(action="click", ref="#1"))

    assert not out.is_error
    assert len(prepared) == 1
    assert calls[0]["target_id"] == "GONE"
    assert calls[-1]["target_id"] == "FRESH"
    assert calls[-1]["tab_id"] == "FRESH2", "the replay targets the fresh tab, not the dead one"
    assert tool._ids == {"target_id": "FRESH", "tab_id": "FRESH2"}, "the new binding is cached"


@pytest.mark.anyio
async def test_a_half_pinned_binding_is_not_replayed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Only one pinned id cannot be rebuilt: replaying would act on a fresh page."""
    tool = _browser()
    tool._ids = {"target_id": "GONE", "tab_id": "GONE"}
    prepared: list[dict[str, Any]] = []

    async def fake_prepare(params: BrowserParams) -> tuple[dict[str, str], None]:
        prepared.append({})
        return {"target_id": "FRESH", "tab_id": "FRESH2"}, None

    tool._prepare = fake_prepare  # type: ignore[method-assign]

    calls: list[dict[str, Any]] = []

    async def fake_call(name: str, args: dict[str, Any]) -> _Result:
        calls.append(dict(args))
        return _Result(text="tab closed", error=True)

    monkeypatch.setattr(shared, "call", fake_call)

    out = await tool(BrowserParams(action="click", ref="#1", tab_id="PINNED"))

    assert out.is_error
    assert prepared == []  # no re-attach at all
    assert len(calls) == 1  # and no replay on a mix of pinned + fresh ids


class _ImageContent:
    """The shape the driver actually returns (see ``shared._image_bytes``)."""

    def __init__(self, payload: bytes) -> None:
        self.data_base64 = base64.b64encode(payload).decode()
        self.mime_type = "image/jpeg"


# A real 1x1 PNG: ``image_parts`` re-encodes through PIL, so a fake payload that
# PIL cannot open would be dropped and the assertion would prove nothing.
_ONE_PIXEL_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


def test_a_driver_image_is_deduped() -> None:
    """Regression: hashing ``ImageContent`` directly raised TypeError on every read."""
    tool = _observe()
    image = _ImageContent(b"jpeg-payload")

    text, images = tool._with_frame("window:1:2", "tree", [image])
    assert images == [image]

    text, images = tool._with_frame("window:1:2", "tree", [image])
    assert images == []
    assert "identical to #1" in text


def test_an_undecodable_image_is_never_suppressed() -> None:
    """A frame we cannot compare must be sent: a duplicate beats a blind model."""
    tool = _observe()
    frame = b"real-jpeg"
    junk = object()

    tool._with_frame("window:1:2", "tree", [frame])
    _, images = tool._with_frame("window:1:2", "tree", [junk])
    assert images == [junk]
    # The junk frame cleared the digest cached for this key, so sending the old
    # picture again is not "identical" to anything the model received last.
    text, images = tool._with_frame("window:1:2", "tree", [frame])
    assert images == [frame]
    assert "identical to" not in text


def test_suppression_is_capped() -> None:
    """Compaction can drop the earlier image, so repeats cannot be dropped forever."""
    tool = _observe()
    frame = b"same"
    tool._with_frame("window:1:2", "tree", [frame])

    for _ in range(MAX_IDENTICAL_FRAMES):
        _, images = tool._with_frame("window:1:2", "tree", [frame])
        assert images == []

    _, images = tool._with_frame("window:1:2", "tree", [frame])
    assert images == [frame], "after the cap the frame is sent again"


@pytest.mark.anyio
async def test_a_partial_id_is_overlaid_on_the_cached_binding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only ``tab_id`` given: it must win over the cached one, not be ignored."""
    tool = _browser()
    tool._ids = {"target_id": "T1", "tab_id": "TAB1"}

    async def fake_prepare(params: BrowserParams) -> tuple[dict[str, str], None]:
        raise AssertionError("a partial id must not force a re-prepare")

    tool._prepare = fake_prepare  # type: ignore[method-assign]

    seen: list[dict[str, Any]] = []

    async def fake_call(name: str, args: dict[str, Any]) -> _Result:
        seen.append(dict(args))
        return _Result(text="state")

    monkeypatch.setattr(shared, "call", fake_call)

    await tool(BrowserParams(action="read", tab_id="TAB2"))

    assert seen[0]["tab_id"] == "TAB2"
    assert seen[0]["target_id"] == "T1"
    assert tool._ids == {"target_id": "T1", "tab_id": "TAB2"}, "the overlaid id is cached"


@pytest.mark.anyio
async def test_an_ordinary_error_does_not_re_prepare(monkeypatch: pytest.MonkeyPatch) -> None:
    """Re-attaching on a bad ref would replay a click on a possibly different tab."""
    tool = _browser()
    tool._ids = {"target_id": "T", "tab_id": "X"}
    prepared: list[dict[str, Any]] = []

    async def fake_prepare(params: BrowserParams) -> tuple[dict[str, str], None]:
        prepared.append({})
        return {"target_id": "N", "tab_id": "N2"}, None

    tool._prepare = fake_prepare  # type: ignore[method-assign]

    calls: list[dict[str, Any]] = []

    async def fake_call(name: str, args: dict[str, Any]) -> _Result:
        calls.append(dict(args))
        return _Result(text="element ref not found", error=True)

    monkeypatch.setattr(shared, "call", fake_call)

    out = await tool(BrowserParams(action="click", ref="#9"))

    assert out.is_error
    assert prepared == []
    assert len(calls) == 1, "a bad ref must not be replayed"


@pytest.mark.anyio
async def test_an_element_level_error_does_not_re_bind(monkeypatch: pytest.MonkeyPatch) -> None:
    """A detached DOM node is not a dead tab: replaying could hit another page."""
    tool = _browser()
    tool._ids = {"target_id": "T", "tab_id": "X"}
    prepared: list[dict[str, Any]] = []

    async def fake_prepare(params: BrowserParams) -> tuple[dict[str, str], None]:
        prepared.append({})
        return {"target_id": "N", "tab_id": "N2"}, None

    tool._prepare = fake_prepare  # type: ignore[method-assign]

    calls: list[dict[str, Any]] = []

    async def fake_call(name: str, args: dict[str, Any]) -> _Result:
        calls.append(dict(args))
        return _Result(text="node is detached from document", error=True)

    monkeypatch.setattr(shared, "call", fake_call)

    out = await tool(BrowserParams(action="click", ref="#9"))

    assert out.is_error
    assert prepared == [], "an element-level error must not be read as a dead binding"
    assert len(calls) == 1, "and the click must not be replayed"


@pytest.mark.anyio
async def test_a_disconnected_browser_is_re_bound(monkeypatch: pytest.MonkeyPatch) -> None:
    tool = _browser()
    tool._ids = {"target_id": "T", "tab_id": "X"}
    calls: list[tuple[str, dict[str, Any]]] = []

    async def fake_prepare(params: BrowserParams) -> tuple[dict[str, str], None]:
        return {"target_id": "N", "tab_id": "N2"}, None

    tool._prepare = fake_prepare  # type: ignore[method-assign]

    async def fake_call(name: str, args: dict[str, Any]) -> _Result:
        calls.append((name, dict(args)))
        return _Result(text="not connected to a browser", error=len(calls) == 1)

    monkeypatch.setattr(shared, "call", fake_call)

    out = await tool(BrowserParams(action="click", ref="#1"))

    assert not out.is_error
    assert len(calls) == 2, "the binding is re-attached and the action replayed once"
    assert calls[-1] == ("browser_click", {"target_id": "N", "tab_id": "N2", "ref": "#1"})
    assert tool._ids == {"target_id": "N", "tab_id": "N2"}


@pytest.mark.anyio
async def test_prepare_is_its_own_outcome(monkeypatch: pytest.MonkeyPatch) -> None:
    """``prepare`` with both ids given used to fall through to the action table."""
    tool = _browser()
    prepared: list[dict[str, Any]] = []

    async def fake_prepare(params: BrowserParams) -> tuple[dict[str, str], None]:
        prepared.append({})
        return {"target_id": "T", "tab_id": "X"}, None

    tool._prepare = fake_prepare  # type: ignore[method-assign]

    calls: list[tuple[str, dict[str, Any]]] = []

    async def fake_call(name: str, args: dict[str, Any]) -> _Result:
        calls.append((name, dict(args)))
        return _Result(text="state")

    monkeypatch.setattr(shared, "call", fake_call)

    out = await tool(BrowserParams(action="prepare", target_id="PINNED", tab_id="PINNED2"))

    assert not out.is_error
    assert len(prepared) == 1, "prepare binds exactly once"
    assert tool._ids == {"target_id": "T", "tab_id": "X"}, "the binding is cached for the next call"
    assert calls == [
        ("get_browser_state", {"target_id": "T", "tab_id": "X", "include_snapshot": False})
    ]


class _StubApproval:
    """Records what was asked; mirrors ``Approval.request``'s real return type."""

    def __init__(self, approved: bool = True) -> None:
        self.requests: list[str] = []
        self._approved = approved

    async def request(self, sender: str, action: str, description: str) -> ApprovalResult:
        self.requests.append(description)
        return ApprovalResult(self._approved)


def _approval_tool(approval: _StubApproval) -> ComputerBrowser:
    tool = _browser()
    tool._require_approval = True
    tool._approval = approval  # type: ignore[reportAttributeAccessIssue] - stub, same contract
    tool._ids = {"target_id": "T", "tab_id": "X"}
    return tool


@pytest.mark.anyio
async def test_the_approval_gate_asks_for_everything_but_a_bound_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    approval = _StubApproval()
    tool = _approval_tool(approval)

    async def fake_prepare(params: BrowserParams) -> tuple[dict[str, str], None]:
        return {"target_id": "N", "tab_id": "N2"}, None

    tool._prepare = fake_prepare  # type: ignore[method-assign]

    async def fake_call(name: str, args: dict[str, Any]) -> _Result:
        return _Result(text="state")

    monkeypatch.setattr(shared, "call", fake_call)

    await tool(BrowserParams(action="read"))
    assert approval.requests == [], "a read on an already-bound tab asks nothing"

    await tool(BrowserParams(action="click", ref="#1"))
    assert len(approval.requests) == 1, "every state-changing action asks"
    assert "#1" in approval.requests[0], "the prompt names the target it will act on"

    await tool(BrowserParams(action="type", ref="#2", text="hunter2"))
    assert "text='hunter2'" in approval.requests[-1], "typed text is shown before consent"

    out = await tool(BrowserParams(action="page", css_selector="#main"))
    assert out.is_error, "page without pid/window_id cannot be located"
    assert len(approval.requests) == 2, "an unusable call must not prompt for consent first"

    await tool(BrowserParams(action="page", pid=42, css_selector="#main"))
    assert len(approval.requests) == 3, "a page query carries no ids, so it asks"
    assert "pid=42" in approval.requests[-1], "the prompt names the window it will read"

    await tool(BrowserParams(action="prepare"))
    assert len(approval.requests) == 4, "binding to the user's browser always asks"

    await tool(BrowserParams(action="read", pid=42, window_id=7))
    assert len(approval.requests) == 5, "naming a window binds something new, so it asks"


@pytest.mark.anyio
async def test_a_rejected_approval_never_reaches_the_driver(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    approval = _StubApproval(approved=False)
    tool = _approval_tool(approval)
    called: list[str] = []

    async def fake_call(name: str, args: dict[str, Any]) -> _Result:
        called.append(name)
        return _Result(text="state")

    monkeypatch.setattr(shared, "call", fake_call)

    out = await tool(BrowserParams(action="click", ref="#1"))

    assert out.is_error
    assert len(approval.requests) == 1, "the refusal came from the gate, not a silent skip"
    assert called == []


@pytest.mark.anyio
async def test_an_exempt_read_drops_a_dead_binding_instead_of_re_binding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Re-attaching needs consent, so the read fails and the dead ids are dropped."""
    approval = _StubApproval()
    tool = _approval_tool(approval)
    prepared: list[dict[str, Any]] = []
    calls: list[dict[str, Any]] = []

    async def fake_prepare(params: BrowserParams) -> tuple[dict[str, str], None]:
        prepared.append({})
        return {"target_id": "N", "tab_id": "N2"}, None

    tool._prepare = fake_prepare  # type: ignore[method-assign]

    async def fake_call(name: str, args: dict[str, Any]) -> _Result:
        calls.append(dict(args))
        return _Result(text="tab closed", error=len(calls) == 1)

    monkeypatch.setattr(shared, "call", fake_call)

    out = await tool(BrowserParams(action="read"))

    assert out.is_error, "the stale error stands instead of a silent re-attach"
    assert prepared == [], "an exempt read must never attach to the browser"
    assert approval.requests == [], "and it asked nothing, so nothing was approved"
    assert tool._ids is None, "the dead binding is dropped, so the next read is gated"

    # Not exempt any more: this one asks, then binds behind the gate.
    out = await tool(BrowserParams(action="read"))

    assert not out.is_error
    assert len(approval.requests) == 1, "the re-bind happened behind the gate"
    assert len(prepared) == 1
    assert calls[-1]["tab_id"] == "N2"


@pytest.mark.anyio
async def test_prepare_retries_isolated_when_consent_was_withheld(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Attaching to the user's browser needs consent; an isolated one does not."""
    tool = _browser()
    calls: list[dict[str, Any]] = []

    async def fake_call(name: str, args: dict[str, Any]) -> _Result:
        calls.append({"tool": name, **args})
        if len(calls) == 1:
            return _Result(
                text="refused",
                structured={"refusal": {"code": "browser_consent_required"}},
            )
        # Nested on purpose: ``_find_ids`` has to dig the ids out.
        return _Result(
            text="ok", structured={"browser": {"target_id": "T", "tab": {"tab_id": "X"}}}
        )

    monkeypatch.setattr(shared, "call", fake_call)

    out = await tool(BrowserParams(action="prepare"))

    assert not out.is_error
    assert "profile" not in calls[0], "the first attempt attaches to the user's browser"
    assert calls[1]["profile"] == {"mode": "isolated_new"}, "the retry uses its own browser"
    assert tool._ids == {"target_id": "T", "tab_id": "X"}, "ids are found in a nested payload"


@pytest.mark.anyio
async def test_prepare_reports_a_refusal(monkeypatch: pytest.MonkeyPatch) -> None:
    """A plain refusal is final: no isolated retry, and no binding is cached."""
    tool = _browser()
    calls: list[str] = []

    async def fake_call(name: str, args: dict[str, Any]) -> _Result:
        calls.append(name)
        return _Result(
            text="user declined",
            structured={"status": "refused", "refusal": {"message": "not now"}},
        )

    monkeypatch.setattr(shared, "call", fake_call)

    out = await tool(BrowserParams(action="prepare"))

    assert out.is_error
    assert len(calls) == 1, "only a consent refusal is retried, not a plain one"
    assert tool._ids is None


@pytest.mark.anyio
async def test_a_stale_read_still_recovers_when_nothing_is_gated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With the gate off there is no consent to protect, so a read still recovers."""
    tool = _browser()  # require_approval is off here
    tool._ids = {"target_id": "T", "tab_id": "X"}
    prepared: list[dict[str, Any]] = []
    calls: list[dict[str, Any]] = []

    async def fake_prepare(params: BrowserParams) -> tuple[dict[str, str], None]:
        prepared.append({})
        return {"target_id": "N", "tab_id": "N2"}, None

    tool._prepare = fake_prepare  # type: ignore[method-assign]

    async def fake_call(name: str, args: dict[str, Any]) -> _Result:
        calls.append(dict(args))
        return _Result(text="tab closed", error=len(calls) == 1)

    monkeypatch.setattr(shared, "call", fake_call)

    out = await tool(BrowserParams(action="read"))

    assert not out.is_error
    assert len(prepared) == 1, "an ungated read still recovers from a dead binding"
    assert calls[-1]["tab_id"] == "N2", "and the replay uses the fresh ids"


@pytest.mark.anyio
async def test_ids_named_by_the_caller_are_exempt_without_a_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The other half of the exemption: ids in the params, nothing cached yet."""
    approval = _StubApproval()
    tool = _browser()
    tool._require_approval = True
    tool._approval = approval  # type: ignore[reportAttributeAccessIssue] - stub, same contract
    seen: list[dict[str, Any]] = []

    async def fake_prepare(params: BrowserParams) -> tuple[dict[str, str], None]:
        raise AssertionError("both ids were named, so nothing needs binding")

    tool._prepare = fake_prepare  # type: ignore[method-assign]

    async def fake_call(name: str, args: dict[str, Any]) -> _Result:
        seen.append(dict(args))
        return _Result(text="state")

    monkeypatch.setattr(shared, "call", fake_call)

    out = await tool(BrowserParams(action="read", target_id="T", tab_id="X"))

    assert not out.is_error
    assert approval.requests == [], "both ids were named, so nothing new gets bound"
    assert seen[0]["target_id"] == "T"
    assert seen[0]["tab_id"] == "X"
    assert tool._ids == {"target_id": "T", "tab_id": "X"}, "and they are cached for later reads"

    # Half a binding is not a binding: with nothing cached it must still ask.
    fresh = _browser()
    fresh._require_approval = True
    fresh._approval = approval  # type: ignore[reportAttributeAccessIssue] - stub, same contract

    async def fresh_prepare(params: BrowserParams) -> tuple[dict[str, str], None]:
        return {"target_id": "T", "tab_id": "X"}, None

    fresh._prepare = fresh_prepare  # type: ignore[method-assign]

    await fresh(BrowserParams(action="read", target_id="T"))

    assert len(approval.requests) == 1, "one id alone still has to bind, so it asks"


def _observe_tool() -> ComputerObserve:
    """An observe tool that can answer, with no runtime behind it."""
    tool = _observe()
    tool._capabilities = set()
    tool._max_dim = 768
    return tool


@pytest.mark.anyio
async def test_an_explicit_own_window_id_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """Reading our own window would let the model drive (and close) its own UI."""
    tool = _observe_tool()
    monkeypatch.setattr(shared, "own_pids", lambda: {4242})
    calls: list[str] = []

    async def fake_call(name: str, args: dict[str, Any]) -> _Result:
        calls.append(name)
        return _Result(
            structured={
                "windows": [
                    {"pid": 4242, "window_id": 7, "layer": 0, "is_on_screen": True},
                    {"pid": 900, "window_id": 8, "layer": 0, "is_on_screen": True},
                ]
            }
        )

    monkeypatch.setattr(shared, "call", fake_call)

    out = await tool(ObserveParams(action="window", window_id=7))

    assert out.is_error
    assert "自己的窗口" in out.message, "it says why, instead of 'window not found'"
    assert calls == ["list_windows"], "the own window is never read"


@pytest.mark.anyio
async def test_our_own_windows_are_not_auto_selected(monkeypatch: pytest.MonkeyPatch) -> None:
    """The filter has to apply to the candidate pool, not only to an explicit id."""
    tool = _observe_tool()
    monkeypatch.setattr(shared, "own_pids", lambda: {4242})
    calls: list[str] = []

    async def fake_call(name: str, args: dict[str, Any]) -> _Result:
        calls.append(name)
        return _Result(
            structured={
                "windows": [{"pid": 4242, "window_id": 7, "layer": 0, "is_on_screen": True}]
            }
        )

    monkeypatch.setattr(shared, "call", fake_call)

    out = await tool(ObserveParams(action="window", app="OpenKimo"))

    assert out.is_error
    assert calls == ["list_windows"], "our only window is never read"


@pytest.mark.anyio
async def test_another_apps_window_is_still_selected(monkeypatch: pytest.MonkeyPatch) -> None:
    """The opposite over-correction (filtering everything out), and the wiring of
    ``mask_secure_rows`` / ``_with_frame`` into the real ``_window`` path."""
    tool = _observe_tool()
    tool._capabilities = {"image_in"}  # otherwise image_parts drops the screenshot
    monkeypatch.setattr(shared, "own_pids", lambda: {4242})
    calls: list[tuple[str, dict[str, Any]]] = []

    async def fake_call(name: str, args: dict[str, Any]) -> _Result:
        calls.append((name, dict(args)))
        if name == "list_windows":
            return _Result(
                structured={
                    "windows": [
                        {"pid": 4242, "window_id": 7, "layer": 0, "is_on_screen": True},
                        {"pid": 900, "window_id": 8, "layer": 0, "is_on_screen": True},
                    ]
                }
            )
        return _Result(
            text='AXWindow "Safari"\nAXSecureTextField "Password"\nAXButton "OK"',
            images=[_ImageContent(_ONE_PIXEL_PNG)],
        )

    monkeypatch.setattr(shared, "call", fake_call)

    out = await tool(ObserveParams(action="window", app="Safari"))

    assert not out.is_error
    assert calls[0] == ("list_windows", {"app": "Safari"}), "the app name reaches the driver"
    assert calls[-1][0] == "get_window_state"
    assert (calls[-1][1]["pid"], calls[-1][1]["window_id"]) == (900, 8)
    text = "\n".join(getattr(part, "text", "") for part in out.output)
    assert "[secure fields omitted]" in text, "the secure row is masked on the way out"
    assert "[frame #" in text, "and the screenshot is tagged by the dedup layer"
    assert any(hasattr(part, "image_url") for part in out.output), "the screenshot is forwarded"


@pytest.mark.anyio
async def test_a_pointer_action_is_validated_before_the_prompt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A call that cannot work must not ask the user for consent first."""
    approval = _StubApproval()
    tool = _approval_tool(approval)
    called: list[str] = []

    async def fake_call(name: str, args: dict[str, Any]) -> _Result:
        called.append(name)
        return _Result(text="state")

    monkeypatch.setattr(shared, "call", fake_call)

    out = await tool(BrowserParams(action="pointer"))

    assert out.is_error
    assert approval.requests == [], "a call that cannot work must not ask first"
    assert called == []


@pytest.mark.anyio
async def test_an_explicit_pid_and_window_of_our_own_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """pid + window_id short-circuits the window list, so the filter runs there too."""
    tool = _observe_tool()
    monkeypatch.setattr(shared, "own_pids", lambda: {4242})
    calls: list[str] = []

    async def fake_call(name: str, args: dict[str, Any]) -> _Result:
        calls.append(name)
        return _Result(text="tree")

    monkeypatch.setattr(shared, "call", fake_call)

    out = await tool(ObserveParams(action="window", pid=4242, window_id=7))

    assert out.is_error
    assert "自己的窗口" in out.message
    assert calls == [], "nothing reaches the driver at all"

    # The complement: a foreign pair short-circuits the list and is read directly.
    calls.clear()
    out = await tool(ObserveParams(action="window", pid=900, window_id=8))

    assert not out.is_error
    assert calls == ["get_window_state"], "a foreign pair needs no list_windows"
