"""Regression tests for the F08 second-round fixes (no real browser/driver needed)."""

from __future__ import annotations

import os
from io import BytesIO
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from kaos.path import KaosPath
from kosong.tooling import ToolError
from PIL import Image

from kimo_cli.memory import MemoryEntry, upsert_entry
from kimo_cli.memory.candidates import (
    CANDIDATES_FILENAME,
    CandidateFile,
    MemoryCandidate,
)
from kimo_cli.soul.agent import Runtime
from kimo_cli.soul.approval import Approval, ApprovalResult
from kimo_cli.tools.computer import shared
from kimo_cli.tools.computer.browser import ComputerBrowser
from kimo_cli.tools.computer.browser import Params as BrowserParams
from kimo_cli.tools.file.read_media import _extract_image_size
from kimo_cli.tools.file.replace import Edit, StrReplaceFile
from kimo_cli.tools.file.replace import Params as ReplaceParams
from kimo_cli.tools.file.write import Params as WriteParams
from kimo_cli.tools.file.write import WriteFile, _is_plain_single_link
from kimo_cli.tools.memory import Memory
from kimo_cli.tools.memory import Params as MemoryParams
from kimo_cli.tools.plan import ExitPlanMode
from kimo_cli.tools.plan import Params as PlanParams
from tests.conftest import tool_call_context


class _RecordingApproval(Approval):
    def __init__(self, *, approve: bool = True) -> None:
        super().__init__(yolo=False)
        self.approve = approve
        self.requests: list[tuple[str, str]] = []

    async def request(
        self,
        sender: str,
        action: str,
        description: str,
        display: Any = None,
        **kwargs: Any,
    ) -> ApprovalResult:
        self.requests.append((action, description))
        return ApprovalResult(self.approve)


class _DriverResult:
    def __init__(self, *, text: str = "ok", error: bool = False, structured: Any = None) -> None:
        self.text = text
        self.is_error = error
        self.images: list[Any] = []
        import json

        self.structured_json = json.dumps(structured) if structured is not None else None
        self.raw_json = None


def _bare_browser(*, require_approval: bool = False, approval: Any = None) -> ComputerBrowser:
    tool = object.__new__(ComputerBrowser)
    tool._ids = None
    tool._require_approval = require_approval
    tool._approval = approval
    tool._capabilities = set()
    tool._max_dim = 768
    return tool


# ---- R136: browser upfront validation ----------------------------------------


@pytest.mark.parametrize(
    ("params", "expected_word"),
    [
        (BrowserParams(action="navigate"), "url"),
        (BrowserParams(action="click"), "ref"),
        (BrowserParams(action="type", ref="#1"), "text"),
        (BrowserParams(action="select", ref="#1"), "value"),
    ],
)
async def test_r136_browser_missing_required_args_fail_before_approval_or_prepare(
    params: BrowserParams, expected_word: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    approval = _RecordingApproval()
    tool = _bare_browser(require_approval=True, approval=approval)

    async def forbidden_prepare(p: BrowserParams) -> Any:
        raise AssertionError("_prepare must not run for invalid arguments")

    tool._prepare = forbidden_prepare  # type: ignore[method-assign]
    calls: list[str] = []

    async def fake_call(name: str, args: dict[str, Any]) -> _DriverResult:
        calls.append(name)
        return _DriverResult()

    monkeypatch.setattr(shared, "call", fake_call)

    out = await tool(params)
    assert isinstance(out, ToolError) and out.is_error
    assert expected_word in out.message
    assert approval.requests == []
    assert calls == []


async def test_r136_coordinate_click_still_reaches_driver(monkeypatch: pytest.MonkeyPatch) -> None:
    tool = _bare_browser()
    seen: list[tuple[str, dict[str, Any]]] = []

    async def fake_call(name: str, args: dict[str, Any]) -> _DriverResult:
        seen.append((name, dict(args)))
        if name == "browser_prepare":
            return _DriverResult(structured={"target_id": "T", "tab_id": "X"})
        return _DriverResult(text="clicked")

    monkeypatch.setattr(shared, "call", fake_call)

    out = await tool(BrowserParams(action="click", x=10, y=20))
    assert not out.is_error
    assert any(name == "browser_click" for name, _ in seen)


# ---- R137: prepare state check_result -----------------------------------------


async def test_r137_prepare_propagates_get_browser_state_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tool = _bare_browser()

    async def fake_prepare(params: BrowserParams) -> tuple[dict[str, str], None]:
        return {"target_id": "T", "tab_id": "X"}, None

    tool._prepare = fake_prepare  # type: ignore[method-assign]

    async def fake_call(name: str, args: dict[str, Any]) -> _DriverResult:
        assert name == "get_browser_state"
        return _DriverResult(text="tab crashed while reading state", error=True)

    monkeypatch.setattr(shared, "call", fake_call)

    out = await tool(BrowserParams(action="prepare"))
    assert out.is_error
    assert "tab crashed while reading state" in out.message


async def test_r137_prepare_success_includes_state_text(monkeypatch: pytest.MonkeyPatch) -> None:
    tool = _bare_browser()

    async def fake_prepare(params: BrowserParams) -> tuple[dict[str, str], None]:
        return {"target_id": "T", "tab_id": "X"}, None

    tool._prepare = fake_prepare  # type: ignore[method-assign]

    async def fake_call(name: str, args: dict[str, Any]) -> _DriverResult:
        return _DriverResult(text="healthy snapshot")

    monkeypatch.setattr(shared, "call", fake_call)

    out = await tool(BrowserParams(action="prepare"))
    assert not out.is_error
    assert "healthy snapshot" in "\n".join(getattr(p, "text", "") for p in out.output)


# ---- R138: page branch routing & cache isolation ------------------------------


async def test_r138_page_with_only_tab_ids_returns_toolerror_and_keeps_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tool = _bare_browser()
    tool._ids = {"target_id": "OLD_T", "tab_id": "OLD_TAB"}
    calls: list[str] = []

    async def fake_call(name: str, args: dict[str, Any]) -> _DriverResult:
        calls.append(name)
        return _DriverResult(text="unexpected")

    monkeypatch.setattr(shared, "call", fake_call)

    out = await tool(
        BrowserParams(action="page", target_id="T2", tab_id="TAB2", css_selector=".row")
    )
    assert isinstance(out, ToolError) and out.is_error
    assert "target_id/tab_id" in out.message
    assert tool._ids == {"target_id": "OLD_T", "tab_id": "OLD_TAB"}
    assert calls == []


async def test_r138_page_with_window_params_does_not_touch_tab_cache_or_prepare(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tool = _bare_browser()
    tool._ids = {"target_id": "OLD_T", "tab_id": "OLD_TAB"}
    calls: list[tuple[str, dict[str, Any]]] = []

    async def forbidden_prepare(params: BrowserParams) -> Any:
        raise AssertionError("page with window params must not re-prepare tab bindings")

    tool._prepare = forbidden_prepare  # type: ignore[method-assign]

    async def fake_call(name: str, args: dict[str, Any]) -> _DriverResult:
        calls.append((name, dict(args)))
        return _DriverResult(text="native window text")

    monkeypatch.setattr(shared, "call", fake_call)

    out = await tool(
        BrowserParams(
            action="page",
            pid=321,
            window_id=654,
            target_id="T2",
            tab_id="TAB2",
            css_selector=".row",
        )
    )
    assert not out.is_error
    assert len(calls) == 1
    name, args = calls[0]
    assert name == "page"
    assert args["pid"] == 321 and args["window_id"] == 654
    assert args["css_selector"] == ".row"
    assert "target_id" not in args and "tab_id" not in args
    assert tool._ids == {"target_id": "OLD_T", "tab_id": "OLD_TAB"}


# ---- R151: promote merge approval & pinned write ------------------------------


def _candidate_file(runtime: Runtime) -> CandidateFile:
    return CandidateFile(runtime.user_memory_dir / CANDIDATES_FILENAME)


def _queue_candidate(runtime: Runtime, content: str, kind: str = "user") -> MemoryCandidate:
    qf = _candidate_file(runtime)
    cand = MemoryCandidate(kind=kind, content=content)  # type: ignore[arg-type]
    qf.add([cand])
    return qf.read()[-1]


async def test_r151_promote_merge_asks_merge_approval_and_merges(
    runtime: Runtime,
) -> None:
    persistent = runtime.user_memory_dir / "persistent.jsonl"
    original = MemoryEntry(kind="user", scope="persistent", content="User prefers terse replies")
    upsert_entry(persistent, original)

    approval = _RecordingApproval(approve=True)
    runtime.approval = approval
    tool = Memory(runtime)
    cand = _queue_candidate(runtime, "User prefers terse replies.")

    with tool_call_context("Memory"):
        out = await tool(
            MemoryParams.model_validate({"operation": {"op": "promote", "id": cand.id}})
        )

    assert not out.is_error, out
    assert len(approval.requests) == 1
    action, description = approval.requests[0]
    assert action == "memory.merge"
    assert "User prefers terse replies" in description
    assert "User prefers terse replies." in description

    active = [e for e in read_all_entries(persistent) if not e.retired_at]
    assert len(active) == 1
    assert active[0].id == original.id
    assert _candidate_file(runtime).read() == []


async def test_r151_promote_refused_merge_keeps_original_and_candidate(runtime: Runtime) -> None:
    persistent = runtime.user_memory_dir / "persistent.jsonl"
    original = MemoryEntry(kind="user", scope="persistent", content="User prefers terse replies")
    upsert_entry(persistent, original)

    approval = _RecordingApproval(approve=False)
    runtime.approval = approval
    tool = Memory(runtime)
    cand = _queue_candidate(runtime, "User prefers terse replies.")

    with tool_call_context("Memory"):
        out = await tool(
            MemoryParams.model_validate({"operation": {"op": "promote", "id": cand.id}})
        )

    assert out.is_error
    assert approval.requests[0][0] == "memory.merge"
    active = [e for e in read_all_entries(persistent) if not e.retired_at]
    assert len(active) == 1
    assert active[0].content == "User prefers terse replies"
    assert [c.id for c in _candidate_file(runtime).read()] == [cand.id]


async def test_r151_promote_non_merge_uses_add_approval(runtime: Runtime) -> None:
    persistent = runtime.user_memory_dir / "persistent.jsonl"
    upsert_entry(
        persistent,
        MemoryEntry(kind="user", scope="persistent", content="User prefers terse replies"),
    )

    approval = _RecordingApproval(approve=True)
    runtime.approval = approval
    tool = Memory(runtime)
    cand = _queue_candidate(runtime, "Deploy pipeline uses blue-green slots in Frankfurt")

    with tool_call_context("Memory"):
        out = await tool(
            MemoryParams.model_validate({"operation": {"op": "promote", "id": cand.id}})
        )

    assert not out.is_error, out
    assert [a for a, _ in approval.requests] == ["memory.add"]
    assert len([e for e in read_all_entries(persistent) if not e.retired_at]) == 2


def read_all_entries(path: Path) -> list[MemoryEntry]:
    from kimo_cli.memory import read_entries

    return list(read_entries(path))


# ---- R153: consolidate approval shows replaced & new content ------------------


async def test_r153_consolidate_approval_lists_replaced_entries_and_new_content(
    runtime: Runtime,
) -> None:
    persistent = runtime.user_memory_dir / "persistent.jsonl"
    e1 = MemoryEntry(
        kind="project", scope="persistent", content="Release train departs every Thursday"
    )
    e2 = MemoryEntry(
        kind="project", scope="persistent", content="Hotfix rollbacks require two approvers"
    )
    upsert_entry(persistent, e1)
    upsert_entry(persistent, e2)

    approval = _RecordingApproval(approve=True)
    runtime.approval = approval
    tool = Memory(runtime)

    with tool_call_context("Memory"):
        out = await tool(
            MemoryParams.model_validate(
                {
                    "operation": {
                        "op": "consolidate",
                        "content": "Release cadence and hotfix approval policy",
                        "replacing": [e1.handle, e2.handle],
                    }
                }
            )
        )

    assert not out.is_error, out
    assert len(approval.requests) == 1
    action, description = approval.requests[0]
    assert action == "memory.consolidate"
    assert e1.handle in description and e2.handle in description
    assert "Release train departs every Thursday" in description
    assert "Hotfix rollbacks require two approvers" in description
    assert "Release cadence and hotfix approval policy" in description


# ---- R146: image size extraction does not decode pixels -----------------------


def test_r146_extract_image_size_uses_header_without_load(monkeypatch: pytest.MonkeyPatch) -> None:
    buf = BytesIO()
    Image.new("RGB", (24, 12), (1, 2, 3)).save(buf, format="PNG")
    data = buf.getvalue()

    def forbidden_load(self: Image.Image) -> None:
        raise AssertionError("image.load() must not be called to read dimensions")

    monkeypatch.setattr(Image.Image, "load", forbidden_load)
    assert _extract_image_size(data) == (24, 12)
    assert _extract_image_size(b"not an image") is None


# ---- R147: no-net-change edit message -----------------------------------------


async def test_r147_no_net_change_distinguished_from_missing_old(
    runtime: Runtime, tmp_path: Path
) -> None:
    target = tmp_path / "notes.txt"
    target.write_text("alpha beta", encoding="utf-8")
    tool = StrReplaceFile(runtime, Approval(yolo=True))

    with tool_call_context("StrReplaceFile"):
        identity = await tool(ReplaceParams(path=str(target), edit=Edit(old="alpha", new="alpha")))
        roundtrip = await tool(
            ReplaceParams(
                path=str(target),
                edit=[Edit(old="alpha", new="gamma"), Edit(old="gamma", new="alpha")],
            )
        )
        missing = await tool(ReplaceParams(path=str(target), edit=Edit(old="delta", new="omega")))

    for result in (identity, roundtrip):
        assert isinstance(result, ToolError)
        assert "no net change" in result.message
        assert "old string was not found" not in result.message
    assert isinstance(missing, ToolError)
    assert "old string was not found" in missing.message
    assert target.read_text(encoding="utf-8") == "alpha beta"


# ---- R149: hard-linked files stay covered by snapshot guard -------------------


async def test_r149_hard_linked_file_concurrent_edit_detected(
    runtime: Runtime, tmp_path: Path
) -> None:
    target = tmp_path / "linked.txt"
    target.write_text("original content", encoding="utf-8")
    alias = tmp_path / "alias.txt"
    os.link(target, alias)

    assert target.stat().st_nlink == 2
    assert _is_plain_single_link(KaosPath(str(target))) is True

    approval = Approval(yolo=False)

    async def modify_via_alias(*args: Any, **kwargs: Any) -> ApprovalResult:
        alias.write_text("concurrent edit via hard link", encoding="utf-8")
        return ApprovalResult(True)

    approval.request = AsyncMock(side_effect=modify_via_alias)  # type: ignore[method-assign]
    tool = WriteFile(runtime, approval)

    with tool_call_context("WriteFile"):
        out = await tool(WriteParams(path=str(target), content="agent overwrite"))

    assert isinstance(out, ToolError)
    assert "File changed after approval" in out.message
    assert target.read_text(encoding="utf-8") == "concurrent edit via hard link"


# ---- R154: ExitPlanMode TOCTOU read -------------------------------------------


async def test_r154_exit_plan_mode_survives_file_disappearing(tmp_path: Path) -> None:
    async def _toggle() -> bool:
        return False

    plan_path = tmp_path / "plan.md"
    tool = ExitPlanMode()
    tool.bind(_toggle, lambda: plan_path, lambda: True)

    # Simulate a file that vanished right before the read (and ensure no exists()
    # precheck is relied upon).
    orig_read_text = Path.read_text

    def flaky_read_text(self: Path, *args: Any, **kwargs: Any) -> str:
        if self == plan_path:
            raise FileNotFoundError("removed mid-read")
        return orig_read_text(self, *args, **kwargs)

    def deny_exists(self: Path) -> bool:
        if self == plan_path:
            raise AssertionError("exists() precheck should not be used")
        return False

    import unittest.mock as mock

    with (
        mock.patch.object(Path, "read_text", flaky_read_text),
        mock.patch.object(Path, "exists", deny_exists),
        tool_call_context("ExitPlanMode"),
    ):
        out = await tool(PlanParams())

    assert isinstance(out, ToolError)
    assert "No plan file found" in out.message
